@echo off
rem Deploys this machine's part of the runner system: builds the images, starts or updates
rem the containers, and waits until they work. What runs here is COMPOSE_PROFILES in .env:
rem "dispatcher,agent", "agent" or "dispatcher". Setup: README.md, and for several machines
rem docs\multi-machine-setup.md. The Linux version is deploy.sh.
rem
rem   deploy.cmd                 build and start
rem   deploy.cmd --no-cache      extra arguments are passed to "docker compose build"
rem
rem Before deploying over running jobs, pause new jobs (or drain this host) in the
rem dashboard and wait for the running jobs to finish.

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

findstr /b /c:"COMPOSE_PROFILES=" ".env" >nul && goto :profiles
set "PROFILES=dispatcher,agent"
findstr /b /c:"DISPATCHER_URL=https://" ".env" >nul && set "PROFILES=agent"
>>".env" echo(
>>".env" echo # What this machine runs (added by deploy.cmd)
>>".env" echo COMPOSE_PROFILES=%PROFILES%
echo [deploy] Added COMPOSE_PROFILES=%PROFILES% to .env

:profiles
set "PROFILES="
set "PORT=8080"
set "URL="
set "NAME="
set "RIMAGES="
set "BASE="
for /f "usebackq tokens=1,* delims==" %%a in (`findstr /b /c:"COMPOSE_PROFILES=" ".env"`) do set "PROFILES=%%b"
for /f "usebackq tokens=1,* delims==" %%a in (`findstr /b /c:"DASHBOARD_PORT=" ".env"`) do set "PORT=%%b"
set "DHOST=localhost"
for /f "usebackq tokens=1,* delims==" %%a in (`findstr /b /c:"DASHBOARD_PUBLISH=" ".env"`) do set "DHOST=%%b"
if "%DHOST%"=="127.0.0.1" set "DHOST=localhost"
if "%DHOST%"=="0.0.0.0" set "DHOST=localhost"
for /f "usebackq tokens=1,* delims==" %%a in (`findstr /b /c:"DISPATCHER_URL=" ".env"`) do set "URL=%%b"
for /f "usebackq tokens=1,* delims==" %%a in (`findstr /b /c:"HOST_NAME=" ".env"`) do set "NAME=%%b"
for /f "usebackq tokens=1,* delims==" %%a in (`findstr /b /c:"RUNNER_IMAGES=" ".env"`) do set "RIMAGES=%%b"
for /f "usebackq tokens=1,* delims==" %%a in (`findstr /b /c:"RUNNER_IMAGE=" ".env"`) do set "BASE=%%b"
if not defined BASE set "BASE=gh-runner:latest"
set "COMPOSE_PROFILES=%PROFILES%"
set "DISPATCHER="
set "AGENT="
for %%p in (%PROFILES%) do (
  if /i "%%p"=="dispatcher" set "DISPATCHER=1"
  if /i "%%p"=="agent" set "AGENT=1"
)
if not defined DISPATCHER if not defined AGENT (
  echo [deploy] COMPOSE_PROFILES in .env must be dispatcher,agent or agent or dispatcher.
  exit /b 1
)

if not exist "secrets\tokens" mkdir "secrets\tokens"
if not exist "secrets\dashboard" mkdir "secrets\dashboard"
if not exist "secrets\agent" mkdir "secrets\agent"
if defined DISPATCHER goto :check_dispatcher

if /i not "%URL:~0,8%"=="https://" (
  echo [deploy] Set DISPATCHER_URL=https://^<dispatcher machine^>:8443 in .env
  exit /b 1
)
if "%NAME%"=="" goto :noname
if /i "%NAME%"=="local" goto :noname
if not exist "secrets\agent\agent.key" (
  echo [deploy] Missing secrets\agent\agent.key: the key shown when the host was added.
  exit /b 1
)
if not exist "secrets\agent\dispatcher.crt" (
  echo [deploy] Missing secrets\agent\dispatcher.crt: the certificate shown when the host was added.
  exit /b 1
)
goto :build

:noname
echo [deploy] Set HOST_NAME in .env to this host's id, as added in the dispatcher's dashboard.
exit /b 1

:check_dispatcher
dir /b "secrets\tokens\*.txt" >nul 2>nul || (
  echo [deploy] No token files in secrets\tokens. Add one, for example secrets\tokens\^<your-username^>.txt
  exit /b 1
)
if not "%URL%"=="" (
  echo [deploy] This machine runs the dispatcher, so leave DISPATCHER_URL empty in .env.
  exit /b 1
)

:build
set "IMAGES=dispatcher"
if defined AGENT set "IMAGES=dispatcher proxy runner-image"
echo [deploy] Building images. The first runner image build takes a while.
docker compose build %* %IMAGES% || goto :failed
if defined AGENT if defined RIMAGES for %%i in (%RIMAGES%) do call :image %%i || goto :failed

echo [deploy] Starting (%PROFILES%)...
docker compose up -d --remove-orphans || goto :failed

rem "up -d" can leave a container on the previous image after a rebuild.
rem Recreate any built service whose container is not on the image just built.
if defined DISPATCHER call :refresh dispatcher gh-runner-dispatcher:latest || goto :failed
if defined AGENT call :refresh agent gh-runner-dispatcher:latest || goto :failed
if defined AGENT call :refresh proxy gh-runner-proxy:latest || goto :failed

if not defined DISPATCHER goto :wait_agent
echo [deploy] Waiting for the dashboard on http://localhost:%PORT% ...
set /a TRIES=0
:wait_dashboard
curl.exe -fsS -o nul "http://localhost:%PORT%/healthz" >nul 2>nul && goto :wait_agent
set /a TRIES+=1
if %TRIES% geq 60 (
  set "SERVICE=dispatcher"
  goto :notready
)
rem ping as a sleep: "timeout" fails when input is redirected
ping -n 3 127.0.0.1 >nul
goto :wait_dashboard

:wait_agent
if not defined AGENT goto :up
echo [deploy] Waiting for the agent to reach the dispatcher...
set /a TRIES=0
:wait_sync
docker compose exec -T agent python -c "import os,sys,time; sys.exit(time.time() - os.path.getmtime('/tmp/ldr-agent-ok') > 60)" >nul 2>nul && goto :up
set /a TRIES+=1
if %TRIES% geq 60 (
  set "SERVICE=agent"
  goto :notready
)
ping -n 3 127.0.0.1 >nul
goto :wait_sync

:up
docker compose ps
echo.
if defined DISPATCHER echo [deploy] Done. Dashboard: http://%DHOST%:%PORT%
if not defined DISPATCHER echo [deploy] Done. This host shows as online in the dispatcher's dashboard.
exit /b 0

:notready
echo [deploy] It isn't ready after 2 minutes. Last log lines of the %SERVICE%:
docker compose logs --tail 40 %SERVICE%
exit /b 1

:failed
echo [deploy] Failed. See the output above.
exit /b 1

rem :image <name>: one of RUNNER_IMAGES, built on top of the standard runner image
:image
if not exist "images\%~1\Dockerfile" (
  echo [deploy] RUNNER_IMAGES in .env lists %~1, but there is no images\%~1\Dockerfile
  exit /b 1
)
echo [deploy] Building the %~1 runner image...
docker build --build-arg "BASE=%BASE%" -t "gh-runner-%~1:latest" "images\%~1"
exit /b %errorlevel%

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
