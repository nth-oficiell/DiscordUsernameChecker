@echo off
setlocal EnableExtensions
title NTH Checker

set "REPO_RAW=https://raw.githubusercontent.com/nth-oficiell/DiscordUsernameChecker/main"
set "FILES=checker.py config.py engine.py proxy.py ui.py wizard.py requirements.txt"

cd /d "%~dp0"

rem -- 1. Check if every file is already there ------------------------------
set "MISSING="
for %%F in (%FILES%) do (
    if not exist "%%F" set "MISSING=1"
)

rem -- 2. Download missing files from GitHub --------------------------------
if defined MISSING (
    echo Some files are missing. Downloading them from GitHub...
    where curl.exe >nul 2>nul
    if not errorlevel 1 (
        for %%F in (%FILES%) do (
            if not exist "%%F" (
                echo   Downloading %%F...
                curl.exe -fsSL --retry 3 -o "%%F" "%REPO_RAW%/%%F"
                if errorlevel 1 (
                    echo Failed to download %%F. Check your internet connection.
                    pause
                    exit /b 1
                )
            )
        )
    ) else (
        for %%F in (%FILES%) do (
            if not exist "%%F" (
                echo   Downloading %%F...
                powershell -NoProfile -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; try { Invoke-WebRequest -UseBasicParsing -Uri '%REPO_RAW%/%%F' -OutFile '%%F' } catch { exit 1 }"
                if errorlevel 1 (
                    echo Failed to download %%F. Check your internet connection.
                    pause
                    exit /b 1
                )
            )
        )
    )
)

rem -- 3. Check Python -------------------------------------------------------
where python >nul 2>nul
if errorlevel 1 (
    echo Python is not installed or not in PATH.
    echo Install Python 3.9+ from https://python.org/downloads
    echo and check "Add Python to PATH".
    pause
    exit /b 1
)

rem -- 4. Create .venv and install dependencies if needed --------------------
if not exist ".venv\Scripts\python.exe" (
    echo Creating virtual environment...
    python -m venv .venv
    if errorlevel 1 (
        echo Failed to create the virtual environment.
        pause
        exit /b 1
    )
)

".venv\Scripts\python.exe" -c "import aiohttp, rich" >nul 2>nul
if errorlevel 1 (
    echo Installing dependencies...
    ".venv\Scripts\python.exe" -m pip install --quiet --disable-pip-version-check -r requirements.txt
    if errorlevel 1 (
        echo Failed to install dependencies. Check your internet connection.
        pause
        exit /b 1
    )
)

rem -- 5. Launch --------------------------------------------------------------
".venv\Scripts\python.exe" checker.py %*
if errorlevel 1 pause
endlocal
