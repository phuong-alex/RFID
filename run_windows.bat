@echo off
setlocal
cd /d "%~dp0"

rem Prefer the Python 3.11 installation shown in the user's error screenshot.
py -3.11 --version >nul 2>&1
if errorlevel 1 set "PYSEL=py -3"
if not defined PYSEL set "PYSEL=py -3.11"

if not exist .venv (
  %PYSEL% -m venv --system-site-packages .venv
  if errorlevel 1 goto failed
)

call .venv\Scripts\activate.bat

rem If this venv was made by an earlier version without system packages,
rem rebuild it to reuse a globally installed PySide6 when available.
python -c "import PySide6" >nul 2>&1
if errorlevel 1 (
  %PYSEL% -c "import PySide6" >nul 2>&1
  if not errorlevel 1 (
    call deactivate
    rmdir /s /q .venv
    %PYSEL% -m venv --system-site-packages .venv
    if errorlevel 1 goto failed
    call .venv\Scripts\activate.bat
  )
)

python -c "import PySide6" >nul 2>&1
if errorlevel 1 (
  echo Installing PySide6...
  python -m pip install "PySide6>=6.8,<7"
  if errorlevel 1 goto dependency_failed
)

python -c "from sllurp.llrp import LLRPReaderClient, LLRPReaderConfig" >nul 2>&1
if errorlevel 1 (
  echo Installing sllurp API 3.x...
  python -m pip install --upgrade "sllurp>=3.0,<4"
  if errorlevel 1 goto dependency_failed
)

python -c "import openpyxl" >nul 2>&1
if errorlevel 1 (
  echo Installing openpyxl for Excel support...
  python -m pip install "openpyxl>=3.1,<4"
  if errorlevel 1 goto dependency_failed
)

python epc_check_python.py
goto end

:dependency_failed
echo.
echo Could not install a required package. Check your internet connection and install 64-bit Python 3.11.
pause
goto end

:failed
echo.
echo Could not create the Python environment. Install 64-bit Python 3.11 with the py launcher.
pause
:end
