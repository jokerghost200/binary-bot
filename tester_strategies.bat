@echo off
rem Teste les strategies sur l historique (aucun ordre). Arreter le bot avant.
chcp 65001 >nul
title Test des strategies
cd /d "%~dp0"
.venv\Scripts\python.exe backtest.py %*
pause
