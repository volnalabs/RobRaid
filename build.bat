@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul 2>nul
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

echo ============================================
echo   RobRun Raid Guard - Local Windows Build
echo ============================================

where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python 3.11+ не найден в PATH.
    exit /b 1
)

if not exist ".venv" (
    echo [1/4] Создание виртуального окружения .venv...
    python -m venv .venv
    if errorlevel 1 exit /b 1
)

call .venv\Scripts\activate.bat
if errorlevel 1 exit /b 1

echo [2/4] Установка зависимостей и PyInstaller...
python -m pip install --upgrade pip
pip install -r requirements.txt "pyinstaller>=6.10,<7.0"
if errorlevel 1 exit /b 1

echo [3/4] Проверка синтаксиса и запуска в режиме IDLE...
python -m compileall -q src
if errorlevel 1 exit /b 1

python src\main.py --headless-check
if errorlevel 1 exit /b 1

echo [4/4] Сборка RobRunRaidGuard.exe...
pyinstaller --clean --noconfirm build.spec
if errorlevel 1 exit /b 1

if exist "dist\RobRunRaidGuard.exe" (
    echo.
    echo [OK] Сборка завершена успешно: dist\RobRunRaidGuard.exe
) else (
    echo [ERROR] Итоговый файл dist\RobRunRaidGuard.exe не найден.
    exit /b 1
)

endlocal
