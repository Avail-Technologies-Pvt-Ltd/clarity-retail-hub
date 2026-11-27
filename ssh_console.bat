@echo off
TITLE Clarity Retail Hub - AWS EC2 SSH Console
setlocal enabledelayedexpansion

cd /d "%~dp0"

echo ============================================================
echo   CLARITY RETAIL HUB - AWS EC2 SSH CONSOLE
echo ============================================================
echo.

set "CONFIG_FILE=%~dp0ssh_config.env"
set "RECONFIG=0"
if "%~1"=="--reconfigure" set "RECONFIG=1"
if "%~1"=="--reset" set "RECONFIG=1"

REM Read saved configuration if exists
if exist "!CONFIG_FILE!" if "!RECONFIG!"=="0" (
    for /f "usebackq tokens=1,* delims==" %%A in ("!CONFIG_FILE!") do (
        set "KEY=%%A"
        set "VAL=%%B"
        if "!KEY!"=="SSH_HOST" set "SSH_HOST=!VAL!"
        if "!KEY!"=="SSH_USER" set "SSH_USER=!VAL!"
        if "!KEY!"=="SSH_PORT" set "SSH_PORT=!VAL!"
        if "!KEY!"=="SSH_KEY" set "SSH_KEY=!VAL!"
    )
)

if "!SSH_HOST!"=="" set "RECONFIG=1"
if "!SSH_USER!"=="" set "SSH_USER=ubuntu"
if "!SSH_PORT!"=="" set "SSH_PORT=22"

REM Prompt for initial setup if not configured or reconfigure requested
if "!RECONFIG!"=="1" (
    echo [CONFIG] Setting up 1-Click SSH configuration for Clarity Retail Hub...
    echo.
    set "DEFAULT_HOST=clarityretail.co.zw"
    set /p "INPUT_HOST=Enter AWS EC2 Public IP or Hostname [Default: !DEFAULT_HOST!]: "
    if "!INPUT_HOST!"=="" set "INPUT_HOST=!DEFAULT_HOST!"
    set "SSH_HOST=!INPUT_HOST!"

    set /p "INPUT_USER=Enter SSH Username [Press Enter for !SSH_USER!]: "
    if not "!INPUT_USER!"=="" set "SSH_USER=!INPUT_USER!"

    set /p "INPUT_PORT=Enter SSH Port [Press Enter for !SSH_PORT!]: "
    if not "!INPUT_PORT!"=="" set "SSH_PORT=!INPUT_PORT!"

    echo.
    echo Searching for .pem private key files...
    set "FOUND_KEY="
    for %%f in (*.pem ..\*.pem) do (
        if "!FOUND_KEY!"=="" set "FOUND_KEY=%%~ff"
    )

    if not "!FOUND_KEY!"=="" (
        echo Detected key: !FOUND_KEY!
        set /p "INPUT_KEY=Enter path to .pem key [Press Enter to use detected key]: "
        if "!INPUT_KEY!"=="" set "INPUT_KEY=!FOUND_KEY!"
    ) else (
        set /p "INPUT_KEY=Enter path to your .pem key file (drag and drop here, or leave blank): "
    )
    REM Strip surrounding quotes
    set "INPUT_KEY=!INPUT_KEY:"=!"
    set "SSH_KEY=!INPUT_KEY!"

    (
        echo SSH_HOST=!SSH_HOST!
        echo SSH_USER=!SSH_USER!
        echo SSH_PORT=!SSH_PORT!
        echo SSH_KEY=!SSH_KEY!
    ) > "!CONFIG_FILE!"
    echo.
    echo [OK] Configuration saved to ssh_config.env!
    echo Next time you run this script, it will connect automatically in 1 click.
    echo.
)

REM Ensure private key permissions are secure on Windows (prevents OpenSSH permissions errors)
if not "!SSH_KEY!"=="" if exist "!SSH_KEY!" (
    icacls "!SSH_KEY!" /inheritance:r /grant "%USERNAME%:R" >nul 2>&1
    set "KEY_ARG=-i ^"!SSH_KEY!^""
) else (
    set "KEY_ARG="
)

echo ------------------------------------------------------------
echo  TARGET : !SSH_USER!@!SSH_HOST!:!SSH_PORT!
echo  KEY    : !SSH_KEY!
echo ------------------------------------------------------------
echo.

choice /C CR /T 2 /D C /N /M "Connecting in 2 seconds... [Press R to Reconfigure, C to Connect now]: "
if errorlevel 2 (
    call "%~f0" --reconfigure
    exit /b
)

echo.
echo Connecting to Clarity Retail Hub server...
echo.

if not "!KEY_ARG!"=="" (
    ssh -p !SSH_PORT! !KEY_ARG! !SSH_USER!@!SSH_HOST!
) else (
    ssh -p !SSH_PORT! !SSH_USER!@!SSH_HOST!
)

echo.
echo ============================================================
echo   SSH session ended.
echo ============================================================
echo.
pause
