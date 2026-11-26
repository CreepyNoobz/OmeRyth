@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo =======================================================
echo           Compilation et Construction d'OmeRyth        
echo =======================================================
echo.

powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File "%~dp0build.ps1" %*
if %ERRORLEVEL% NEQ 0 (
    echo.
    echo [ERREUR] La compilation a echoue avec le code %ERRORLEVEL%.
    pause
    exit /b %ERRORLEVEL%
)

echo.
echo [SUCCES] Compilation terminee avec succes !

if "%1"=="test" goto run_tests
if "%1"=="--test" goto run_tests
goto end

:run_tests
echo.
echo [Tests] Lancement de la suite SmokeTests en memoire...
java -cp "bin;libs/*" tests.SmokeTests
if %ERRORLEVEL% NEQ 0 (
    echo [ERREUR] Echec des tests.
    pause
    exit /b %ERRORLEVEL%
)

:end
echo.
pause
exit /b 0
