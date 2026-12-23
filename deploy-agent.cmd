@echo off
rem Deploys an agent host: another Docker host whose runners the dispatcher (on
rem another machine) starts and stops. Builds the images (agent, proxy and the
rem per-job runner image), starts or updates the containers, and waits until the
rem agent has reached the dispatcher. Setup first: docs\multi-machine-setup.md.
rem
rem   deploy-agent.cmd             build and start
rem   deploy-agent.cmd --no-cache  extra arguments are passed to "docker compose build"
rem
rem Before deploying over running jobs, click "drain" for this host in the
rem dispatcher's dashboard and wait for its running jobs to finish.

setlocal EnableExtensions
cd /d "%~dp0"
set "COMPOSE=docker compose -f docker-compose.agent.yml"

where docker >nul 2>nul || (
  echo [deploy] Docker is not installed or not on PATH.
  exit /b 1
)
docker info >nul 2>nul || (
  echo [deploy] Docker is not running. Start Docker Desktop and try again.
  exit /b 1
)

if not exist ".env" (
  echo [deploy] No .env found. Copy .env.example to .env and set HOST_NAME and DISPATCHER_URL.
  exit /b 1
)
findstr /b /c:"DISPATCHER_URL=https://" ".env" >nul || (
  echo [deploy] Set DISPATCHER_URL=https://^<dispatcher machine^>:8443 in .env
  exit /b 1
)
findstr /r /b /c:"HOST_NAME=[a-z0-9]" ".env" >nul || (
  echo [deploy] Set HOST_NAME in .env to this host's id, as added on the dispatcher with add-host.
  exit /b 1
)
if not exist "secrets\agent\agent.key" (
  echo [deploy] Missing secrets\agent\agent.key: the key that add-host printed on the dispatcher.
  exit /b 1
)
if not exist "secrets\agent\dispatcher.crt" (
  echo [deploy] Missing secrets\agent\dispatcher.crt: copy the dispatcher's secrets\dashboard\agent-tls.crt.
  exit /b 1
)

echo [deploy] Building images. The first runner image build takes a while.
%COMPOSE% --profile build-only build %* || goto :failed

echo [deploy] Starting the agent...
%COMPOSE% up -d || goto :failed

rem "up -d" can leave a container on the previous image after a rebuild.
call :refresh agent gh-runner-dispatcher:latest || goto :failed
call :refresh proxy gh-runner-proxy:latest || goto :failed

echo [deploy] Waiting for the agent to reach the dispatcher...
set /a TRIES=0
:wait
set "CID="
for /f %%i in ('%COMPOSE% ps -q agent') do set "CID=%%i"
if defined CID docker exec %CID% python -c "import os,sys,time; sys.exit(time.time() - os.path.getmtime('/tmp/ldr-agent-ok') > 60)" >nul 2>nul && goto :up
set /a TRIES+=1
if %TRIES% geq 30 goto :unreachable
rem ping as a sleep: "timeout" fails when input is redirected
ping -n 3 127.0.0.1 >nul
goto :wait

:up
%COMPOSE% ps
echo.
echo [deploy] Done. The agent is connected: this host shows as online in the dispatcher's dashboard.
exit /b 0

:unreachable
echo [deploy] The agent has not reached the dispatcher within a minute. Last agent log lines:
%COMPOSE% logs --tail 30 agent
exit /b 1

:failed
echo [deploy] Failed. See the output above.
exit /b 1

rem :refresh <service> <image>
:refresh
set "CID=" & set "RUNNING=" & set "BUILT="
for /f %%i in ('%COMPOSE% ps -q %1') do set "CID=%%i"
if not defined CID exit /b 0
for /f %%i in ('docker inspect --format "{{.Image}}" %CID%') do set "RUNNING=%%i"
for /f %%i in ('docker image inspect --format "{{.Id}}" %2') do set "BUILT=%%i"
if "%RUNNING%"=="%BUILT%" exit /b 0
echo [deploy] %1 is on an older image: recreating it
%COMPOSE% up -d --no-deps --force-recreate %1
exit /b %errorlevel%
