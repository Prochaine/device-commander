@echo off
rem LAN Commander pro Windows - pri prvnim spusteni vytvori virtualni prostredi a nainstaluje zavislosti.
rem
rem   run.bat                         normalni spusteni (argumenty se predaji aplikaci)
rem   run.bat --host 192.168.1.50     pridat zarizeni (typ se rozpozna sam)
rem   run.bat --demo                  vyzkouset na falesnych zarizenich (bez hardwaru)
rem
rem Prostredi je v .venv-win (.venv patri linuxovemu lc.sh).
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "DIR=%~dp0"
set "VENV=%DIR%.venv-win"
set "VPY=%VENV%\Scripts\python.exe"
set "STAMP=%VENV%\.lc-deps"

if exist "%VPY%" goto checkdeps
echo Pripravuji prostredi v %VENV% ...
call :findpython || exit /b 1
"%PY%" -m venv "%VENV%" || (echo Nepodarilo se vytvorit virtualni prostredi. & exit /b 1)
goto install

:checkdeps
rem po zmene zavislosti (pyproject.toml) se doinstaluje
if not exist "%STAMP%" goto install
"%VPY%" -c "import os,sys; sys.exit(os.path.getmtime(sys.argv[1]) > os.path.getmtime(sys.argv[2]))" "%DIR%pyproject.toml" "%STAMP%" || goto install
goto run

:install
echo Instaluji zavislosti ...
"%VPY%" -m pip install --quiet --upgrade pip
"%VPY%" -m pip install --quiet -e "%DIR%." || (echo Instalace selhala. & exit /b 1)
type nul > "%STAMP%"

:run
if /i "%~1"=="--demo" (
    shift
    goto demo
)
"%VPY%" -m lancommander %*
exit /b %errorlevel%

:demo
rem %* po shift nefunguje - posbirat zbyle argumenty rucne
set "ARGS="
:demoargs
if "%~1"=="" goto demorun
set ARGS=%ARGS% %1
shift
goto demoargs
:demorun
"%VPY%" "%DIR%tools\demo.py" %ARGS%
exit /b %errorlevel%

:findpython
rem Python 3.10+ : nejdriv spoustec py, pak python v PATH
set "PY="
for /f "delims=" %%P in ('py -3 -c "import sys; print(sys.executable if sys.version_info >= (3, 10) else '')" 2^>nul') do set "PY=%%P"
if defined PY exit /b 0
for /f "delims=" %%P in ('python -c "import sys; print(sys.executable if sys.version_info >= (3, 10) else '')" 2^>nul') do set "PY=%%P"
if defined PY exit /b 0
echo Nenalezen Python 3.10 nebo novejsi. Nainstalujte ho z https://www.python.org/downloads/
exit /b 1
