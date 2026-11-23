@echo off
REM Harvest launcher - shortcut to avoid 200-char PowerShell commands.
REM Source of truth: scripts/windows/harvest.cmd in the WSL repo;
REM deployed to C:\Tools\harvest.cmd by scripts/shell/deploy-to-windows.sh.
REM Usage: C:\Tools\harvest DVRC
REM        C:\Tools\harvest DVRC --DryRun

set HOME_DIR=C:\Tools\DataArchive
set MANIFESTS=%HOME_DIR%\Harvester\manifests

if "%~1"=="" (
    echo Usage: harvest ^<DRIVE_CODE^> [--DryRun]
    echo.
    echo Available manifests:
    dir /b "%MANIFESTS%\harvest-*.jsonl" 2>nul
    exit /b 1
)

set DRIVE=%~1
set MANIFEST=%MANIFESTS%\harvest-%DRIVE%.jsonl
set EXTRA=
if /i "%~2"=="--DryRun" set EXTRA=-DryRun
if /i "%~2"=="-DryRun" set EXTRA=-DryRun

if not exist "%MANIFEST%" (
    echo Manifest not found: %MANIFEST%
    exit /b 1
)

echo Executing harvest for %DRIVE%...
echo Manifest: %MANIFEST%
echo.

powershell -ExecutionPolicy Bypass -File "%HOME_DIR%\harvest-execute.ps1" -Manifest "%MANIFEST%" %EXTRA%
