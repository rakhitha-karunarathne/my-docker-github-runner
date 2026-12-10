@echo off
rem Deploys the private-repo runner stack to the local Docker engine:
rem builds every image (dispatcher, proxy and the per-job runner image),
rem starts or updates the containers, and waits for the dashboard to answer.
rem
rem   deploy.cmd                 build and start
rem   deploy.cmd --no-cache      extra arguments are passed to "docker compose build"
rem
rem Before deploying over running jobs, click "pause new jobs" in the dashboard
rem and wait for the running jobs to finish.

setlocal EnableExtensions
cd /d "%~dp0"

where docker >nul 2>nul || (
  echo [deploy] Docker is not installed or not on PATH.
  exit /b 1
)
docker info >nul 2>nul || (
  echo [deploy] Docker is not running. Start Docker Desktop and try again.
  exit /b 1
)

if not exist ".env" (
  echo [deploy] No .env found: copying .env.example to .env
  copy /y ".env.example" ".env" >nul || exit /b 1
)

if not exist "secrets\tokens" mkdir "secrets\tokens"
if not exist "secrets\dashboard" mkdir "secrets\dashboard"
dir /b "secrets\tokens\*.txt" >nul 2>nul || (
  echo [deploy] WARNING: no token files in secrets\tokens. The dispatcher will serve no repos
  echo [deploy]          until you add one, for example secrets\tokens\^<your-username^>.txt
)

set "PORT=8080"
for /f "tokens=1,* delims==" %%a in ('findstr /b /c:"DASHBOARD_PORT=" ".env"') do set "PORT=%%b"

echo [deploy] Building images. The first runner image build takes a while.
docker compose --profile build-only build %* || goto :failed

echo [deploy] Starting the stack...
docker compose up -d || goto :failed

rem "up -d" can leave a container on the previous image after a rebuild.
rem Recreate any built service whose container is not on the image just built.
call :refresh dispatcher gh-runner-dispatcher:latest || goto :failed
call :refresh proxy gh-runner-proxy:latest || goto :failed

echo [deploy] Waiting for the dashboard on http://localhost:%PORT% ...
set /a TRIES=0
:wait
curl.exe -fsS -o nul "http://localhost:%PORT%/healthz" >nul 2>nul && goto :up
set /a TRIES+=1
if %TRIES% geq 60 goto :unhealthy
rem ping as a sleep: "timeout" fails when input is redirected
ping -n 3 127.0.0.1 >nul
goto :wait

:up
docker compose ps
echo.
echo [deploy] Done. Dashboard: http://localhost:%PORT%
exit /b 0

:unhealthy
echo [deploy] The dashboard did not answer within 2 minutes. Last dispatcher log lines:
docker compose logs --tail 50 dispatcher
exit /b 1

:failed
echo [deploy] Failed. See the output above.
exit /b 1

rem :refresh <service> <image>
:refresh
set "CID=" & set "RUNNING=" & set "BUILT="
for /f %%i in ('docker compose ps -q %1') do set "CID=%%i"
if not defined CID exit /b 0
for /f %%i in ('docker inspect --format "{{.Image}}" %CID%') do set "RUNNING=%%i"
for /f %%i in ('docker image inspect --format "{{.Id}}" %2') do set "BUILT=%%i"
if "%RUNNING%"=="%BUILT%" exit /b 0
echo [deploy] %1 is on an older image: recreating it
docker compose up -d --no-deps --force-recreate %1
exit /b %errorlevel%
