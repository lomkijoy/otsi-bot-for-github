@echo off
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Создаю виртуальное окружение...
    py -m venv .venv || goto :fail
    ".venv\Scripts\python.exe" -m pip install -q --upgrade pip
    ".venv\Scripts\python.exe" -m pip install -q -r requirements.txt || goto :fail
)

if "%TELEGRAM_BOT_TOKEN%"=="" (
    if exist ".env" (
        for /f "usebackq tokens=1,* delims==" %%A in (".env") do set "%%A=%%B"
    )
)

if "%TELEGRAM_BOT_TOKEN%"=="" (
    set /p TELEGRAM_BOT_TOKEN=Вставь токен от @BotFather: 
    > ".env" echo TELEGRAM_BOT_TOKEN=%TELEGRAM_BOT_TOKEN%
)

".venv\Scripts\python.exe" bot.py
if errorlevel 1 pause
goto :end

:fail
echo Ошибка установки. Проверь, что Python установлен и доступен как "py".
pause

:end