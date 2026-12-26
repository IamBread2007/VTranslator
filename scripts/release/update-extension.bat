@echo off
setlocal
chcp 65001 >nul
title Cap nhat Manga Translator Extension
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0update-extension.ps1" %*
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" (
  echo [LOI] Cap nhat that bai (ma loi %RC%). Kiem tra ket noi mang hoac thu lai.
)
pause
exit /b %RC%
