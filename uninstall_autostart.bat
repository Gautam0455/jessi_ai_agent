@echo off
set "LNK=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\JessiAssistant.lnk"
if exist "%LNK%" (
    del /q "%LNK%"
    echo Autostart removed: "%LNK%"
) else (
    echo Autostart shortcut was not installed.
)
pause
