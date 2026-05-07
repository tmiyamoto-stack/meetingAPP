#!/bin/bash
echo "=== Meeting Minutes Web App ==="
echo

if [ ! -f .env ]; then
    echo "[警告] .env が見つかりません。"
    echo ".env.example をコピーして .env を作成してください。"
    echo "  cp .env.example .env"
    exit 1
fi

echo "依存関係をインストール中..."
pip install -r requirements.txt -q 2>/dev/null || pip3 install -r requirements.txt -q

echo
echo "サーバーを起動します..."
echo "ブラウザで http://localhost:8080 を開いてください。"
echo
python server.py 2>/dev/null || python3 server.py
