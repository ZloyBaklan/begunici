@echo off
setlocal
chcp 65001 >nul

set "PROJECT_DIR=%~dp0"
set "PYTHON_EXE="
set "PYTHON_ARGS="

if exist "%PROJECT_DIR%venv\Scripts\python.exe" (
    "%PROJECT_DIR%venv\Scripts\python.exe" -c "print('ok')" >nul 2>nul
    if not errorlevel 1 set "PYTHON_EXE=%PROJECT_DIR%venv\Scripts\python.exe"
)

if "%PYTHON_EXE%"=="" (
    where py >nul 2>nul
    if not errorlevel 1 (
        set "PYTHON_EXE=py"
        set "PYTHON_ARGS=-3"
    )
)

if "%PYTHON_EXE%"=="" (
    where python >nul 2>nul
    if not errorlevel 1 set "PYTHON_EXE=python"
)

if "%PYTHON_EXE%"=="" (
    echo Python не найден. Установите Python 3.11+ и проверьте, что он доступен в PATH.
    pause
    exit /b 1
)

"%PYTHON_EXE%" %PYTHON_ARGS% -m pip show hidapi >nul 2>nul
if errorlevel 1 (
    echo Устанавливаю hidapi...
    "%PYTHON_EXE%" %PYTHON_ARGS% -m pip install hidapi==0.14.0.post4
    if errorlevel 1 (
        echo Не удалось установить hidapi.
        pause
        exit /b 1
    )
)

echo Запускаю помощник сканера DEJ-380...
"%PYTHON_EXE%" %PYTHON_ARGS% "%PROJECT_DIR%scanner_agent.py"
if errorlevel 1 (
    pause
    exit /b 1
)
