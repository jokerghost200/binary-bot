@echo off
rem ============================================================
rem  Lancement du bot de trading : double-clic sur ce fichier.
rem  - active l'environnement virtuel .venv
rem  - lance bot.py
rem  - relance automatiquement le bot s'il plante (pas si tu l'arretes avec Ctrl+C)
rem ============================================================
chcp 65001 >nul
title Bot Algo Trading
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8

if not exist ".venv\Scripts\activate.bat" (
    echo [ERREUR] Environnement virtuel .venv introuvable dans %~dp0
    echo Cree-le avec :  py -m venv .venv  puis  .venv\Scripts\pip install -r requirements.txt
    pause
    exit /b 1
)
call ".venv\Scripts\activate.bat"

:start
echo.
echo ===== Demarrage du bot  %date% %time% =====
python bot.py
if %errorlevel%==0 goto fin

echo.
echo [!] Le bot s'est arrete sur une erreur (code %errorlevel%). Relance dans 15 secondes...
echo     Ferme cette fenetre pour annuler.
timeout /t 15 /nobreak >nul
goto start

:fin
echo.
echo Bot arrete.
pause
