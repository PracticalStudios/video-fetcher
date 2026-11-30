@echo off
setlocal
cd /d "%~dp0"

REM Prefer the Python launcher, then fall back to python/python3 on PATH.
set "PY="
py -3 -c "import sys" >nul 2>nul
if not errorlevel 1 set "PY=py -3"
if not defined PY (
    python -c "import sys" >nul 2>nul
    if not errorlevel 1 set "PY=python"
)
if not defined PY (
    python3 -c "import sys" >nul 2>nul
    if not errorlevel 1 set "PY=python3"
)
if not defined PY (
    for %%V in (313 312 311 310) do (
        if not defined PY if exist "%LocalAppData%\Programs\Python\Python%%V\python.exe" (
            set "PY=%LocalAppData%\Programs\Python\Python%%V\python.exe"
        )
    )
)
if not defined PY (
    echo Python 3 was not found on PATH.
    echo Install Python from https://www.python.org/downloads/ and try again.
    pause
    exit /b 1
)

%PY% -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
if errorlevel 1 (
    echo Python 3.10 or newer is required.
    pause
    exit /b 1
)

echo Starting Video Fetcher web UI...
echo.
%PY% webui.py --open %*
set "RC=%ERRORLEVEL%"

if not "%RC%"=="0" (
    echo.
    echo webui.py exited with code %RC%.
    pause
)
exit /b %RC%
