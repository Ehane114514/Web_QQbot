@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if /I "%~1"=="docker" goto docker
where py >nul 2>&1
if %errorlevel%==0 (
    py -3 run_web.py %*
) else (
    python run_web.py %*
)
set "launch_code=%errorlevel%"
pause
exit /b %launch_code%

:docker
if not exist .env copy .env.example .env >nul
if /I "%~2"=="snowluma" (
    docker compose -f compose.yml -f compose.snowluma.yml up -d --build --wait
) else if /I "%~2"=="napcat" (
    docker compose -f compose.yml -f compose.napcat.yml up -d --build --wait
) else if /I "%~2"=="down" (
    docker compose -f compose.yml -f compose.snowluma.yml -f compose.napcat.yml down
) else (
    docker compose up -d --build --wait
)
set "launch_code=%errorlevel%"
if not "%launch_code%"=="0" (
    echo Docker Compose 操作失败，退出码 %launch_code%。 1>&2
) else if /I not "%~2"=="down" (
    echo 查看管理员令牌: docker compose exec -T app cat /data/ui_token
)
pause
exit /b %launch_code%
