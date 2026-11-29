@echo off
rem rhm - Remote Harness MCP console menu (Windows launcher).
setlocal EnableDelayedExpansion
cd /d "%~dp0.."

if defined MESH_PYTHON if exist "%MESH_PYTHON%" (
    "%MESH_PYTHON%" -m core.menu %*
    exit /b %ERRORLEVEL%
)

if exist "%LOCALAPPDATA%\Programs\RemoteHarnessMCP\bin\rhm.env" (
    for /f "usebackq tokens=1,* delims==" %%A in ("%LOCALAPPDATA%\Programs\RemoteHarnessMCP\bin\rhm.env") do (
        if /i "%%A"=="RHM_PYTHON" set "RHM_ENV_PYTHON=%%B"
    )
    if defined RHM_ENV_PYTHON if exist "!RHM_ENV_PYTHON!" (
        "!RHM_ENV_PYTHON!" -m core.menu %*
        exit /b %ERRORLEVEL%
    )
)

for %%P in ("%LOCALAPPDATA%\Programs\Python\Launcher\py.exe" "%SystemRoot%\py.exe") do (
    if exist "%%~P" (
        "%%~P" -3 -m core.menu %*
        exit /b %ERRORLEVEL%
    )
)

for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*" "%ProgramFiles%\Python3*") do (
    if exist "%%~D\python.exe" (
        "%%~D\python.exe" -m core.menu %*
        exit /b %ERRORLEVEL%
    )
)

where py >nul 2>nul
if %ERRORLEVEL%==0 (
    py -3 -m core.menu %*
    exit /b %ERRORLEVEL%
)

python -m core.menu %*
exit /b %ERRORLEVEL%
