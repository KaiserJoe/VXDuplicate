#!/bin/bash
# 绿泡分身管理 - 守护式启动（真机终端/双击运行）
# 说明: 用系统 Python 以独立后台进程启动, 可反复运行; 界面点「关闭服务」即可结束
cd "$(dirname "$0")"
PORT=8799
URL="http://127.0.0.1:$PORT"

if lsof -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "本地服务已在运行: $URL（端口 $PORT）"
  open "$URL"
  exit 0
fi

echo "正在启动绿泡分身管理（后台运行，日志 /tmp/wxclone-manager.log）..."
echo "  服务端口: $PORT"
echo "  访问地址: $URL"
( nohup env -u PYTHONHOME -u PYTHONPATH /usr/bin/python3 server.py \
    >/tmp/wxclone-manager.log 2>&1 & )

for _i in $(seq 1 25); do
  if lsof -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then break; fi
  sleep 0.3
done
open "$URL"
exit 0