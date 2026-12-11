@echo off
chcp 65001 >nul
cd /d "%~dp0"
if /I "%~1"=="docker" (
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
    echo 查看管理员令牌: docker compose exec -T app cat /data/ui_token
    pause
    exit /b 0
)
where py >nul 2>&1
if %errorlevel%==0 (
    py -3 run_web.py %*
) else (
    python run_web.py %*
)
pause
