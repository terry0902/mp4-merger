@echo off
setlocal
where py >nul 2>nul
if errorlevel 1 goto use_python
py -3 -c "import sys; assert sys.version_info >= (3, 10)" >nul 2>nul
if errorlevel 1 goto use_python
py -3 "%~dp0mp4_merger.py" %*
goto finished
:use_python
python "%~dp0mp4_merger.py" %*
:finished
if errorlevel 1 (
  echo.
  echo Install Python 3.10+ with Tcl/Tk support, then try again.
  pause
)
endlocal
