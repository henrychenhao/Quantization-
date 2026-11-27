#!/bin/bash
# ============================================================
# 一键启动 A股量化 Web 控制台
#   用法:  ./start_dev.sh [端口]     默认端口 8000
#   停止:  bash start_dev.sh stop
# 日志:   .temp/web.log
# ============================================================
cd "$(dirname "$0")"

# 用法: ./start_dev.sh [端口]  |  ./start_dev.sh stop [端口]
if [ "$1" = "stop" ]; then
  PORT="${2:-8000}"
  PID="$(pgrep -f "main.py serve --port $PORT" | head -1)"
  if [ -n "$PID" ]; then kill "$PID" && echo "已停止 Web 服务（PID $PID）"; else echo "未发现运行中的服务（端口 $PORT）"; fi
  exit 0
fi
PORT="${1:-8000}"

# 端口占用检查：已在运行则提示
if lsof -i ":$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "端口 $PORT 已被占用——服务可能已在运行。"
  echo "  停止:  bash $0 stop"
  lsof -i ":$PORT" -sTCP:LISTEN | tail -1
  exit 1
fi

mkdir -p .temp
nohup .venv/bin/python main.py serve --port "$PORT" > .temp/server.log 2>&1 &

sleep 3
if lsof -i ":$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "✔ 量化控制台已启动： http://127.0.0.1:$PORT"
  echo "  日志: .temp/server.log   |   停止: bash $0 stop"
else
  echo "✘ 启动失败，查看日志: tail -50 .temp/server.log"
fi