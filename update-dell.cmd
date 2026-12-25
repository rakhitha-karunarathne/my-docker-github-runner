@echo off
rem Copies this repository's committed code to the Dell's shared folder, for an
rem agent host that has no git. The Dell keeps its own .env and secrets\.
rem
rem   update-dell.cmd                  copy to the default share below
rem   update-dell.cmd \\host\share\dir copy somewhere else
rem
rem Then, on the Dell, run setup-dell.cmd (or deploy.cmd). The laptop and the Dell must run the
rem same version, so update the Dell whenever you deploy a new version here.
rem Before a Dell update, click "drain" for dell in the dashboard and wait for its
rem running jobs to finish.

setlocal EnableExtensions
cd /d "%~dp0"
set "DEST=%~1"
if not defined DEST set "DEST=\\192.168.1.77\git-hub-runner-workspace\my-docker-github-runner"

if not exist "%DEST%\" (
  echo [update] Can't reach %DEST%. Is the Dell on and the folder shared?
  exit /b 1
)
for /f %%i in ('git rev-parse --short HEAD') do set "REV=%%i"
git status --porcelain --untracked-files=no | findstr . >nul && (
  echo [update] Note: uncommitted changes here are not copied. Copying commit %REV%.
)

set "TMPDIR=%TEMP%\ldr-dell-%RANDOM%%RANDOM%"
mkdir "%TMPDIR%" || exit /b 1
git archive --format=tar HEAD | "%SystemRoot%\System32\tar.exe" -xf - -C "%TMPDIR%"
if errorlevel 1 (
  echo [update] Could not export the code.
  rmdir /s /q "%TMPDIR%"
  exit /b 1
)

echo [update] Copying commit %REV% to %DEST% ...
rem /MIR also deletes files removed from the repository; .env and secrets\ are kept.
robocopy "%TMPDIR%" "%DEST%" /MIR /XD secrets .git /XF .env COPIED-FROM.txt /NFL /NDL /NJH /NP /R:2 /W:2
set "RC=%errorlevel%"
rmdir /s /q "%TMPDIR%"
if %RC% geq 8 (
  echo [update] Copy failed ^(robocopy %RC%^).
  exit /b 1
)
> "%DEST%\COPIED-FROM.txt" echo %REV%
echo.
echo [update] Done. On the Dell, run setup-dell.cmd to rebuild and restart its agent.
exit /b 0
