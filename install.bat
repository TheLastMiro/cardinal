@echo off
setlocal EnableDelayedExpansion

:: Проверка прав Администратора
net session >nul 2>&1
if %errorLevel% neq 0 (
    echo Requesting administrative privileges...
    powershell -Command "Start-Process '%~f0' -Verb RunAs"
    exit /b
)

set "EXE_NAME=Consul.exe"
set "EXE_PATH=%~dp0%EXE_NAME%"

if not exist "!EXE_PATH!" (
    echo [ERROR] !EXE_NAME! not found in the current directory.
    echo Please place install.bat next to !EXE_NAME!.
    pause
    exit /b
)

echo [INFO] Creating scheduled task for !EXE_NAME!...
:: /f - принудительно перезаписать если есть
:: /tn - имя задачи
:: /tr - путь к файлу
:: /sc onlogon - запуск при входе в систему
:: /rl highest - наивысшие права (без UAC)

schtasks /create /f /tn "AutoFileConverter" /tr "'!EXE_PATH!'" /sc onlogon /rl highest

if %errorLevel% equ 0 (
    echo [SUCCESS] Task created successfully.
    echo [INFO] Starting the application...
    schtasks /run /tn "AutoFileConverter"
) else (
    echo [ERROR] Failed to create scheduled task.
)

pause
