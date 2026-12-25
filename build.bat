@echo off
rem ===========================================================================
rem  MiniReader build script
rem
rem    build.bat                   full folder build into dist
rem    build.bat lite              local-only folder build into dist-lite
rem    build.bat standard          online-books build into dist-standard
rem    build.bat full              full folder build into dist
rem    build.bat onefile           onefile build (single exe, unpacks on start)
rem    build.bat console           folder build with a debug console window
rem    build.bat clean             remove build products, never dist ZIPs
rem
rem  MR_PROFILE=lite|standard|full may also be set in the environment when no
rem  profile argument is passed. The default profile is full, and an invalid
rem  explicit value fails the build.
rem
rem  Output:
rem    dist-lite\MiniReader\MiniReader.exe       lite folder build
rem    dist-standard\MiniReader\MiniReader.exe   standard folder build
rem    dist\MiniReader\MiniReader.exe            full folder build
rem    dist-onefile\MiniReader.exe               onefile build
rem
rem  Always call PyInstaller as 'py -3.12 -m PyInstaller': pip installs
rem  pyinstaller.exe into ...\Python312\Scripts\, which is not on PATH.
rem
rem  ---- Why every byte in this file is pure ASCII (do not undo it) --------
rem  Oct 2026 fix. If the console code page is 936 (or chcp fails, or there is
rem  no real console because an IDE / launcher captured the output), cmd
rem  decodes this file as GBK. A GBK trail byte may be any byte in 0x40-0x7E,
rem  so it eats ] \ [ | ^ and Chinese fragments turn into 'commands':
rem      '<mojibake>' is not recognized as an internal or external command
rem  A Chinese rem line is not safe either: one bad byte pair can swallow CR
rem  and merge the next line into the current one. A pure ASCII file decodes
rem  identically at cp936, cp65001, and when chcp silently fails.
rem  So: comments and messages here are English on purpose. The Chinese
rem  notes for this feature live in the delivery report and docs/.
rem ===========================================================================
setlocal EnableExtensions
cd /d "%~dp0"

rem --- code page and Python output encoding ---------------------------------
rem chcp stays because tools\make_icon.py prints check marks: with the console
rem at UTF-8 they render correctly, and PYTHONIOENCODING keeps Python from
rem raising UnicodeEncodeError. If chcp fails nothing here breaks, because no
rem command below depends on the code page any more.
chcp 65001 >nul
set PYTHONIOENCODING=utf-8

set "ARG=%~1"
set "MODE=folder"
set "PROFILE=%MR_PROFILE%"
if not defined PROFILE set "PROFILE=full"

set PY=py -3.12
%PY% -c "import sys" >nul 2>nul
if not errorlevel 1 goto :have_py
set PY=py -3
%PY% -c "import sys" >nul 2>nul
if not errorlevel 1 goto :have_py
echo.
echo   Python was not found via 'py -3.12' or 'py -3'.
echo   Install Python 3.12+: https://www.python.org/downloads/
echo.
pause
exit /b 1
:have_py
set PYI=%PY% -m PyInstaller

rem A running MiniReader.exe locks every DLL under dist\NAME\_internal, so
rem PyInstaller cannot clean that folder and dies with a PermissionError.
rem Refuse early with a readable message instead of that traceback.
rem findstr decides the match, not tasklist: some Windows builds return 0 even
rem when no task matches, which would block every build.
tasklist /fi "imagename eq MiniReader.exe" /nh 2>nul | findstr /i /c:"MiniReader.exe" >nul
if errorlevel 1 goto :no_running_app
echo.
echo   MiniReader.exe is still running. Close it, then run this again:
echo   Windows keeps the DLLs under dist\...\_internal locked while it runs.
echo.
pause
exit /b 1
:no_running_app

if /i "%ARG%"=="clean" goto :clean

if /i "%ARG%"=="onefile" set "MODE=onefile"
if /i "%ARG%"=="console" set "MODE=console"
if /i "%ARG%"=="lite" set "PROFILE=lite"
if /i "%ARG%"=="standard" set "PROFILE=standard"
if /i "%ARG%"=="full" set "PROFILE=full"

if /i "%PROFILE%"=="lite" goto :profile_lite
if /i "%PROFILE%"=="standard" goto :profile_standard
if /i "%PROFILE%"=="full" goto :profile_full
echo.
echo   Unknown MR_PROFILE="%PROFILE%". Use lite, standard, or full.
echo.
pause
exit /b 2

:profile_lite
set "MR_PROFILE=lite"
set "PROFILE_DIST=dist-lite"
goto :profile_ready
:profile_standard
set "MR_PROFILE=standard"
set "PROFILE_DIST=dist-standard"
goto :profile_ready
:profile_full
set "MR_PROFILE=full"
set "PROFILE_DIST=dist"
goto :profile_ready

:profile_ready
rem Explicit legacy modes keep their historic output folders. Otherwise the
rem profile chooses its own folder so builds can coexist without collisions.
if /i "%MODE%"=="onefile" (
    set "MR_ONEFILE=1"
    set "DIST=dist-onefile"
    goto :mode_ready
)
if /i "%MODE%"=="console" (
    set "MR_CONSOLE=1"
    set "DIST=dist"
    goto :mode_ready
)
set "DIST=%PROFILE_DIST%"
:mode_ready

rem --- 1/3 generate icon and version info (build products, never committed) -
echo [1/3] build icon ...
%PY% tools\make_icon.py || goto :fail

echo [2/3] build version info ...
%PY% tools\make_version_info.py || goto :fail

rem --- 2/3 pack --------------------------------------------------------------
echo [3/3] package: profile=%MR_PROFILE%, mode=%MODE%, output=%DIST% ...
%PYI% MiniReader.spec --noconfirm --clean --distpath %DIST% || goto :fail

echo.
echo Done. Profile: %MR_PROFILE%. Output folder: %DIST%\
if exist "%DIST%\MiniReader\MiniReader.exe" echo   folder : %DIST%\MiniReader\MiniReader.exe
if exist "%DIST%\MiniReader.exe" echo   onefile: %DIST%\MiniReader.exe
echo.
rem The exe lives one level deeper in folder mode; print the path that exists.
echo Self check:
if exist "%DIST%\MiniReader\MiniReader.exe" echo   %DIST%\MiniReader\MiniReader.exe --check
if exist "%DIST%\MiniReader\MiniReader.exe" echo   %DIST%\MiniReader\MiniReader.exe --smoke 4
if exist "%DIST%\MiniReader.exe" echo   %DIST%\MiniReader.exe --check
if exist "%DIST%\MiniReader.exe" echo   %DIST%\MiniReader.exe --smoke 4
goto :eof

:clean
echo Cleaning build\ dist\MiniReader\ dist-onefile\ dist-lite\ dist-standard\ ...
if exist build            rmdir /s /q build
if exist dist\MiniReader  rmdir /s /q dist\MiniReader
if exist dist-onefile     rmdir /s /q dist-onefile
if exist dist-lite        rmdir /s /q dist-lite
if exist dist-standard    rmdir /s /q dist-standard
echo Cleaned. Kept dist archives and unrelated files (for example the release ZIP).
goto :eof

:fail
set "RC=%ERRORLEVEL%"
if "%RC%"=="0" set "RC=1"
echo.
echo Build failed, exit code %RC%.
rem Keeps the window open for double-click users; with redirected stdin (CI)
rem pause returns immediately, so automation is unaffected.
pause
exit /b %RC%
