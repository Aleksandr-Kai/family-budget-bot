@echo off
setlocal
chcp 65001 >nul

echo ===============================================
echo  Family Budget Bot - установка на Windows (WSL)
echo ===============================================
echo.

where wsl >nul 2>&1
if errorlevel 1 (
    echo WSL не найден. Нужна Windows 10 версии 2004+ или Windows 11.
    pause
    exit /b 1
)

wsl -l -q 2>nul | findstr /i "Ubuntu" >nul
if errorlevel 1 (
    net session >nul 2>&1
    if errorlevel 1 (
        echo Ubuntu ещё не установлена - для первой установки нужны права администратора.
        echo Закрой это окно и запусти install_windows.bat правой кнопкой -^> "Запуск от имени администратора".
        pause
        exit /b 1
    )
    echo ==^> Устанавливаю Ubuntu внутри WSL - это может занять несколько минут...
    wsl --install -d Ubuntu
    echo.
    echo Готово. Перезагрузи компьютер, затем:
    echo   1^) откроется окно Ubuntu - придумай имя пользователя и пароль ^(любые, только для этого^)
    echo   2^) запусти install_windows.bat ещё раз ^(уже без прав администратора^)
    pause
    exit /b 0
)

echo ==^> Ubuntu найдена, ставлю зависимости и бота...
echo.

wsl -d Ubuntu -- bash -lc "sudo apt-get update -y && sudo apt-get install -y git python3-venv python3-pip"
if errorlevel 1 goto :fail

wsl -d Ubuntu -- bash -lc "test -d ~/family-budget-bot || git clone https://github.com/Aleksandr-Kai/family-budget-bot.git ~/family-budget-bot"
if errorlevel 1 goto :fail

wsl -d Ubuntu -- bash -lc "cd ~/family-budget-bot && ./setup.sh"
if errorlevel 1 goto :fail

echo.
echo ===============================================
echo  Готово! Дальше:
echo   1^) start_windows.bat     - запустить бота и стать администратором ^(/start в Telegram^)
echo   2^) stop_windows.bat      - остановить бота
echo   3^) autostart_windows.bat - чтобы бот запускался сам при входе в Windows
echo ===============================================
pause
exit /b 0

:fail
echo.
echo Что-то пошло не так, смотри сообщения выше.
pause
exit /b 1
