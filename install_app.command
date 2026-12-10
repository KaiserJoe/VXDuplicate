#!/bin/bash
# ============================================================
#  微信分身管理 — 一键安装到 /Applications（真机终端运行）
#  用法: 在终端执行  ./install_app.command
# ============================================================
set -e
SRC="$(cd "$(dirname "$0")" && pwd)/微信分身管理.app"
DST="/Applications/微信分身管理.app"

if [ ! -d "$SRC" ]; then
  echo "✗ 找不到应用包: $SRC"; exit 1
fi

echo "› 正在安装到: $DST"
if [ -d "$DST" ]; then rm -rf "$DST"; fi
if cp -R "$SRC" "$DST" 2>/dev/null; then
  :
else
  # 权限不足时提示提权
  echo "提示: /Applications 无写权限，尝试 sudo 安装..."
  sudo cp -R "$SRC" "$DST"
fi

# 允许自定义 App(首次因来源未公证会提示; 也可在提示时右键->打开)
sudo xattr -dr com.apple.quarantine "$DST" 2>/dev/null || true

echo ""
echo "✔ 已安装。接下来请任选一种方式随时启动："
echo "   1) 双击 /Applications/ 里的「微信分身管理」"
echo "   2) 直接把它拖到 Dock / 启动台，单击即可启动"
echo "   3) (可选) 让它开机自动启动：见下方备注"
echo ""
echo "提示: 应用前台运行时 Dock 图标会常驻，退出即停止本地服务。"