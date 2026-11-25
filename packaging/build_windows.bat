@echo off
setlocal EnableExtensions EnableDelayedExpansion

cd /d "%~dp0.."
if not exist "pyproject.toml" (
    echo ERROR: project root was not found.
    goto :error
)

where python >nul 2>&1
if errorlevel 1 (
    echo ERROR: Python was not found on PATH. Install Python 3.11 or newer and try again.
    goto :error
)

python -c "import sys; assert sys.version_info >= (3, 11), 'Python 3.11 or newer is required'"
if errorlevel 1 (
    echo ERROR: Python 3.11 or newer is required.
    goto :error
)

python -c "import PyInstaller, PySide6, serial, telnetlib3, mcp, uvicorn, regex" >nul 2>&1
if errorlevel 1 (
    echo Required build dependencies are missing.
    set "INSTALL_DEPS="
    set /p INSTALL_DEPS=Install requirements.txt and requirements-dev.txt now? [Y/n]
    if /I not "!INSTALL_DEPS!"=="N" (
        python -m pip install -r requirements.txt -r requirements-dev.txt
        if errorlevel 1 (
            echo ERROR: dependency installation failed.
            goto :error
        )
    ) else (
        echo ERROR: build dependencies are required.
        goto :error
    )
)

if exist "build" rmdir /s /q "build"
if errorlevel 1 (
    echo ERROR: could not remove the project build directory.
    goto :error
)
if exist "dist" rmdir /s /q "dist"
if errorlevel 1 (
    echo ERROR: could not remove the project dist directory.
    goto :error
)

python -m PyInstaller --noconfirm --clean packaging\SerialTelnetBridge.spec
if errorlevel 1 (
    echo ERROR: PyInstaller build failed.
    goto :error
)

if not exist "dist\SerialTelnetBridge\SerialTelnetBridge.exe" (
    echo ERROR: expected executable was not produced.
    goto :error
)

echo Build succeeded: dist\SerialTelnetBridge\SerialTelnetBridge.exe
pause
exit /b 0

:error
pause
exit /b 1
