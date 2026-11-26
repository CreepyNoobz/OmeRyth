@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo =======================================================
echo       Tests de Validation Ultra-Rapides OmeRyth        
echo =======================================================
echo(

if not exist "bin\tests\SmokeTests.class" (
    echo [1/2] Compilation prealable du projet...
    call "%~dp0build.bat"
    if errorlevel 1 (
        echo [ERREUR] Echec de la compilation.
        pause
        exit /b 1
    )
    echo(
)

echo [Execution] Lancement de SmokeTests...
echo(
java -cp "bin;libs/*" tests.SmokeTests
set "TEST_EXIT=%ERRORLEVEL%"
echo(
if "%TEST_EXIT%"=="0" (
    echo [SUCCES] L'ensemble des 85 tests critiques a ete valide avec succes !
) else (
    echo [ERREUR] Des tests ont echoue, code %TEST_EXIT%.
)
echo(
pause
exit /b %TEST_EXIT%
