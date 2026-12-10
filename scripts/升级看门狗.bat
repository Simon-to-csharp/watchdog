@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================
echo   DSH 看门狗 升级
echo ============================================
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0升级看门狗.ps1" %*
if errorlevel 1 (
  echo.
  echo 升级未完成，请查看本目录下的「升级日志-*.txt」
  pause
)
