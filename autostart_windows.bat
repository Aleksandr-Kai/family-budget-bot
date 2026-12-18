@echo off
chcp 65001 >nul
echo ===============================================
echo  Family Budget Bot - автозапуск при входе в Windows
echo ===============================================
echo.

schtasks /create /tn "FamilyBudgetBot" /tr "wsl.exe -d Ubuntu -- bash -lc ~/family-budget-bot/autostart.sh" /sc onlogon /rl limited /f

if errorlevel 1 (
    echo.
    echo Не получилось создать задачу автозапуска, смотри сообщение выше.
    pause
    exit /b 1
)

echo.
echo Готово - бот будет запускаться автоматически при каждом входе в Windows.
echo Запускаю его прямо сейчас, не дожидаясь перезахода...
schtasks /run /tn "FamilyBudgetBot"

echo.
echo Чтобы отключить автозапуск: schtasks /delete /tn "FamilyBudgetBot" /f
pause
