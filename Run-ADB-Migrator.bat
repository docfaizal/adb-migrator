@echo off
title adb-migrator
python "%~dp0adb_migrator.py" %*
if errorlevel 1 pause
