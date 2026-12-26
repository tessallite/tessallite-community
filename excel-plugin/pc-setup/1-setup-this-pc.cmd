@echo off
rem Tessallite Excel add-in - one-time setup of a Windows PC (Bug-10633).
rem Run as the Windows user who will use Excel (not "Run as administrator"); close Excel first.
rem The work is done by setup-this-pc.ps1 next to this file. It reports success only
rem after it has verified each step, and exits non-zero when any step failed.
rem
rem Exit codes are compared exactly (%errorlevel% neq 0), never with "if errorlevel 1":
rem certutil and other Windows tools return NEGATIVE codes on failure, which
rem "if errorlevel 1" (meaning ">= 1") reads as success.
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup-this-pc.ps1"
set RESULT=%errorlevel%
echo.
if %RESULT% neq 0 (
  echo SETUP NOT COMPLETE - fix the step marked FAILED above and run this script again.
) else (
  echo Setup done. Start Excel, then Home ^> Add-ins ^> More Add-ins ^> SHARED FOLDER ^> Tessallite ^> Add.
)
pause
exit /b %RESULT%
