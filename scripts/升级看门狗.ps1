# 看门狗升级脚本（PowerShell 5.1 兼容）
# 用途：把现网实例从旧版本原位升级到新包，失败自动回滚。
# 用法：双击 升级看门狗.bat；或
#   powershell -ExecutionPolicy Bypass -File 升级看门狗.ps1 -Zip "<新包路径>\DSH看门狗_Vx.y.z.zip"
#   powershell -ExecutionPolicy Bypass -File 升级看门狗.ps1 -Zip "..." -DryRun
#
# 设计要点：
# 1. 顺序固定（2.1.7 / M-004）：校验新包 → 请求优雅停机 → 等进程真退出 → 备份 → 解压 → 启动 → 校验。
#    备份必须在"确认进程已退出"之后取，否则 WAL 模式下 db 与 -wal 可能来自不同时刻。
# 2. 停机超时一律中止升级，不强杀后继续装（强杀会留下未 checkpoint 的 WAL）。
# 3. 端口以 runtime.json 为准（端口可能顺延，不写死）。
# 4. 脚本常驻本目录，升级不会把它删掉。

[CmdletBinding()]
param(
    [string]$Zip = "",
    [switch]$DryRun,
    [switch]$AllowDowngrade,
    [int]$StopTimeoutSec = 30,
    [int]$ReadyTimeoutSec = 90,
    [string]$DataDir = "",
    [int]$Port = 0,
    [string]$DestDir = ""
)

$ErrorActionPreference = "Stop"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$logPath = Join-Path $scriptDir "升级日志-$stamp.txt"
# 数据目录解析顺序：-DataDir 显式指定 → 环境变量 DSH_WATCHDOG_DATA → 便携模式（exe 同级 portable.txt）
# → 默认 %LOCALAPPDATA%\DSHWatchdog。不能只认默认值：便携版和 --data-dir 启动的实例都读不到。
function Resolve-DataDir([string]$exePath) {
    # 不在这里 Resolve-Path：路径不存在时它会抛原始异常，用户看到的是一堆堆栈而不是可读提示。
    # 只做规范化，存在性交给后面的前置检查统一报。
    if (-not [string]::IsNullOrWhiteSpace($DataDir)) {
        return [System.IO.Path]::GetFullPath($DataDir)
    }
    if (-not [string]::IsNullOrWhiteSpace($env:DSH_WATCHDOG_DATA)) {
        return [System.IO.Path]::GetFullPath($env:DSH_WATCHDOG_DATA)
    }
    if ($exePath) {
        $exeDir = Split-Path -Parent $exePath
        if (Test-Path (Join-Path $exeDir "portable.txt")) { return (Join-Path $exeDir "data") }
    }
    return (Join-Path $env:LOCALAPPDATA "DSHWatchdog")
}
$dataDir = Resolve-DataDir $null
$runDir = Join-Path $scriptDir "运行"   # 兜底，实际以旧 exe 所在目录为准

function Log([string]$msg) {
    $line = "[{0}] {1}" -f (Get-Date -Format "HH:mm:ss"), $msg
    Write-Host $line
    try { Add-Content -Path $logPath -Value $line -Encoding UTF8 } catch { }
}

# 2.1.12：Fail 不再直接 exit（在 try 里 exit 会被 catch 抓住、导致终态行为 rc=0 说谎）。
# 改成抛一个带标记的业务异常，由最外层 catch 统一 exit 1。
class UpgradeFailure : System.Exception {
    UpgradeFailure([string]$m) : base($m) { }
}

function Fail([string]$msg) {
    Log "失败：$msg"
    Log "日志：$logPath"
    throw [UpgradeFailure]::new($msg)
}

function Read-Runtime {
    $p = Join-Path $dataDir "runtime.json"
    if (-not (Test-Path $p)) { return $null }
    try { return Get-Content $p -Raw -Encoding UTF8 | ConvertFrom-Json } catch { return $null }
}

function Api([string]$method, [string]$path, $body, [hashtable]$headers, [int]$timeoutSec = 15) {
    $uri = "http://127.0.0.1:$($rt.port)$path"
    $params = @{ Uri = $uri; Method = $method; Headers = $headers; TimeoutSec = $timeoutSec }
    if ($null -ne $body) {
        $params["Body"] = ($body | ConvertTo-Json -Compress)
        $params["ContentType"] = "application/json; charset=utf-8"
    }
    return Invoke-RestMethod @params
}

function Wait-Port([int]$port, [int]$seconds) {
    $deadline = (Get-Date).AddSeconds($seconds)
    while ((Get-Date) -lt $deadline) {
        try {
            $r = Invoke-RestMethod -Uri "http://127.0.0.1:$port/status" -TimeoutSec 3
            if ($r.ok) { return $r.data }
        } catch { }
        Start-Sleep -Milliseconds 700
    }
    return $null
}

function Find-CurrentExe {
    # 1) 优先问正在运行的进程：最可靠，不依赖目录布局
    $alive = Get-Process -Name "DSH看门狗" -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -and $_.Path -like "*DSH看门狗*.exe" } |
        Sort-Object StartTime -Descending
    # 2.1.12：Get-Process 的 Path 可能是相对路径（进程用相对路径启动时会给 "…\.\DSH看门狗.exe"），
    # 直接交给 Resolve-RunRoot 会把版本目录误当成根。这里统一规范成绝对路径。
    foreach ($p in $alive) {
        if (-not $p.Path) { continue }
        try {
            $abs = [System.IO.Path]::GetFullPath($p.Path)
        } catch { continue }
        if (Test-Path -LiteralPath $abs) { return $abs }
    }
    # 2) 退回到目录扫描（在脚本目录下找 2 层）
    $roots = @($scriptDir, (Join-Path $scriptDir "看门狗2.0"))
    foreach ($r in $roots) {
        if (-not (Test-Path $r)) { continue }
        $c = Get-ChildItem $r -Directory -Filter "DSH看门狗_V*" -ErrorAction SilentlyContinue |
            Sort-Object LastWriteTime -Descending
        foreach ($d in $c) {
            $e = Join-Path $d.FullName "DSH看门狗.exe"
            if (Test-Path $e) { return $e }
        }
    }
    return $null
}


function Probe-Port([int]$pt) {
    try {
        $r = Invoke-RestMethod -Uri "http://127.0.0.1:$pt/status" -TimeoutSec 2
        if ($r.ok -and $r.data.version) { return $r.data }
    } catch { }
    return $null
}

function Resolve-Live {
    # 端口来源优先级：-Port 显式指定 → 数据目录 runtime.json → 7790..7799 扫描。
    # 只扫 7789..7800 会漏掉 --port 指定的自定义端口（例如 18791），那种实例脚本会当"没在跑"。
    if ($Port -gt 0) {
        $hit = Probe-Port $Port
        if ($null -ne $hit) { return $hit }
        Fail "指定的端口 $Port 上没有运行中的看门狗。"
    }
    $cand = Read-Runtime
    if ($null -ne $cand) {
        try {
            $r = Invoke-RestMethod -Uri "http://127.0.0.1:$($cand.port)/status" -TimeoutSec 3
            if ($r.ok -and $r.data.version) { return $r.data }
        } catch { }
    }
    foreach ($pt in 7790..7799) {
        try {
            $r = Invoke-RestMethod -Uri "http://127.0.0.1:$pt/status" -TimeoutSec 1
            if ($r.ok -and $r.data.version) {
                Log "runtime.json 与实况不符，改用实测端口 $pt（版本 $($r.data.version)）"
                return $r.data
            }
        } catch { }
    }
    return $null
}

# ---------------------------------------------------------------- 版本目录 / 规范根

# 什么算"版本目录"：名字必须是 DSH看门狗_V<数字.数字.数字>
$script:VersionDirPattern = '^(?:DSH看门狗|DSH-Watchdog)_V([0-9]+\.[0-9]+\.[0-9]+)$'
# 2.1.9：与 src/maintenance.py 的 VERSION_DIR_RE 逐字符一致（两端共用一条契约）。
# 只认这两种前缀；DSH_Watchdog_V2.1.8（下划线）、带 .old- 后缀、缺补丁号都不入选。
$script:VersionDirPrefix = "DSH看门狗_V"
$script:WrapperLeaf = "DSH看门狗"

function Get-VersionDirName([string]$version) {
    return $script:VersionDirPrefix + $version
}

function Test-VersionDirName([string]$name) {
    if ([string]::IsNullOrWhiteSpace($name)) { return $false }
    return ($name -match $script:VersionDirPattern)
}

function Get-VersionFromDirName([string]$name) {
    if (Test-VersionDirName $name) {
        $m = [regex]::Match($name, $script:VersionDirPattern)
        return $m.Groups[1].Value
    }
    return $null
}

function Test-IsVolumeRoot([string]$path) {
    if ([string]::IsNullOrWhiteSpace($path)) { return $false }
    $full = [System.IO.Path]::GetFullPath($path)
    $root = [System.IO.Path]::GetPathRoot($full)
    return ($full.TrimEnd('\', '/') -eq $root.TrimEnd('\', '/'))
}

function Resolve-RunRoot([string]$exePath) {
    <#
      求候选运行根。与 src/maintenance.py 的 resolve_run_root **同一契约**（方案 §2）。

      契约：
        1) exeDir = exe 所在目录；
        2) 从 exeDir 起逐层读祖先自身的名字（不枚举兄弟、不搜索后代）：
           完整匹配版本名 → 返回当前目录的父目录；到卷根即结束这一轮；
        3) 兜底：probe = exeDir，只要 probe 不是卷根且末段**恰为** "DSH看门狗" 就上移一层；
           剥完**直接返回 probe**，不再上推。

      2.1.9 修的两个根因：
        - 旧正则只认中文前缀 → ASCII 的 DSH-Watchdog_V2.1.8 被漏掉；
        - 兜底剥完层又取了一次父目录 → 从 26-DSH看门狗 多上到 ScriptSpace（工作区根）。
    #>
    $exeDir = Split-Path -Parent $exePath
    if ([string]::IsNullOrWhiteSpace($exeDir)) { $exeDir = $exePath }

    # 第 2 步：找最近的版本祖先
    $probe = $exeDir
    while ($probe) {
        $parent = Split-Path -Parent $probe
        if ([string]::IsNullOrWhiteSpace($parent)) { break }
        if (Test-IsVolumeRoot $probe) { break }
        if (Test-VersionDirName (Split-Path -Leaf $probe)) {
            return $parent
        }
        if ($parent -eq $probe) { break }
        $probe = $parent
    }

    # 第 3 步：兜底——只剥连续且名字恰为 "DSH看门狗" 的内层包装层，剥完直接返回
    $probe = $exeDir
    while ($probe -and -not (Test-IsVolumeRoot $probe)) {
        if ((Split-Path -Leaf $probe) -ne $script:WrapperLeaf) { break }
        $parent = Split-Path -Parent $probe
        if ([string]::IsNullOrWhiteSpace($parent)) { break }
        if ($parent -eq $probe) { break }
        $probe = $parent
    }
    return $probe
}

# ---------------------------------------------------------------- 护栏（方案 §3）

$script:WorkspaceMarkers = @("ScriptSpace","WorkBuddyworkspeace","WorkBuddyworkspace",
                             "workspace","Workspace","projects","Projects")
$script:ProductDirs = @("_internal","文档","data","logs","updates",
                        "upgrade-backups","backups","assets","libs","源码","临时")

function Test-ReparsePoint([string]$path) {
    try {
        $attrs = [System.IO.File]::GetAttributes($path)
        return (($attrs -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)
    } catch {
        return $false
    }
}

function Test-ChainReparse([string]$path) {
    $probe = [System.IO.Path]::GetFullPath($path)
    while ($probe -and -not (Test-IsVolumeRoot $probe)) {
        if (Test-ReparsePoint $probe) { return $true }
        $parent = Split-Path -Parent $probe
        if ([string]::IsNullOrWhiteSpace($parent) -or $parent -eq $probe) { break }
        $probe = $parent
    }
    return $false
}

function Test-PathHasWorkspaceName([string]$path) {
    # 路径里是否出现"像工作区"的目录名。**只用于诊断提示，绝不用于拒绝**（2.1.11）。
    # 2.1.11 之前这条被当成硬拒条件，导致装在 ScriptSpace\26-DSH看门狗 下的
    # 正规产品目录被判"位于工作区内"，清理与升级全部被拦（误杀）。
    if ([string]::IsNullOrWhiteSpace($path)) { return $false }
    $full = [System.IO.Path]::GetFullPath($path)
    $segs = $full.Split([char[]]@('\','/'), [StringSplitOptions]::RemoveEmptyEntries)
    foreach ($seg in $segs) {
        if ($script:WorkspaceMarkers -contains $seg) { return $true }
    }
    return $false
}

function Test-LooksLikeWorkspace([string]$root) {
    # 返回 @{ looked=$bool; suspects=@(...) }
    try {
        $dirs = Get-ChildItem -LiteralPath $root -Directory -ErrorAction Stop
    } catch {
        return @{ looked = $false; suspects = @() }
    }
    $nonProduct = @()
    foreach ($d in $dirs) {
        if (Test-VersionDirName $d.Name) { continue }
        if ($d.Name -eq $script:WrapperLeaf) { continue }
        if ($script:ProductDirs -contains $d.Name) { continue }
        $nonProduct += $d.Name
    }
    return @{ looked = ($nonProduct.Count -ge 2); suspects = $nonProduct }
}

function Test-RunRootSafe([string]$root) {
    <# 护栏 1。返回 @{ ok=$bool; code=$string; message=$string; reason=$string }。
       危险根一律 UNSAFE_RUN_ROOT；危险根判定优先于空根特例。 #>
    if ([string]::IsNullOrWhiteSpace($root)) {
        return @{ ok=$false; code="UNSAFE_RUN_ROOT"; message="候选运行根为空"; reason="empty" }
    }
    $norm = [System.IO.Path]::GetFullPath($root)

    if (Test-IsVolumeRoot $norm) {
        return @{ ok=$false; code="UNSAFE_RUN_ROOT"; message="候选根是盘符根，拒绝在此操作"; reason="volume_root" }
    }

    $parts = $norm.Split([char[]]@('\','/'), [StringSplitOptions]::RemoveEmptyEntries)
    if ($parts.Count -eq 2 -and $parts[1] -eq "Users") {
        return @{ ok=$false; code="UNSAFE_RUN_ROOT"; message="候选根是用户目录父级，拒绝在此操作"; reason="users_root" }
    }
    if ($parts.Count -eq 3 -and $parts[1] -eq "Users") {
        return @{ ok=$false; code="UNSAFE_RUN_ROOT"; message="候选根是用户配置文件目录，拒绝在此操作"; reason="user_profile" }
    }

    $local = $env:LOCALAPPDATA
    if (-not [string]::IsNullOrWhiteSpace($local)) {
        if ($norm.TrimEnd('\') -eq $local.TrimEnd('\')) {
            return @{ ok=$false; code="UNSAFE_RUN_ROOT"; message="候选根是 %LOCALAPPDATA%，拒绝在此操作"; reason="localappdata" }
        }
    }

    # 2.1.11：**删掉"任意层命中 marker 即拒"**（原 foreach $parts 那段）。
    # 产品目录"在一个叫 ScriptSpace 的目录下面" ≠ "候选根就是工作区"。
    # 危险的是把工作区根当成运行根去枚举/删除，不是路径里出现过 workspace 字样。
    # 命中 marker 只做**只读提示**（pathHasWorkspaceName），不参与拒绝。
    # 与 src/maintenance.py 的 guard_run_root 保持同一判定顺序。
    $hasWsName = Test-PathHasWorkspaceName $norm

    $ws = Test-LooksLikeWorkspace $norm
    if ($ws.looked) {
        return @{ ok=$false; code="UNSAFE_RUN_ROOT"
                  message="候选根像工作区根（有多个非产品项目目录），拒绝在此操作"
                  reason=("workspace_dirs:" + ($ws.suspects -join ","))
                  pathHasWorkspaceName=$hasWsName }
    }

    if (Test-ChainReparse $norm) {
        return @{ ok=$false; code="UNSAFE_RUN_ROOT"; message="候选根路径含链接/重解析点，归属不明，拒绝"; reason="reparse_point"; pathHasWorkspaceName=$hasWsName }
    }

    return @{ ok=$true; code=""; message=""; reason=""; pathHasWorkspaceName=$hasWsName }
}

function Get-VersionDirScan([string]$root) {
    <# 护栏 2/3：枚举根的直属版本目录并验 exe 证据。
       只查 DSH看门狗.exe 与 DSH看门狗\DSH看门狗.exe 两个相对位置。 #>
    $entries = @()
    try {
        $dirs = Get-ChildItem -LiteralPath $root -Directory -ErrorAction Stop
    } catch {
        return @{ entries=@(); withExe=@(); withoutExe=@(); error=("listdir:" + $_.Exception.GetType().Name) }
    }
    foreach ($d in $dirs) {
        if (-not (Test-VersionDirName $d.Name)) { continue }
        # 必须是根的真实直接子目录
        $parent = Split-Path -Parent $d.FullName
        if ($parent.TrimEnd('\') -ne $root.TrimEnd('\')) { continue }
        $exe = $null
        foreach ($rel in @("DSH看门狗.exe", "DSH看门狗\DSH看门狗.exe")) {
            $cand = Join-Path $d.FullName $rel
            if ((Test-Path -LiteralPath $cand -PathType Leaf) -and -not (Test-ReparsePoint $cand)) {
                $exe = $cand; break
            }
        }
        $entries += [pscustomobject]@{
            Name = $d.Name
            Version = (Get-VersionFromDirName $d.Name)
            Path = $d.FullName
            HasExe = ($null -ne $exe)
            ExePath = $exe
        }
    }
    $with = @($entries | Where-Object { $_.HasExe })
    $without = @($entries | Where-Object { -not $_.HasExe })
    return @{ entries=$entries; withExe=$with; withoutExe=$without; error="" }
}

function Test-InstalledVersion([string]$root) {
    <# 护栏 2/3 组合：安装与清理共用。
       - 全缺 exe → VERSION_EXE_MISSING
       - 零个版本目录 → NO_INSTALLED_VERSION #>
    $scan = Get-VersionDirScan $root
    if ($scan.error) {
        return @{ ok=$false; code="UNSAFE_RUN_ROOT"; message=("读取候选根失败（" + $scan.error + "）"); scan=$scan }
    }
    if ($scan.entries.Count -eq 0) {
        return @{ ok=$false; code="NO_INSTALLED_VERSION"; message="此运行根没有直属版本目录"; scan=$scan }
    }
    if ($scan.withExe.Count -eq 0) {
        return @{ ok=$false; code="VERSION_EXE_MISSING"; message="版本目录里没有 DSH看门狗.exe，拒绝操作"
                  scan=$scan; dirs=@($scan.withoutExe | ForEach-Object { $_.Name }) }
    }
    return @{ ok=$true; code=""; message=""; scan=$scan }
}

function Get-RunningExePaths {
    <# 当前所有在跑的 DSH看门狗.exe 的完整路径（小写、去重）。用于"别删正在用的目录"。 #>
    $set = @{}
    $procs = Get-Process -Name "DSH看门狗" -ErrorAction SilentlyContinue
    foreach ($p in $procs) {
        try {
            if ($p.Path) { $set[$p.Path.ToLowerInvariant()] = $true }
        } catch { }
    }
    return $set
}

function Get-DirSizeBytes([string]$path) {
    $total = 0
    try {
        $files = Get-ChildItem -LiteralPath $path -Recurse -File -ErrorAction SilentlyContinue
        foreach ($f in $files) { $total += $f.Length }
    } catch { }
    return $total
}

function Invoke-PruneOldVersions {
    <#
      2.1.8 / B：升级成功（版本 + schema 都校验通过）后，裁剪规范根下的旧版本目录。
      保留：当前新版本、升级前的上一个版本（回滚用）。
      绝不删：正在运行的进程所在目录（按 exe 完整路径比对）。
      删除失败只记日志，不回滚 —— 清理旧目录失败不影响"升级已成功"这个事实。
    #>
    param(
        [string]$RunRoot,
        [string]$KeepVersion,     # 当前新版本
        [string]$PrevVersion      # 升级前版本（可能为空）
    )
    $result = @{ removed = @(); freedBytes = 0; kept = @(); skipped = @() }
    if (-not (Test-Path $RunRoot)) { return $result }

    $keepNames = @()
    if ($KeepVersion) { $keepNames += (Get-VersionDirName $KeepVersion) }
    if ($PrevVersion) { $keepNames += (Get-VersionDirName $PrevVersion) }

    $running = Get-RunningExePaths

    $dirs = Get-ChildItem -LiteralPath $RunRoot -Directory -ErrorAction SilentlyContinue |
        Where-Object { Test-VersionDirName $_.Name } |
        Sort-Object Name -Descending

    foreach ($d in $dirs) {
        if ($keepNames -contains $d.Name) {
            $result.kept += $d.Name
            continue
        }
        # 正在运行的目录绝不删：比对目录里 exe 的完整路径
        $candExe = Join-Path $d.FullName "DSH看门狗.exe"
        if ($running.ContainsKey($candExe.ToLowerInvariant())) {
            Log "跳过 $($d.Name)：该目录下的 exe 正在运行"
            $result.skipped += $d.Name
            continue
        }
        # 目录里任何一个在跑的 exe 都算占用（防御性）
        $busy = $false
        foreach ($k in $running.Keys) {
            if ($k.StartsWith($d.FullName.ToLowerInvariant() + "\")) { $busy = $true; break }
        }
        if ($busy) {
            Log "跳过 $($d.Name)：目录内仍有进程在运行"
            $result.skipped += $d.Name
            continue
        }
        $size = Get-DirSizeBytes $d.FullName
        try {
            Remove-Item -LiteralPath $d.FullName -Recurse -Force -ErrorAction Stop
            $result.removed += $d.Name
            $result.freedBytes += $size
            Log "已删除旧版本目录 $($d.Name)（释放 $(Format-MB $size)）"
        } catch {
            Log "删除 $($d.Name) 失败（已跳过，不回滚）：$($_.Exception.Message)"
            $result.skipped += $d.Name
        }
    }
    return $result
}

function Format-MB([double]$bytes) {
    return ("{0:N1} MB" -f ($bytes / 1MB))
}

# ---------------------------------------------------------------- 2.1.12 阶段面包屑与终态保证
#
# 为什么加：2.1.10→2.1.11 那次，日志停在"已备份数据目录到…"就没有下文了——
# 没有"失败："行（说明没走 Fail）、没有"已解压到"、目标目录没创建、旧版本也没起来。
# 原因不是脚本逻辑写错，而是**脚本进程被连带杀掉**：app 退出时把它 Popen 出来的
# powershell 一起带走了（同一 Windows Job）。脚本正卡在最慢的解压阶段被杀，
# 所以连 catch 都没机会跑，日志自然没有终态。
#
# 本版同时做两件事：
#   B（在 update_install.py 一侧）：用 CREATE_BREAKAWAY_FROM_JOB 脱离 Job，从根上避免被连带杀；
#   A（本文件）：加阶段面包屑 + try/catch/finally，**即使将来又出了别的意外**，
#                日志也一定会有终态行，能看出卡在哪一步。

$script:Phase = 0
$script:PhaseName = ""
$script:StageFailed = $false
$script:FailureMessage = ""

function Enter-Phase([int]$n, [string]$name) {
    $script:Phase = $n
    $script:PhaseName = $name
    Log ("[{0}/8] {1}" -f $n, $name)
}

function Log-Exception([System.Management.Automation.ErrorRecord]$err) {
    if ($null -eq $err) { return }
    $ex = $err.Exception
    $type = if ($ex) { $ex.GetType().Name } else { "Unknown" }
    $msg = if ($ex) { $ex.Message } else { "(无消息)" }
    Log ("异常：{0}: {1}" -f $type, $msg)
    # 堆栈写日志（异常发生在哪一行，能直接看出来）
    try {
        if ($ex -and $ex.StackTrace) {
            foreach ($line in ($ex.StackTrace -split "`r?`n")) {
                if (-not [string]::IsNullOrWhiteSpace($line)) { Log ("  栈: " + $line.Trim()) }
            }
        }
    } catch { }
    try {
        if ($err.ScriptStackTrace) {
            foreach ($line in ($err.ScriptStackTrace -split "`r?`n")) {
                if (-not [string]::IsNullOrWhiteSpace($line)) { Log ("  脚本栈: " + $line.Trim()) }
            }
        }
    } catch { }
}

Log "==== 看门狗升级 $stamp ===="
$script:ExitCode = 0
Log ("进程：pid=" + $PID + "；父进程已退出也不影响本脚本（2.1.12 已脱离 Job）")

# ---------------------------------------------------------------- 2.1.19 / C：启动 Job 诊断（停机前写入，即使后续超时也留证）
# 8 个固定字段（跨版本 grep）：job.query.status / job.is_in_job / job.limit_flags /
#   kill_on_job_close / breakaway_ok / spawn.mode / spawn.flags / watchdog.pid
# 纪律：任何诊断失败都不阻断升级——status=unavailable+错误码，其余字段 unknown。
# 实测注意：IsProcessInJob 的 hProcess 必须传当前进程伪句柄（GetCurrentProcess().Handle），
# 传 IntPtr.Zero 会返回 err=6（ERROR_INVALID_HANDLE）失败（2026-12-12 实测）。
function Write-JobDiagnostics {
    $job = @{
        "job.query.status"  = "unknown"
        "job.is_in_job"    = "unknown"
        "job.limit_flags"   = "unknown"
        "kill_on_job_close" = "unknown"
        "breakaway_ok"      = "unknown"
    }
    try {
        Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class WdJobDiag {
    [DllImport("kernel32.dll", SetLastError=true)]
    public static extern bool IsProcessInJob(IntPtr hProcess, IntPtr hJob, out bool result);
    [DllImport("kernel32.dll", SetLastError=true)]
    public static extern bool QueryInformationJobObject(IntPtr hJob, int infoClass, out JOBOBJECT_EXTENDED_LIMIT_INFORMATION info, int cb, out int ret);
    [StructLayout(LayoutKind.Sequential)]
    public struct JOBOBJECT_BASIC_LIMIT_INFORMATION {
        public Int64 PerProcessUserTimeLimit;
        public Int64 PerJobUserTimeLimit;
        public UInt32 LimitFlags;
        public UIntPtr MinimumWorkingSetSize;
        public UIntPtr MaximumWorkingSetSize;
        public UInt32 ActiveProcessLimit;
        public UIntPtr Affinity;
        public UInt32 PriorityClass;
        public UInt32 SchedulingClass;
    }
    [StructLayout(LayoutKind.Sequential)]
    public struct IO_COUNTERS {
        public UInt64 ReadOperationCount;
        public UInt64 WriteOperationCount;
        public UInt64 OtherOperationCount;
        public UInt64 ReadTransferCount;
        public UInt64 WriteTransferCount;
        public UInt64 OtherTransferCount;
    }
    [StructLayout(LayoutKind.Sequential)]
    public struct JOBOBJECT_EXTENDED_LIMIT_INFORMATION {
        public JOBOBJECT_BASIC_LIMIT_INFORMATION BasicLimitInformation;
        public IO_COUNTERS IoInfo;
        public UIntPtr ProcessMemoryLimit;
        public UIntPtr JobMemoryLimit;
        public UIntPtr PeakProcessMemoryUsed;
        public UIntPtr PeakJobMemoryUsed;
    }
}
"@ -ErrorAction SilentlyContinue
        # hProcess 用当前进程伪句柄；IntPtr.Zero 实测 err=6
        $hProc = [System.Diagnostics.Process]::GetCurrentProcess().Handle
        $inJob = $false
        $okIn = [WdJobDiag]::IsProcessInJob($hProc, [IntPtr]::Zero, [ref]$inJob)
        if (-not $okIn) {
            $job["job.query.status"] = "unavailable:" + [Runtime.InteropServices.Marshal]::GetLastWin32Error()
        } else {
            $job["job.is_in_job"] = if ($inJob) { "True" } else { "False" }
            if (-not $inJob) {
                $job["job.query.status"] = "ok"
                $job["job.limit_flags"] = "0x0"
                $job["kill_on_job_close"] = "False"
                $job["breakaway_ok"] = "False"
            } else {
                $info = New-Object WdJobDiag+JOBOBJECT_EXTENDED_LIMIT_INFORMATION
                $ret = 0
                # JobObjectExtendedLimitInformation = 9
                $okQ = [WdJobDiag]::QueryInformationJobObject([IntPtr]::Zero, 9, [ref]$info,
                             [Runtime.InteropServices.Marshal]::SizeOf([type][WdJobDiag+JOBOBJECT_EXTENDED_LIMIT_INFORMATION]), [ref]$ret)
                if (-not $okQ) {
                    $job["job.query.status"] = "unavailable:" + [Runtime.InteropServices.Marshal]::GetLastWin32Error()
                } else {
                    $flags = [uint32]$info.BasicLimitInformation.LimitFlags
                    $job["job.query.status"]  = "ok"
                    $job["job.limit_flags"]   = ("0x{0:X}" -f $flags)
                    $job["kill_on_job_close"] = if (($flags -band 0x2000) -ne 0) { "True" } else { "False" }
                    $job["breakaway_ok"]      = if ((($flags -band 0x800) -ne 0) -or (($flags -band 0x1000) -ne 0)) { "True" } else { "False" }
                }
            }
        }
    } catch {
        # 结构 / Add-Type 级失败：不阻断升级
        if ($job["job.query.status"] -eq "unknown") {
            $job["job.query.status"] = "unavailable:" + $_.Exception.GetType().Name
        }
    }
    $job["spawn.mode"]   = "unknown"
    $job["spawn.flags"]  = "unknown"
    $job["watchdog.pid"] = "unknown"
    # spawn.mode / spawn.flags：本脚本是被 update_install.py 哪一档拉起来的，脚本侧无法
    # 自证（真值记录在 /v2/update/status 的 spawn 字段与 install 日志），如实写 unknown。
    # watchdog.pid：从数据目录 runtime.json 直接读（$rt 此时尚未解析）。
    try {
        $rtEarly = Read-Runtime
        if ($null -ne $rtEarly -and $rtEarly.pid) { $job["watchdog.pid"] = "$($rtEarly.pid)" }
    } catch { }
    foreach ($k in @("job.query.status","job.is_in_job","job.limit_flags","kill_on_job_close","breakaway_ok","spawn.mode","spawn.flags","watchdog.pid")) {
        Log ("job.diag {0}={1}" -f $k, $job[$k])
    }
}

# 2.1.19 / C：诊断必须在停机之前落日志——放在第 1 阶段进入前调用
Write-JobDiagnostics

Enter-Phase 1 "校验新包"

try {
Log "脚本目录：$scriptDir"

# 0. 前置检查
# 顺序有讲究：先定位 exe（便携模式要靠它的同级 portable.txt 判断），再解析数据目录，
# 最后才探活（探活要用数据目录里的 runtime.json）。
$oldExe = Find-CurrentExe
$dataDir = Resolve-DataDir $oldExe
Log "数据目录：$dataDir"
if (-not (Test-Path $dataDir)) {
    Fail "找不到数据目录 $dataDir。便携版或 --data-dir 启动的实例请用 -DataDir <实际数据目录> 指定。"
}

$live = Resolve-Live
if ($null -eq $live) {
    Fail "探测不到正在运行的看门狗（端口 $($Port) / runtime.json / 7790-7799 全部无响应）。请先启动看门狗，或用 -Port 指定其端口。"
}
$rt = [pscustomobject]@{ version = $live.version; port = $live.port; bootId = $live.bootId }
Log "当前版本：$($rt.version)  端口：$($rt.port)  bootId：$($rt.bootId)"

if ([string]::IsNullOrWhiteSpace($Zip)) {
    $pick = Get-ChildItem $scriptDir -Filter "DSH看门狗_V*.zip" | Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if ($null -eq $pick) { Fail "没找到新包。请把新包放到 $scriptDir，或用 -Zip 指定路径。" }
    $Zip = $pick.FullName
    Log "自动选用最新包：$Zip"
}
if (-not (Test-Path $Zip)) { Fail "新包不存在：$Zip" }

Add-Type -AssemblyName System.IO.Compression.FileSystem
$zipObj = [System.IO.Compression.ZipFile]::OpenRead($Zip)
try {
    $names = @($zipObj.Entries | ForEach-Object { $_.FullName })
} finally { $zipObj.Dispose() }

$hasExe = ($names | Where-Object { $_ -eq "DSH看门狗/DSH看门狗.exe" }).Count -gt 0
$hasInternal = ($names | Where-Object { $_ -like "DSH看门狗/_internal/*" }).Count -gt 0
$verEntry = $names | Where-Object { $_ -eq "DSH看门狗/VERSION.txt" } | Select-Object -First 1
if (-not $hasExe) { Fail "新包里没有 DSH看门狗/DSH看门狗.exe，包不完整" }
if (-not $hasInternal) { Fail "新包里没有 _internal 目录，包不完整（只拷 exe 会秒退）" }

# 2.1.7 / M-005：缺 VERSION.txt 必须走可读的 Fail，不能在对 null 调 .Open() 处抛原始异常。
# $verEntry 前面已经查过，这里先判空再用。
if (-not $verEntry) {
    Fail "新包里没有 DSH看门狗/VERSION.txt，包不完整（无法确定版本，已中止）"
}
$newVersion = $null
$zipObj = [System.IO.Compression.ZipFile]::OpenRead($Zip)
try {
    $e = $zipObj.GetEntry("DSH看门狗/VERSION.txt")
    if ($null -eq $e) { Fail "新包里没有 DSH看门狗/VERSION.txt，包不完整（无法确定版本，已中止）" }
    $reader = New-Object System.IO.StreamReader($e.Open())
    try {
        $newVersion = $reader.ReadToEnd().Trim()
    } finally {
        $reader.Close()
    }
} finally { $zipObj.Dispose() }

if ([string]::IsNullOrWhiteSpace($newVersion)) {
    Fail "新包里的 VERSION.txt 是空文件（无法确定版本，已中止）"
}
$newVersion = $newVersion -replace "^[vV]", ""
if ($newVersion -notmatch '^\d+\.\d+\.\d+$') {
    Fail "新包里的 VERSION.txt 格式非法：'$newVersion'（应为 x.y.z，已中止）"
}
Log "新包版本：$newVersion"

if ($newVersion -eq $rt.version) {
    Log "新包与当前版本相同（$newVersion），无需升级。"
    exit 0
}

# 降级保护：默认拒绝，需要显式 -AllowDowngrade
function VerTuple([string]$v) {
    $parts = @()
    foreach ($x in ($v -split "\.")) { $n = 0; [void][int]::TryParse($x, [ref]$n); $parts += $n }
    while ($parts.Count -lt 3) { $parts += 0 }
    return $parts
}
$cur = VerTuple $rt.version
$new = VerTuple $newVersion
$isDown = $false
for ($i = 0; $i -lt 3; $i++) {
    if ($new[$i] -lt $cur[$i]) { $isDown = $true; break }
    if ($new[$i] -gt $cur[$i]) { break }
}
if ($isDown -and -not $AllowDowngrade) {
    Fail "新包版本 $newVersion 低于当前版本 $($rt.version)。确需降级请加 -AllowDowngrade。"
}

if ($null -eq $oldExe) { Fail "找不到正在运行的 DSH看门狗.exe（请确认看门狗已启动，或用 -DataDir/-Port 指定）" }
# 2.1.8 / A：规范运行根 + 目标目录
# 旧实现 $runDir = 旧 exe 的父目录 —— 旧 exe 若在包装目录里（DSH-Watchdog_V2.1.6\DSH看门狗\），
# 就会在包装目录里再造一层 DSH看门狗_V<ver>，每升一次多嵌一层。现在统一求规范根。
$oldDir = Split-Path -Parent $oldExe
if (-not [string]::IsNullOrWhiteSpace($DestDir)) {
    $dest = [System.IO.Path]::GetFullPath($DestDir)
    $runDir = Split-Path -Parent $dest
    Log "目标目录：$dest（由 -DestDir 显式指定）"
} else {
    $runDir = Resolve-RunRoot $oldExe
    $dest = Join-Path $runDir (Get-VersionDirName $newVersion)
    Log "旧 exe：$oldExe"
    Log "旧 exe 目录：$oldDir"
    if (Test-VersionDirName (Split-Path -Leaf $oldDir)) {
        Log "规范运行根：$runDir（旧目录已是 DSH看门狗_V* 规范命名）"
    } else {
        Log "规范运行根：$runDir（旧目录不是 DSH看门狗_V* 命名，新版本装到其父级，避免嵌套）"
    }
    Log "目标目录：$dest"
}

# 2.1.9 / 护栏 5：安装在**停机之前**验根验目标。
# 顺序：求候选根 → 验危险根 → 验已安装版本 → 验目标恰为 根\DSH看门狗_V<已验包版本>。
# 任何一项失败都中止，退出非零，**保留旧进程**（此时还没停机、没动任何文件）。
$rootCheck = Test-RunRootSafe $runDir
if (-not $rootCheck.ok) {
    Log ("升级中止：候选根 [" + $runDir + "] " + $rootCheck.message + "；旧 exe [" + $oldExe + "]，目标 [" + $dest + "]。请核对项目目录。")
    Fail ("升级中止：" + $rootCheck.code + " —— " + $rootCheck.message + "（reason=" + $rootCheck.reason + "）")
}
Log ("运行根校验：安全（" + $runDir + "）")

$instCheck = Test-InstalledVersion $runDir
if (-not $instCheck.ok) {
    if ($instCheck.code -eq "NO_INSTALLED_VERSION") {
        Log ("升级中止：候选根 [" + $runDir + "] 下没有任何 DSH看门狗_V* 目录，无法确认安装归属；旧 exe [" + $oldExe + "]，目标 [" + $dest + "]。")
    } elseif ($instCheck.code -eq "VERSION_EXE_MISSING") {
        Log ("升级中止：候选根 [" + $runDir + "] 下的版本目录里找不到 DSH看门狗.exe（" + (($instCheck.dirs) -join ", ") + "）。")
    } else {
        Log ("升级中止：候选根校验失败（" + $instCheck.code + "）—— " + $instCheck.message)
    }
    Fail ("升级中止：" + $instCheck.code + " —— " + $instCheck.message)
}
Log ("安装归属校验：通过（根下 " + $instCheck.scan.entries.Count + " 个版本目录，其中 " + $instCheck.scan.withExe.Count + " 个含 exe）")

# 目标必须恰为 根\DSH看门狗_V<已验包版本>；显式 -DestDir 也不许换根
$expectDest = Join-Path $runDir (Get-VersionDirName $newVersion)
if ([System.IO.Path]::GetFullPath($dest).TrimEnd('\') -ne [System.IO.Path]::GetFullPath($expectDest).TrimEnd('\')) {
    Log ("升级中止：目标目录 [" + $dest + "] 与应然值 [" + $expectDest + "] 不一致（-DestDir 不得换根）。")
    Fail "升级中止：目标目录与已验运行根不一致"
}
# 目标父链必须是这个根，且不含重解析点
$destParent = Split-Path -Parent ([System.IO.Path]::GetFullPath($dest))
if ([System.IO.Path]::GetFullPath($destParent).TrimEnd('\') -ne [System.IO.Path]::GetFullPath($runDir).TrimEnd('\')) {
    Log ("升级中止：目标 [" + $dest + "] 的直接父目录不是已验根 [" + $runDir + "]。")
    Fail "升级中止：目标父目录与已验根不一致"
}
if (Test-ChainReparse ([System.IO.Path]::GetFullPath($dest))) {
    Log ("升级中止：目标路径 [" + $dest + "] 含链接/重解析点。")
    Fail "升级中止：目标路径含重解析点"
}
Log ("目标校验：通过（" + $dest + "）")

if ($DryRun) {
    Log "[DryRun] 将执行：校验新包（已通过） → 优雅停机 $($rt.version) → 等进程退出 → 备份数据目录 → 解压到 $dest → 以端口 $($rt.port) 启动 → 校验版本"
    Log "[DryRun] 未做任何改动。"
    exit 0
}

# 2. 请求优雅停机并等待进程退出
Enter-Phase 2 "停机（请求优雅退出并等进程退出）"
$ownerKey = (Get-Content (Join-Path $dataDir "owner.key") -Raw).Trim()
$headers = @{ "X-Wb-Session-Id" = "wb-upgrade-script"; "X-Watchdog-Owner" = $ownerKey }

# 2.1.19 / B：shutdown 发给 runtime.json 指向的实例，等待目标必须与它是同一个进程。
# 旧实现 $oldExe = Find-CurrentExe 从"活进程里挑 StartTime 最新"，双实例时与 shutdown
# 目标不是同一进程 → 等一个从未被要求退出的进程 → 白等满 30 秒后失败
# （2026-12-12 01:07 升级失败根因）。现在改为 pid 优先。
$rtRt = Read-Runtime
if ($null -ne $rtRt -and $rtRt.pid) {
    Log ("runtime.json：pid=" + $rtRt.pid + "  port=" + $rtRt.port + "  bootId=" + $rtRt.bootId + "  version=" + $rtRt.version)
} else {
    Log "runtime.json：读不到 pid（$($rt.port) 上实例照常收到 shutdown）"
}

$rtPid = 0
$oldExe = $null
if ($null -ne $rtRt -and $rtRt.pid) {
    $rtPid = [int]$rtRt.pid
    try {
        $rtProc = Get-Process -Id $rtPid -ErrorAction Stop
        $oldExe = [System.IO.Path]::GetFullPath($rtProc.Path)
        Log "目标进程（pid=$rtPid）Path：$oldExe"
    } catch {
        Log "pid 取不到（$rtPid 不在运行），已退回按进程名挑最新。"
        $oldExe = Find-CurrentExe
    }
} else {
    Log "runtime.json 无 pid，按进程名挑最新（旧逻辑）。"
    $oldExe = Find-CurrentExe
}
if ($null -eq $oldExe) { Fail "找不到当前运行的 exe（$runDir 下没有 DSH看门狗_V*）" }
Log "当前 exe：$oldExe"

# runtime.pid 对应进程已不存在 → 不直接 Fail：先看端口是否已释放。
# 已释放 = 停机其实已完成，按"已完成停机"继续；仍被占用 = 目标消失但端口没交出来，才 Fail。
$targetAlreadyGone = $false
if ($rtPid -gt 0) {
    $rtProcCheck = Get-Process -Id $rtPid -ErrorAction SilentlyContinue
    if ($null -eq $rtProcCheck) {
        $targetAlreadyGone = $true
        Log "runtime.json 指向的 pid $rtPid 已不在运行。"
        $portBusy = $false
        try {
            $probe = Invoke-RestMethod -Uri "http://127.0.0.1:$($rt.port)/status" -TimeoutSec 2
            if ($probe.ok) { $portBusy = $true }
        } catch { }
        if ($portBusy) {
            Fail "目标进程消失但端口 $($rt.port) 未释放（可能被另一实例占用），停机目标不一致，已中止升级。"
        }
        Log "端口 $($rt.port) 已释放 → 视为停机已完成，继续升级。"
    }
}

$shutdownOk = $false
if (-not $targetAlreadyGone) {
    try {
        $opId = "upgrade-$stamp"
        $resp = Api "POST" "/v2/admin/lifecycle" @{ operationId = $opId; expectedBootId = $rt.bootId; action = "shutdown" } $headers 20
        if ($resp.ok) { $shutdownOk = $true; Log "已请求优雅退出（操作 $opId）" }
    } catch {
        Log "优雅退出接口调用失败：$($_.Exception.Message)"
    }
}

# 2.1.19 / B：等待判据 pid 优先——轮询 Get-Process -Id $rtPid 消失即视为退出；
# Path 作二次确认，不一致只记告警、不阻塞。端口可复用只作辅助证据，绝不单独放行
# （pid 复用会误判：新进程占了端口不代表旧进程退了）。
if ($targetAlreadyGone) {
    Log "旧实例已停止（runtime pid 已先退出且端口已释放）"
} elseif ($rtPid -gt 0) {
    $deadline = (Get-Date).AddSeconds($StopTimeoutSec)
    $warnedPathMismatch = $false
    while ((Get-Date) -lt $deadline) {
        $alive = Get-Process -Id $rtPid -ErrorAction SilentlyContinue
        if ($null -eq $alive) { break }
        if (-not $warnedPathMismatch -and $alive.Path -and
            ([System.IO.Path]::GetFullPath($alive.Path) -ne $oldExe)) {
            Log "警告：pid $rtPid 仍在运行，但其 Path 已与目标 exe 不一致（pid 复用？）——仅记录，不阻塞。"
            $warnedPathMismatch = $true
        }
        Start-Sleep -Milliseconds 500
    }
    $still = Get-Process -Id $rtPid -ErrorAction SilentlyContinue
    if ($null -ne $still) {
        # 2.1.7 / M-004：停止超时一律中止升级，不再强杀后继续安装。
        # 强杀会留下未 checkpoint 的 WAL，之后拿到的"备份"不是一致快照，回滚也不可靠。
        # 此时还没动过任何文件（备份在停机之后才做），中止是安全的。
        Fail "优雅退出未在 $StopTimeoutSec 秒内完成（pid $rtPid 仍在运行：$oldExe）。已中止升级，未修改任何文件。请手动关闭看门狗后重试，或用 -StopTimeoutSec 加大等待。"
    }
    Log "旧实例已停止（pid $rtPid 已退出）"
} else {
    # 兜底（runtime.json 连 pid 都没有时）：沿用旧的按 Path 等待
    $proc = Get-Process -Name "DSH看门狗" -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $oldExe }
    $deadline = (Get-Date).AddSeconds($StopTimeoutSec)
    while ((Get-Date) -lt $deadline) {
        $alive = Get-Process -Name "DSH看门狗" -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $oldExe }
        if ($null -eq $alive) { break }
        Start-Sleep -Milliseconds 500
    }
    $still = Get-Process -Name "DSH看门狗" -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $oldExe }
    if ($null -ne $still) {
        Fail "优雅退出未在 $StopTimeoutSec 秒内完成（进程仍在运行：$oldExe）。已中止升级，未修改任何文件。请手动关闭看门狗后重试，或用 -StopTimeoutSec 加大等待。"
    }
    Log "旧实例已停止（已确认进程退出）"
}

Enter-Phase 3 "等待旧实例退出（已确认）"
# 3. 一致性快照（2.1.7 / M-004：必须在**确认进程退出之后**取）
Enter-Phase 4 "备份数据目录（停机后一致性快照）"
# 顺序改为：校验新包 → 请求优雅停机 → 等进程真退出 → 备份 → 解压 → 启动 → 校验。
# 之前是先复制再停机，WAL 模式下 db 与 -wal 可能在两次复制之间变化，拿到的不是一致快照。
$backupRoot = Join-Path $dataDir ("upgrade-backups\" + $rt.version + "-to-" + $newVersion + "-" + $stamp)
New-Item -ItemType Directory -Path $backupRoot -Force | Out-Null
foreach ($f in @("watchdog.db", "watchdog.db-wal", "watchdog.db-shm", "auth.json", "owner.key", "runtime.json")) {
    $src = Join-Path $dataDir $f
    if (Test-Path $src) { Copy-Item $src -Destination $backupRoot -Force }
}
Log "已备份数据目录到：$backupRoot（停机后取的一致性快照）"

# 新版本与所有回滚分支都沿用原端口与数据目录，否则升级后数据"丢"到默认目录。
# 必须在任何 Start-Process 之前定义。
$startArgs = @("--port", "$($rt.port)", "--data-dir", $dataDir)

# 4. 解压新版
Enter-Phase 5 "解压新版本"
if (Test-Path $dest) {
    Log "目标目录已存在，先移到 .old-$stamp"
    Move-Item $dest (Join-Path $runDir ("DSH看门狗_V" + $newVersion + ".old-" + $stamp)) -Force
}
$tmp = Join-Path $runDir (".extract-" + $stamp)
if (Test-Path $tmp) { Remove-Item $tmp -Recurse -Force }
New-Item -ItemType Directory -Path $tmp -Force | Out-Null
[System.IO.Compression.ZipFile]::ExtractToDirectory($Zip, $tmp)
$inner = Join-Path $tmp "DSH看门狗"
if (-not (Test-Path $inner)) {
    Remove-Item $tmp -Recurse -Force
    if (Test-Path $oldExe) { Start-Process -FilePath $oldExe -ArgumentList $startArgs -WorkingDirectory (Split-Path $oldExe) | Out-Null }
    Fail "新包解压后没有 DSH看门狗 目录，包结构不对"
}
Move-Item $inner $dest -Force
Remove-Item $tmp -Recurse -Force
Log "已解压到：$dest"

$newExe = Join-Path $dest "DSH看门狗.exe"
if (-not (Test-Path $newExe)) {
    Log "解压后找不到新 exe，回滚"
    if (Test-Path $oldExe) { Start-Process -FilePath $oldExe -ArgumentList $startArgs -WorkingDirectory (Split-Path $oldExe) | Out-Null }
    Fail "解压结果不完整"
}

# 5. 启动
Enter-Phase 6 "启动新版本"
try {
    Start-Process -FilePath $newExe -ArgumentList $startArgs -WorkingDirectory $dest | Out-Null
    Log "已启动新版本（端口 $($rt.port)，数据目录 $dataDir）"
} catch {
    Log "启动失败：$($_.Exception.Message)，回滚"
    Start-Process -FilePath $oldExe -ArgumentList $startArgs -WorkingDirectory (Split-Path $oldExe) | Out-Null
    Fail "新版本启动失败，已拉起旧版"
}

# 6. 校验
Enter-Phase 7 "校验新实例（版本 / schema / DSH）"
$probePort = $rt.port
$data = Wait-Port $probePort $ReadyTimeoutSec
if ($null -eq $data) {
    Log "新版本 $ReadyTimeoutSec 秒内没起来，回滚"
    Get-Process -Name "DSH看门狗" -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $newExe } | Stop-Process -Force
    Start-Process -FilePath $oldExe -ArgumentList $startArgs -WorkingDirectory (Split-Path $oldExe) | Out-Null
    Fail "新版本未就绪，已回滚到 $($rt.version)"
}

$okVersion = ($data.version -eq $newVersion)
$okDsh = ($data.dsh.state -eq "connected")
Log "新实例版本：$($data.version)  端口：$($data.port)  DSH：$($data.dsh.state)"

if (-not $okVersion) {
    Log "版本校验不通过（期望 $newVersion，实际 $($data.version)），回滚"
    Get-Process -Name "DSH看门狗" -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $newExe } | Stop-Process -Force
    Start-Process -FilePath $oldExe -ArgumentList $startArgs -WorkingDirectory (Split-Path $oldExe) | Out-Null
    Fail "版本不符，已回滚"
}

# 2.1.8：schema 也必须在裁剪旧目录之前校验通过，否则说明迁移没成功，不能动旧版本。
$okSchema = $true
try {
    $metaResp = Api "GET" "/v2/meta" $null @{ "X-Wb-Session-Id" = "wb-upgrade-script" } 15
    $newSchema = $metaResp.data.dbSchemaVersion
    Log "新实例 schema：$newSchema"
    if ($null -eq $newSchema) {
        $okSchema = $false
        Log "schema 校验：拿不到 dbSchemaVersion"
    }
} catch {
    $okSchema = $false
    Log "schema 校验请求失败：$($_.Exception.Message)"
}
if (-not $okSchema) {
    Log "schema 校验不通过，回滚（不裁剪旧版本）"
    Get-Process -Name "DSH看门狗" -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $newExe } | Stop-Process -Force
    Start-Process -FilePath $oldExe -ArgumentList $startArgs -WorkingDirectory (Split-Path $oldExe) | Out-Null
    Fail "schema 校验失败，已回滚到 $($rt.version)"
}

if (-not $okDsh) {
    Log "注意：DSH 未连接（$($data.dsh.state)）。升级本身成功，但需要重新粘 token："
    Log "     DSH 设置 → 浏览器访问 → 复制带 token 的链接 → 粘到看门狗窗口"
}

# 7. 裁剪旧版本目录（2.1.8 / B：版本 + schema 都通过后才做）
Enter-Phase 8 "裁剪旧版本目录"
Log "---- 裁剪旧版本目录（保留当前 $newVersion 与上一个 $($rt.version)）----"
$prune = Invoke-PruneOldVersions -RunRoot $runDir -KeepVersion $newVersion -PrevVersion $rt.version
if ($prune.removed.Count -gt 0) {
    Log "已删除 $($prune.removed.Count) 个旧版本目录：$($prune.removed -join ', ')"
    Log "共释放 $(Format-MB $prune.freedBytes)"
} else {
    Log "没有需要删除的旧版本目录"
}
if ($prune.kept.Count -gt 0) { Log "保留：$($prune.kept -join ', ')" }
if ($prune.skipped.Count -gt 0) { Log "跳过（运行中或删除失败）：$($prune.skipped -join ', ')" }

    # 8. 收尾
    Log "升级完成：$($rt.version) → $newVersion"
    Log "端口：$($rt.port) → $($data.port)（一般不变）"
    Log "数据备份：$backupRoot"
    Log "上一个版本目录已保留，可手动回滚：$oldExe"
    $script:ExitCode = 0
}
catch {
    # 2.1.12：任何未捕获异常都要留下可读痕迹。
    # 业务失败（Fail 抛出）已在 Fail 里写过"失败："行，这里不再重复记异常；
    # 意外异常才打印类型与堆栈。
    $script:StageFailed = $true
    $script:FailureMessage = $_.Exception.Message
    $isBiz = ($_.Exception -is [UpgradeFailure])
    if ($isBiz) {
        Log ("在第 {0}/8 阶段（{1}）中止：{2}" -f $script:Phase, $script:PhaseName, $_.Exception.Message)
    } else {
        Log ("在第 {0}/8 阶段（{1}）发生未捕获异常" -f $script:Phase, $script:PhaseName)
        Log-Exception $_
    }
    # C：如果已经停机、而新版本没起来，**自动把旧版本拉回来**，别把用户扔在"停机但没装"的状态。
    try {
        if ($oldExe -and (Test-Path -LiteralPath $oldExe)) {
            $alive = Get-Process -Name "DSH看门狗" -ErrorAction SilentlyContinue |
                Where-Object { $_.Path -eq $newExe }
            if ($null -eq $alive) {
                Log "已停机且新版未就绪，回滚启动旧版本…"
                $rollArgs = @("--port", "$($rt.port)", "--data-dir", $dataDir)
                Start-Process -FilePath $oldExe -ArgumentList $rollArgs -WorkingDirectory (Split-Path $oldExe) | Out-Null
                Start-Sleep -Seconds 3
                $back = $null
                try { $back = Wait-Port $rt.port 15 } catch { }
                if ($null -ne $back) {
                    Log ("已回滚启动旧版本（版本 " + $back.version + "，端口 " + $back.port + "）")
                } else {
                    Log "警告：已尝试拉起旧版本，但 15 秒内未就绪，请手工启动：" + $oldExe
                }
            } else {
                Log "新版进程仍在运行，跳过回滚启动"
            }
        }
    } catch {
        Log ("回滚启动也失败了：" + $_.Exception.Message + "；请手工启动：" + $oldExe)
    }
    $script:ExitCode = 1
}
finally {
    # 2.1.12：无论如何都要有终态行，绝不允许日志停在半路。
    $verdict = if ($script:StageFailed) { "失败" } else { "成功" }
    Log ("结束：rc=" + $script:ExitCode + " 结果=" + $verdict + " 最后阶段=" + $script:Phase + "/8（" + $script:PhaseName + "）")
    if ($script:StageFailed -and -not [string]::IsNullOrWhiteSpace($script:FailureMessage)) {
        Log ("失败原因：" + $script:FailureMessage)
    }
    try {
        $line = ("[{0}] 结束 rc={1} phase={2}/8 {3}" -f (Get-Date -Format "HH:mm:ss"), $script:ExitCode, $script:Phase, $script:PhaseName)
        Add-Content -Path $logPath -Value $line -Encoding UTF8
    } catch { }
}

if ($script:ExitCode -eq 0) {
    Write-Host ""
    Write-Host "升级完成。" -ForegroundColor Green
} else {
    Write-Host ""
    Write-Host "升级失败，详见日志。" -ForegroundColor Red
}
exit $script:ExitCode
