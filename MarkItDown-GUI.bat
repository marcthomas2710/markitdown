@echo off
rem Starts the MarkItDown desktop window. Double-click this file.
setlocal
cd /d "%~dp0"

rem Use the project's virtual environment if there is one, else the Python on PATH.
set "PY=python"
set "PYW=pythonw"
if exist ".venv\Scripts\python.exe" (
    set "PY=.venv\Scripts\python.exe"
    set "PYW=.venv\Scripts\pythonw.exe"
)

"%PY%" -c "import markitdown.gui" >nul 2>&1
if errorlevel 1 (
    echo MarkItDown is not installed for this Python yet.
    echo It will be installed from this folder, with all converters and drag and drop.
    echo.
    set /p ANSWER=Install now? [Y/N]: 
    if /i not "%ANSWER%"=="Y" exit /b 1
    "%PY%" -m pip install -e "packages\markitdown[all,gui]"
    if errorlevel 1 (
        echo.
        echo Installation failed. Is Python installed and on your PATH?
        pause
        exit /b 1
    )
)

start "" "%PYW%" -m markitdown.gui
