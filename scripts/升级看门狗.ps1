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

function Fail([string]$msg) {
    Log "失败：$msg"
    Log "日志：$logPath"
    exit 1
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
    foreach ($p in $alive) { if (Test-Path $p.Path) { return $p.Path } }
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
$script:VersionDirPattern = '^DSH看门狗_V(\d+\.\d+\.\d+)$'

function Get-VersionDirName([string]$version) {
    return "DSH看门狗_V" + $version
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

function Resolve-RunRoot([string]$exePath) {
    <#
      求"规范运行根"：所有 DSH看门狗_V<ver> 目录都应该排在同一层，那一层就是规范根。

      规则（2.1.8 / A）：
        1) 从 exe 所在目录开始向上走；
        2) 只要**当前这一层**的名字匹配 DSH看门狗_Vx.y.z，说明这一层是版本目录，
           它的父目录就是规范根，立刻返回；
        3) 不匹配就继续上一层，直到盘符根为止；
        4) 一路都没匹配（用户把 exe 解压进了裸包装目录，比如
           DSH-Watchdog_V2.1.6\DSH看门狗\），则返回**exe 目录的父目录**——
           这样新版本会装在包装目录旁边，而不是嵌进包装目录里。
      这样无论旧目录是规范的 DSH看门狗_V2.1.7 还是不自报版本的包装目录，
      都不会每升一次就多嵌一层。
    #>
    $probe = $exePath
    while ($probe) {
        $parent = Split-Path -Parent $probe
        if ([string]::IsNullOrWhiteSpace($parent)) { break }
        if (Test-VersionDirName (Split-Path -Leaf $probe)) {
            return $parent
        }
        if ($parent -eq $probe) { break }
        $probe = $parent
    }
    # 没找到版本目录：说明 exe 被解压在"包装目录"里，例如
    #   DSH-Watchdog_V2.1.6\DSH看门狗\DSH看门狗.exe
    # 此时要跳到**包装目录的上一级**，否则新版本还会嵌在包装目录里面。
    # 从 exe 目录往上找，取第一个"名字不像版本目录、也不像 DSH看门狗"的层作为根。
    $exeDir = Split-Path -Parent $exePath
    $probe = $exeDir
    for ($i = 0; $i -lt 3; $i++) {
        $parent = Split-Path -Parent $probe
        if ([string]::IsNullOrWhiteSpace($parent)) { break }
        $leaf = Split-Path -Leaf $probe
        # 丢掉的层：叫 DSH看门狗、或匹配 DSH*_V<ver> 这种包装名
        if ($leaf -eq "DSH看门狗" -or (Test-VersionDirName $leaf) -or
            ($leaf -match '^DSH[-_]Watchdog_V\d+\.\d+\.\d+$')) {
            $probe = $parent
            continue
        }
        break
    }
    $root = Split-Path -Parent $probe
    if ([string]::IsNullOrWhiteSpace($root)) { return $probe }
    return $root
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

Log "==== 看门狗升级 $stamp ===="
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

if ($DryRun) {
    Log "[DryRun] 将执行：校验新包（已通过） → 优雅停机 $($rt.version) → 等进程退出 → 备份数据目录 → 解压到 $dest → 以端口 $($rt.port) 启动 → 校验版本"
    Log "[DryRun] 未做任何改动。"
    exit 0
}

# 2. 请求优雅停机并等待进程退出
$ownerKey = (Get-Content (Join-Path $dataDir "owner.key") -Raw).Trim()
$headers = @{ "X-Wb-Session-Id" = "wb-upgrade-script"; "X-Watchdog-Owner" = $ownerKey }
$oldExe = Find-CurrentExe
if ($null -eq $oldExe) { Fail "找不到当前运行的 exe（$runDir 下没有 DSH看门狗_V*）" }
Log "当前 exe：$oldExe"

$shutdownOk = $false
try {
    $opId = "upgrade-$stamp"
    $resp = Api "POST" "/v2/admin/lifecycle" @{ operationId = $opId; expectedBootId = $rt.bootId; action = "shutdown" } $headers 20
    if ($resp.ok) { $shutdownOk = $true; Log "已请求优雅退出（操作 $opId）" }
} catch {
    Log "优雅退出接口调用失败：$($_.Exception.Message)"
}

$proc = Get-Process -Name "DSH看门狗" -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $oldExe }
$deadline = (Get-Date).AddSeconds($StopTimeoutSec)
while ((Get-Date) -lt $deadline) {
    $alive = Get-Process -Name "DSH看门狗" -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $oldExe }
    if ($null -eq $alive) { break }
    Start-Sleep -Milliseconds 500
}
$still = Get-Process -Name "DSH看门狗" -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $oldExe }
if ($null -ne $still) {
    # 2.1.7 / M-004：停止超时一律中止升级，不再强杀后继续安装。
    # 强杀会留下未 checkpoint 的 WAL，之后拿到的"备份"不是一致快照，回滚也不可靠。
    # 此时还没动过任何文件（备份在停机之后才做），中止是安全的。
    Fail "优雅退出未在 $StopTimeoutSec 秒内完成（进程仍在运行：$oldExe）。已中止升级，未修改任何文件。请手动关闭看门狗后重试，或用 -StopTimeoutSec 加大等待。"
}
Log "旧实例已停止（已确认进程退出）"

# 3. 一致性快照（2.1.7 / M-004：必须在**确认进程退出之后**取）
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
try {
    Start-Process -FilePath $newExe -ArgumentList $startArgs -WorkingDirectory $dest | Out-Null
    Log "已启动新版本（端口 $($rt.port)，数据目录 $dataDir）"
} catch {
    Log "启动失败：$($_.Exception.Message)，回滚"
    Start-Process -FilePath $oldExe -ArgumentList $startArgs -WorkingDirectory (Split-Path $oldExe) | Out-Null
    Fail "新版本启动失败，已拉起旧版"
}

# 6. 校验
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
Write-Host ""
Write-Host "升级完成。" -ForegroundColor Green
exit 0
