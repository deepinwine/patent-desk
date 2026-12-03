@echo off
setlocal
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0" || goto error
if exist ".runtime\python\python.exe" goto bundled
where py >nul 2>nul
if errorlevel 1 goto python
py -3 app.py --open-browser
goto end
:python
python app.py --open-browser
goto end
:bundled
".runtime\python\python.exe" app.py --open-browser
:end
if not errorlevel 1 exit /b 0
:error
pause
exit /b 1
