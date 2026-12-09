@echo off
cd /d "%~dp0"
powershell -NoProfile -Command "$ws = New-Object -ComObject WScript.Shell; $lnk = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup\JessiAssistant.lnk'; $s = $ws.CreateShortcut($lnk); $s.TargetPath = '%~dp0start_jessi.bat'; $s.WorkingDirectory = '%~dp0'; $s.WindowStyle = 7; $s.Description = 'Jessi AI Assistant'; $s.Save(); Write-Host 'Autostart installed:' $lnk"
pause
