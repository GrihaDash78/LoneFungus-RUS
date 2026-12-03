@echo off
setlocal
chcp 65001 >nul
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"
cd /d "%~dp0"

rem Pick a Python that already has the libraries the patcher needs.
set "PY="
for %%C in ("py -3" "python" "python3" "py -3.13" "py -3.12" "py -3.11" "py -3.10" "py -3.9" "py -3.8") do (
    if not defined PY (
        %%~C -c "import PIL, zopfli, fontTools" >nul 2>nul
        if not errorlevel 1 set "PY=%%~C"
    )
)
rem No interpreter with the libraries: fall back to any Python, so the
rem patcher can print the exact pip command for it.
if not defined PY (
    for %%C in ("py -3" "python" "python3") do (
        if not defined PY (
            %%~C -c "import sys" >nul 2>nul
            if not errorlevel 1 set "PY=%%~C"
        )
    )
)
if not defined PY (
    echo.
    echo Python 3 was not found on this computer.
    echo Install it from https://www.python.org/downloads/
    echo and tick "Add python.exe to PATH" during setup.
    echo.
    pause
    exit /b 2
)

%PY% "%~dp0patcher\install.py"
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" echo Installation failed. Read the message above and install.log.
pause
exit /b %RC%
