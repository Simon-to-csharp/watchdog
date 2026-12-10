# watchdog（DSH 看门狗）

本机中转：在 DSH 桌面端与 WorkBuddy 之间转发消息、记录握手。

## 这是什么
- 只做三件事：接消息、转消息、存握手；不判断任务完成、不决定重试
- 单机运行，只监听回环地址（127.0.0.1），不使用 7789（1.0 遗留端口）

## 目录
- `源码/` 手写实现、入口、测试、构建描述
- `文档/` 两份随包提示词（DSH / WorkBuddy）、构建须知、使用说明
- `scripts/` 升级脚本
- `updates/latest.json` 更新清单（发布时更新）

## 构建
需要 Python 3.12（**必须带 tkinter**）与 PyInstaller：

```bat
cd 源码
python build.py
```

打包完成后把 `scripts/升级看门狗.ps1`、`升级看门狗.bat` 注入包内 `DSH看门狗/` 目录，详见 `文档/构建须知.md`。

## 更新
客户端通过 `updates/latest.json` 检查新版本；安装复用 `scripts/升级看门狗.ps1`（优雅退出 → 备份 → 覆盖 → 校验 → 失败回滚）。

## 许可
MIT，见 LICENSE。
