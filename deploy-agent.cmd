@echo off
rem Kept for hosts whose scripts still call it: deploy.cmd now deploys agents too
rem (COMPOSE_PROFILES=agent in .env, which it adds by itself where DISPATCHER_URL is set).
call "%~dp0deploy.cmd" %*
exit /b %errorlevel%
