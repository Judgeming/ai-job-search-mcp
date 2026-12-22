@echo off
setlocal EnableExtensions

set "REPO_DIR=%~dp0"
if "%REPO_DIR:~-1%"=="\" set "REPO_DIR=%REPO_DIR:~0,-1%"
set "VENV_DIR=%REPO_DIR%\.venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
set "VENV_BIN=%VENV_DIR%\Scripts\ai-job-search-mcp.exe"

if not "%AI_JOB_SEARCH_REINSTALL%"=="1" if exist "%VENV_PY%" (
    "%VENV_PY%" -c "import ai_job_search_mcp, mcp, pypdf, pypdfium2, PIL, yaml, starlette, uvicorn" >nul 2>nul
    if not errorlevel 1 goto run_connect
)

where uv >nul 2>nul
if not errorlevel 1 (
    if not exist "%VENV_PY%" (
        uv venv "%VENV_DIR%" 1>&2
        if errorlevel 1 goto fail
    )
    uv pip install --python "%VENV_PY%" -e "%REPO_DIR%" 1>&2
    if errorlevel 1 goto fail
    goto run_connect
)

set "BOOTSTRAP_PY="
for %%P in ("py -3" "python" "python3") do (
    %%~P -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul
    if not errorlevel 1 (
        set "BOOTSTRAP_PY=%%~P"
        goto found_python
    )
)

echo ERROR: Python 3.11 or newer (or uv) is required to run connect. 1>&2
set "EXIT_CODE=1"
goto maybe_pause

:found_python
if not exist "%VENV_PY%" (
    %BOOTSTRAP_PY% -m venv "%VENV_DIR%" 1>&2
    if errorlevel 1 goto fail
)
"%VENV_PY%" -m pip install -e "%REPO_DIR%" 1>&2
if errorlevel 1 goto fail

:run_connect
if exist "%VENV_BIN%" (
    "%VENV_BIN%" %*
) else (
    "%VENV_PY%" -m ai_job_search_mcp %*
)
set "EXIT_CODE=%ERRORLEVEL%"
goto maybe_pause

:fail
set "EXIT_CODE=%ERRORLEVEL%"
if "%EXIT_CODE%"=="0" set "EXIT_CODE=1"

:maybe_pause
if "%~1"=="" if not defined AI_JOB_SEARCH_NO_PAUSE (
    setlocal EnableDelayedExpansion
    echo(!CMDCMDLINE! | find /i "/c" >nul
    if not errorlevel 1 (
        echo(!CMDCMDLINE! | find /i "%~nx0" >nul
        if not errorlevel 1 pause
    )
    endlocal
)

exit /b %EXIT_CODE%
