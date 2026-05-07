@echo off
echo === Meeting Minutes Web App ===
echo.

python --version >nul 2>&1
if errorlevel 1 (
    python3 --version >nul 2>&1
    if errorlevel 1 (
        echo [エラー] Pythonが見つかりません。
        pause
        exit /b 1
    )
    set PYTHON=python3
) else (
    set PYTHON=python
)

if not exist .env (
    echo [警告] .env が見つかりません。
    echo .env.example をコピーして .env を作成してください。
    pause
    exit /b 1
)

echo 依存関係をインストール中...
%PYTHON% -m pip install -r requirements.txt -q

echo.
echo サーバーを起動します...
echo ブラウザで http://localhost:8080 を開いてください。
echo.
%PYTHON% server.py
