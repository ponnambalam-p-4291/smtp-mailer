@echo off
REM Compile and run SmtpMailer directly (no fat jar needed), reading config.properties
REM and message.properties from this folder by default.
REM Requires: a JDK (javac) 11+ and Maven (mvn) on PATH.
REM
REM Usage:
REM   run.bat                     uses config.properties + message.properties
REM   run.bat --to a@b.com        any flag overrides the properties files
setlocal
cd /d "%~dp0"

where javac >nul 2>nul || (echo ERROR: javac ^(a JDK 11+^) is required on PATH.& exit /b 1)
where mvn   >nul 2>nul || (echo ERROR: Maven ^(mvn^) is required to fetch the Jakarta Mail jars.& exit /b 1)

set "CLASSES=target\classes"
set "CP=target\deps.cp"

if not exist "%CP%" (
  echo Fetching dependencies via Maven ^(first run only^)...
  if not exist target mkdir target
  call mvn -q dependency:build-classpath -Dmdep.outputFile=%CP%
  if errorlevel 1 exit /b 1
)
set /p DEPS=<%CP%

if not exist "%CLASSES%" mkdir "%CLASSES%"
dir /b /s src\main\java\*.java > target\sources.txt
javac -cp "%DEPS%" -d "%CLASSES%" @target\sources.txt
if errorlevel 1 exit /b 1

java -cp "%CLASSES%;%DEPS%" com.zoho.mailtools.smtp.SmtpMailer %*
endlocal
