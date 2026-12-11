@echo off
REM Native Windows CloudXR + the shared Magnum measurement collector.
setlocal
where python >nul 2>nul
if errorlevel 1 (
    echo ERROR: Install Python 3.10+ and add python.exe to PATH.
    exit /b 1
)
pushd "%~dp0"
python -B "%~dp0native\windows\run_measurements.py" %*
set "MEASUREMENT_EXIT_CODE=%ERRORLEVEL%"
popd
exit /b %MEASUREMENT_EXIT_CODE%
