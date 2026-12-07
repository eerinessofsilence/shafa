@echo off
setlocal EnableExtensions

set "SCRIPT_DIR=%~dp0"
for %%I in ("%SCRIPT_DIR%..") do set "PROJECT_ROOT=%%~fI"
set "PYTHON_EXE="
set "PYTHON_ARGS="

if defined SHAFA_PYTHON set "PYTHON_EXE=%SHAFA_PYTHON%"
if not defined PYTHON_EXE if exist "%PROJECT_ROOT%\.venv\Scripts\python.exe" set "PYTHON_EXE=%PROJECT_ROOT%\.venv\Scripts\python.exe"
if not defined PYTHON_EXE if exist "%PROJECT_ROOT%\venv\Scripts\python.exe" set "PYTHON_EXE=%PROJECT_ROOT%\venv\Scripts\python.exe"

if not defined PYTHON_EXE (
  where py >nul 2>nul
  if not errorlevel 1 (
    set "PYTHON_EXE=py"
    set "PYTHON_ARGS=-3"
  )
)
if not defined PYTHON_EXE (
  where python >nul 2>nul
  if not errorlevel 1 set "PYTHON_EXE=python"
)
if not defined PYTHON_EXE (
  echo Python 3.11 or newer was not found. Install Python or set SHAFA_PYTHON.
  pause
  exit /b 1
)

"%PYTHON_EXE%" %PYTHON_ARGS% -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul
if errorlevel 1 (
  echo Python 3.11 or newer is required. Install it or set SHAFA_PYTHON to the correct interpreter.
  pause
  exit /b 1
)
if /i "%PYTHON_EXE%"=="py" (
  for /f "delims=" %%P in ('py %PYTHON_ARGS% -c "import sys; print(sys.executable)"') do set "SHAFA_BACKEND_PYTHON=%%P"
) else (
  set "SHAFA_BACKEND_PYTHON=%PYTHON_EXE%"
)
if not defined SHAFA_BACKEND_PYTHON (
  echo Could not resolve the selected Python executable.
  pause
  exit /b 1
)

where npm >nul 2>nul
if errorlevel 1 (
  echo Node.js and npm were not found. Install Node.js first.
  pause
  exit /b 1
)

if not exist "%PROJECT_ROOT%\desktop-ui\node_modules" (
  echo Frontend dependencies are missing. Run: cd desktop-ui ^&^& npm ci
  pause
  exit /b 1
)

cd /d "%PROJECT_ROOT%\desktop-ui"
npm run dev
exit /b %errorlevel%
