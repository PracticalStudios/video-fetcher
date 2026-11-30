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

REM Drag a link onto this file, or just double-click and paste one.
if "%~1"=="" (
    set /p "LINK=Paste a video page URL and press Enter: "
) else (
    set "LINK=%~1"
)
if not defined LINK (
    echo No link given.
    pause
    exit /b 1
)

echo.
echo Fetching "%LINK%"
echo.
%PY% find_m3u8_diag.py "%LINK%" --delete-segments
set "RC=%ERRORLEVEL%"

echo.
if not "%RC%"=="0" (
    echo find_m3u8_diag.py exited with code %RC%.
) else (
    echo Done. The mp4 is in the out folder.
)
pause
exit /b %RC%
