#!/bin/bash
# 构建 绿泡分身管理.app —— 一条命令从源码产出可运行的完整应用包
# 用法: ./build.sh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
APP="$ROOT/绿泡分身管理.app"
RES="$APP/Contents/Resources"
LOGO="$ROOT/brand/logo-1024.png"
VER="$(sed -n 's/^APP_VERSION = "\(.*\)"/\1/p' "$ROOT/server.py")"
[ -n "$VER" ] || { echo "! 无法从 server.py 读取 APP_VERSION"; exit 1; }

echo "› 编译窗口壳 (arm64 + x86_64)"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$RES"
clang -fobjc-arc -O -arch arm64 -arch x86_64 \
      -framework Cocoa -framework WebKit \
      -o "$APP/Contents/MacOS/manager" "$ROOT/app-shell/main.m"

echo "› 打包 Python 运行时 (零依赖分发)"
python3 -c 'import PyInstaller' 2>/dev/null || {
  echo "  ! 缺少 PyInstaller，请先执行: python3 -m pip install --user pyinstaller"; exit 1; }
RTMP="$(mktemp -d)"
PYINSTALLER_CONFIG_DIR="$RTMP/cache" python3 -m PyInstaller --noconfirm --clean --onedir \
      --name server --target-arch universal2 \
      --distpath "$RTMP/dist" --workpath "$RTMP/build" --specpath "$RTMP" \
      --exclude-module tkinter --exclude-module unittest --exclude-module doctest \
      --exclude-module pydoc --exclude-module lib2to3 --exclude-module asyncio \
      --exclude-module test \
      "$ROOT/server.py" 2>&1 | tail -3
cp -R "$RTMP/dist/server" "$RES/server"
rm -rf "$RTMP"

echo "› 复制资源"
cp "$ROOT/server.py" "$RES/server.py"
cp "$ROOT/page.html" "$RES/page.html"

echo "› 生成图标"
if [ -f "$LOGO" ]; then
  ICONSET="$(mktemp -d)/AppIcon.iconset"
  mkdir -p "$ICONSET"
  for s in 16 32 64 128 256; do
    sips -z "$s" "$s" "$LOGO" --out "$ICONSET/icon_${s}x${s}.png" >/dev/null
    d=$((s * 2))
    sips -z "$d" "$d" "$LOGO" --out "$ICONSET/icon_${s}x${s}@2x.png" >/dev/null
  done
  sips -z 512 512 "$LOGO" --out "$ICONSET/icon_512x512.png" >/dev/null
  sips -z 1024 1024 "$LOGO" --out "$ICONSET/icon_512x512@2x.png" >/dev/null
  iconutil -c icns "$ICONSET" -o "$RES/AppIcon.icns"
else
  echo "  ! 未找到图标源: $LOGO"
fi

echo "› 写入 Info.plist (版本 $VER)"
cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key><string>zh_CN</string>
  <key>CFBundleExecutable</key><string>manager</string>
  <key>CFBundleIdentifier</key><string>com.local.wechat-clone-manager</string>
  <key>CFBundleInfoDictionaryVersion</key><string>6.0</string>
  <key>CFBundleName</key><string>绿泡分身管理</string>
  <key>CFBundleDisplayName</key><string>绿泡分身管理</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>$VER</string>
  <key>CFBundleVersion</key><string>$VER</string>
  <key>LSMinimumSystemVersion</key><string>12.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSHumanReadableCopyright</key><string>本工具与腾讯公司无关</string>
</dict>
</plist>
PLIST

echo "› ad-hoc 签名"
codesign --force --deep --sign - "$APP" 2>/dev/null

echo "✔ 构建完成: $APP"

echo "› 生成安装包 (Product/)"
PRODUCT="$ROOT/Product"
mkdir -p "$PRODUCT"
rm -rf "$PRODUCT/绿泡分身管理.app"
ditto "$APP" "$PRODUCT/绿泡分身管理.app"

DMG="$PRODUCT/绿泡分身管理-$VER.dmg"
STAGE="$(mktemp -d)"
ditto "$APP" "$STAGE/绿泡分身管理.app"
ln -s /Applications "$STAGE/Applications"
rm -f "$DMG"
hdiutil create -volname "绿泡分身管理 $VER" -srcfolder "$STAGE" \
        -ov -format UDZO -quiet "$DMG"
rm -rf "$STAGE"
echo "✔ 应用: $PRODUCT/绿泡分身管理.app"
echo "✔ 安装包: $DMG"
