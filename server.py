#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
微信分身管理 - 本地服务（真实执行 macOS 本机操作）
运行: python3 server.py  -> 自动打开浏览器 http://127.0.0.1:8799

能力:
  1. 检测: 官方微信 + 分身(WeChat*.app) 的版本 / BundleID / 数据路径 / 占用大小 / 运行状态
  2. 分身管理: 新建克隆、启动、退出、删除(可连同数据)、版本同步(用官方版覆盖分身)
  3. 数据路径: 查看真实容器路径与大小; 迁移到其他磁盘(软链)

设计说明:
  - 分身放在 ~/Applications 下, 用户无权限障碍可真实复制/签名, 无需 sudo
  - 官方微信固定在 /Applications/WeChat.app
  - macOS 微信数据由沙盒容器(~Library/Containers/<bundleId>)固定管理, 不像 Windows
    支持自定义目录。因此"修改存储路径"用 迁移数据目录 -> 建立软链 的方式实现。
"""
import glob
import errno
import base64
import json
import os
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

PORT = 8799
APP_VERSION = "1.0.0"
# 版本检查地址: 返回 {"version":"1.0.1","notes":"...","url":"下载页"} 的公开静态 JSON。
# 留空 = 不联网; 仅在用户点「检查更新」时请求, 不做后台轮询。
UPDATE_URL = ""
LOG_PATH = os.path.expanduser("~/Library/Logs/微信分身管理/manager.log")
OFFICIAL_PATH = "/Applications/WeChat.app"
CLONE_DIR = os.path.expanduser("~/Applications")
BUNDLE_BASE = "com.tencent.xinWeChat"
# 官方本体与系统扩展的数据容器, 不属于任何分身, 不能作为分身的修复目标
NON_CLONE_IDS = {
    BUNDLE_BASE,
    BUNDLE_BASE + ".WeChatFileProviderExtension",
    BUNDLE_BASE + ".WeChatMacShare",
}

STATE = {"running": {}}  # 记录一次性迁移等状态(占位, 实际逻辑即时执行)


def resource_dir():
    """资源目录: 打包后为 .app/Contents/Resources, 源码运行时为脚本所在目录。
    也支持 WXCLONE_RES 覆盖(便于调试打包后的资源)。"""
    res = os.environ.get("WXCLONE_RES")
    if res and os.path.isdir(res):
        return res
    if getattr(sys, "frozen", False):
        # PyInstaller onedir: Resources/server/server → Resources
        return os.path.dirname(os.path.dirname(os.path.abspath(sys.executable)))
    return os.path.dirname(os.path.abspath(__file__))


def launch_command():
    """重启自身用的启动命令: 打包后直接运行内置可执行文件, 源码态用解释器"""
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return ["/usr/bin/python3", os.path.abspath(__file__)]


def version_tuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or ""))


def check_update():
    """检查更新: 未配置 UPDATE_URL 时直接返回未启用, 不产生任何网络请求"""
    if not UPDATE_URL:
        return {"ok": True, "enabled": False, "current": APP_VERSION}
    try:
        req = urllib.request.Request(
            UPDATE_URL, headers={"User-Agent": "wxclone-manager/" + APP_VERSION})
        with urllib.request.urlopen(req, timeout=5) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception as e:
        print("检查更新失败:", e, file=sys.stderr, flush=True)
        return {"ok": False, "current": APP_VERSION,
                "error": "无法获取版本信息，请检查网络后重试"}
    latest = str(data.get("version") or "").strip()
    if not version_tuple(latest):
        return {"ok": False, "current": APP_VERSION, "error": "版本信息格式不正确"}
    return {
        "ok": True, "enabled": True, "current": APP_VERSION, "latest": latest,
        "has_update": version_tuple(latest) > version_tuple(APP_VERSION),
        "notes": data.get("notes") or "",
        "url": data.get("url") or "",
    }


def perror(e):
    """把写权限类异常转成可操作的中文提示"""
    code = getattr(e, "errno", None)
    if code in (errno.EPERM, errno.EACCES, 2):
        return ("无写入权限 (Operation not permitted：分身目录/文件受保护或归属其他用户)。"
                "请在真机终端用 ./start.command 启动（非沙箱环境）再操作；"
                "若仍失败，先执行：sudo chown -R $(whoami) <分身路径>")
    return str(e)


_LAST_SIGN_ERR = {"msg": ""}


def sign_error(app_path, err=None):
    """把 codesign 的原始报错转成可操作提示。
    macOS 13+ 的「App 管理」会阻止非 root 进程修改"由其他 App 安装"的应用包，
    报错为 Operation not permitted / In subcomponent: ...，与文件所有者、权限位无关
    (实测: 同目录复制一份同样的包即可写, 官方 WeChat.app 也可写)。"""
    e = ((err if err is not None else _LAST_SIGN_ERR["msg"]) or "").strip()
    if "not permitted" in e.lower():
        return ("重签名失败：macOS 的「App 管理」保护阻止了修改该应用包（与文件权限无关）。"
                "① 系统设置 → 隐私与安全性 → App 管理，打开本服务开关后重试；"
                "② 或在终端用管理员权限执行（会要求输入密码）："
                f"sudo codesign --force --deep --sign - \"{app_path}\" && "
                f"sudo chown -R $(whoami) \"{app_path}\"")
    return f"重签名失败: {e}" if e else "重签名失败"


def sign_app(path):
    """清掉旧签名并整体 ad-hoc 重签，使 plist 与签名一致"""
    if not os.path.exists(path):
        return False
    subprocess.run(["codesign", "--remove-signature", "--deep", path],
                   capture_output=True, text=True)
    r = subprocess.run(["codesign", "--force", "--deep", "--sign", "-", path],
                       capture_output=True, text=True)
    _LAST_SIGN_ERR["msg"] = (r.stderr or r.stdout or "").strip()
    return r.returncode == 0


def ensure_signed(path):
    """校验签名；手工克隆常因“改了plist却没重签”被判损坏，此处自动修复"""
    v = subprocess.run(["codesign", "--verify", "--deep", "--strict", path],
                       capture_output=True, text=True)
    if v.returncode == 0:
        return True
    return sign_app(path)


def refresh_icon(path):
    """换图标后刷新 LaunchServices/Dock/Finder 的图标缓存, 让新图标立即生效"""
    try:
        os.utime(path)
    except Exception:
        pass
    reg = ("/System/Library/Frameworks/CoreServices.framework/Frameworks/"
           "LaunchServices.framework/Support/lsregister")
    subprocess.run([reg, "-f", path], capture_output=True)
    subprocess.run(["killall", "Dock"], capture_output=True)
    subprocess.run(["killall", "Finder"], capture_output=True)

# ---------------------------------------------------------------------------
# 数据 / 检测
# ---------------------------------------------------------------------------

def app_bundle_id(app_path, name):
    """取 Info.plist 的 BundleIdentifier / 版本等"""
    p = os.path.join(app_path, "Contents", "Info.plist")
    try:
        with open(p, "rb") as f:
            info = plistlib.load(f)
        return (
            # 版本号对齐微信四点位口径: WeChatBundleVersion(4.2.1.12) > Short > Build
            info.get("WeChatBundleVersion")
            or info.get("CFBundleShortVersionString")
            or info.get("CFBundleVersion"),
            info.get("CFBundleIdentifier"),
            info.get("CFBundleDisplayName") or name,
        )
    except Exception:
        return (None, None, name)


def strip_finder_detritus(app_path):
    """清掉会让签名失效的 Finder 残留(隐藏 Icon 文件 + 扩展属性),
    否则 codesign 报 detritus 错误, 且系统会退回用文件名当显示名。"""
    for name in ("Icon", "Icon\r"):
        p = os.path.join(app_path, name)
        try:
            if os.path.exists(p):
                os.remove(p)
        except Exception:
            pass
    subprocess.run(["xattr", "-cr", app_path], capture_output=True)


def is_official(app_path):
    return os.path.realpath(app_path) == os.path.realpath(OFFICIAL_PATH) or app_path == OFFICIAL_PATH


def data_path_of(bundle_id):
    """返回该 BundleID 的沙盒数据容器路径"""
    return os.path.expanduser(f"~/Library/Containers/{bundle_id}")


def dir_size(path):
    try:
        total = 0
        for dirpath, _, filenames in os.walk(path):
            for fn in filenames:
                fp = os.path.join(dirpath, fn)
                if os.path.islink(fp):
                    continue
                try:
                    total += os.lstat(fp).st_size
                except Exception:
                    pass
        return total
    except Exception:
        return 0


# 数据体积缓存: 容器可有数十万文件, 遍历耗时数秒; 120 秒内复用结果
_SIZE_CACHE = {}
_SIZE_TTL = 120


def dir_size_cached(path):
    if not path:
        return 0
    now = time.time()
    hit = _SIZE_CACHE.get(path)
    if hit and now - hit[1] < _SIZE_TTL:
        return hit[0]
    size = dir_size(path)
    _SIZE_CACHE[path] = (size, now)
    return size


def diag_text():
    """一键复制的诊断信息: 用户反馈时直接贴给开发者"""
    import platform
    official = "存在" if os.path.exists(OFFICIAL_PATH) else "未找到"
    lines = [
        "微信分身管理 诊断信息",
        "生成时间: " + time.strftime("%Y-%m-%d %H:%M:%S"),
        "应用版本: v" + APP_VERSION,
        "运行方式: " + ("打包运行时" if getattr(sys, "frozen", False) else "源码"),
        "macOS: " + (platform.mac_ver()[0] or "-"),
        "Python: " + sys.version.split()[0],
        "服务端口: %d" % PORT,
        "官方微信: %s (%s)" % (OFFICIAL_PATH, official),
        "分身目录: " + CLONE_DIR,
        "日志文件: " + LOG_PATH,
    ]
    try:
        if os.path.exists(LOG_PATH):
            with open(LOG_PATH, encoding="utf-8", errors="replace") as f:
                tail = f.read().strip().split("\n")[-8:]
            lines += ["", "最近日志:"] + tail
    except Exception:
        pass
    return "\n".join(lines)


def is_running(app_path):
    try:
        out = subprocess.run(["pgrep", "-f", app_path], capture_output=True, text=True)
        return bool(out.stdout.strip())
    except Exception:
        return False


def quit_app(path, timeout=10):
    """结束指定分身进程并等待其完全退出。
    返回 (was_running, still_running): 操作前是否在运行 / 结束后是否仍在运行"""
    if not is_running(path):
        return (False, False)
    subprocess.run(["pkill", "-f", path], capture_output=True)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not is_running(path):
            return (True, False)
        time.sleep(0.3)
    # 常规退出超时: 强制结束, 再确认一次
    subprocess.run(["pkill", "-9", "-f", path], capture_output=True)
    time.sleep(0.6)
    return (True, is_running(path))


def restart_app(path):
    """操作完成后重新启动分身(复用启动逻辑, 失败不阻塞主流程)"""
    try:
        clone_start(path)
    except Exception:
        pass


def running_note(was_running, extra=""):
    """统一拼装“已自动退出并重启”的结果文案"""
    if was_running:
        return extra + "（已自动退出分身并在操作后重新启动）"
    return extra


def scan_wechat():
    """返回 官方微信 + 全部分身(通过 BundleID 前缀识别, 不依赖文件名)

    官方微信 = /Applications/WeChat.app (bundle 恰为 com.tencent.xinWeChat)
    分身     = 任何其他 bundle 以 com.tencent.xinWeChat 开头的应用, 如
              com.tencent.xinWeChat.clone.1 或 com.tencent.xinWeChat.Clone工作
    """
    official = None
    if os.path.exists(OFFICIAL_PATH):
        ov, obid, oname = app_bundle_id(OFFICIAL_PATH, "WeChat")
        official = {"name": os.path.basename(OFFICIAL_PATH).replace(".app", ""), "path": OFFICIAL_PATH, "version": ov,
                    "bundle_id": obid, "is_clone": False}

    apps = []
    seen = set()
    candidates = []
    for base in ("/Applications", CLONE_DIR):
        for p in glob.glob(base + "/*.app"):
            # 预筛选: 只有 bundle id 属于微信才纳入
            _, bid, _ = app_bundle_id(p, "")
            if bid and bid.startswith("com.tencent.xinWeChat"):
                candidates.append(os.path.abspath(p))
    rows = []
    for p in sorted(candidates):
        real = os.path.realpath(p)
        if real in seen:
            continue
        seen.add(real)
        ver, bid, display = app_bundle_id(p, os.path.basename(p).replace(".app", ""))
        rows.append((p, ver, bid, data_path_of(bid) if bid else None))
    # 体积统计并行执行: 各容器互不依赖, 串行遍历会让首屏等上数秒
    with ThreadPoolExecutor(max_workers=4) as pool:
        sizes = list(pool.map(lambda r: dir_size_cached(r[3]), rows))

    for (p, ver, bid, container), data_size in zip(rows, sizes):
        clone = not is_official(p)
        fname = os.path.basename(p).replace(".app", "")
        apps.append({
            # 卡片名 = 路径中 .app 的名字(与卡片上显示的路径一致)
            "name": fname,
            "app_name": fname,
            "path": p,
            "version": ver or "-",
            "bundle_id": bid or "-",
            "is_clone": clone,
            "official_version": (official and official["version"]) or None,
            "sync": (official is None) or (ver == official["version"]),
            "running": is_running(p),
            "data_path": container,
            "data_exists": bool(container and os.path.exists(container)),
            "data_size": data_size,
            # 是否留有原始图标备份(可恢复)
            "icon_backup": os.path.exists(os.path.join(p, "Contents", "Resources", "AppIcon.icns.bak")),
        })

    # 失效判定: 分身"丢失数据存储路径"的两种典型表现
    #   A. BundleID 被还原成官方ID -> 数据路径指向官方容器, 分身看不到自己的数据
    #   B. 数据容器不存在, 但系统里存在未被任何分身认领的孤立容器 -> 可修复指向回去
    existing = set(clone_container_ids())
    claimed = {a["bundle_id"] for a in apps if a["is_clone"]}
    orphans = existing - claimed
    for a in apps:
        a["needs_repair"] = False
        if not a["is_clone"]:
            continue
        if a["bundle_id"] == BUNDLE_BASE:
            a["needs_repair"] = True
        elif not a["data_exists"] and orphans:
            a["needs_repair"] = True
    return {"official": official, "apps": apps}


# ---------------------------------------------------------------------------
# 分身管理动作
# ---------------------------------------------------------------------------

def validate_name(name):
    if not name or not isinstance(name, str):
        return "名称不能为空"
    s = name.strip()
    if len(s) > 12:
        return "名称过长(≤12字)"
    for ch in s:
        if not (ch.isalnum() or ch in "中文一二三四五六七八九十"):
            pass
    if not re_safe(s):
        return "名称含非法字符(仅限中文/字母/数字)"
    return None


import re

def re_safe(s):
    return bool(re.match(r"^[A-Za-z0-9\u4e00-\u9fa5]+$", s))


def _set_bundle(p, new_bid, display):
    plist = os.path.join(p, "Contents", "Info.plist")
    try:
        with open(plist, "rb") as f:
            info = plistlib.load(f)
        info["CFBundleIdentifier"] = new_bid
        if display:
            info["CFBundleDisplayName"] = display
            info["CFBundleName"] = display
        with open(plist, "wb") as f:
            plistlib.dump(info, f)
        return True
    except Exception as e:
        return False


def writable_dir(d):
    """真实试写一次, 判断目录是否可写(沙箱/权限受限时 os.access 不可靠)"""
    try:
        os.makedirs(d, exist_ok=True)
        t = os.path.join(d, ".wxclone_write_test")
        with open(t, "w") as f:
            f.write("ok")
        os.remove(t)
        return True
    except Exception:
        return False


def next_clone_index():
    """取当前未被占用的最小序号, 用于生成纯 ASCII 的 BundleID(决定数据路径)"""
    used = set()
    ids = list(clone_container_ids())
    for p in glob.glob("/Applications/*.app") + glob.glob(os.path.join(CLONE_DIR, "*.app")):
        _, bid, _ = app_bundle_id(p, "")
        if bid:
            ids.append(bid)
    for cid in ids:
        m = re.match(r"^%s\.clone\.(\d+)$" % re.escape(BUNDLE_BASE), cid)
        if m:
            used.add(int(m.group(1)))
    n = 1
    while n in used:
        n += 1
    return n


def clone_create(name):
    """新建分身：完全照用户实测可靠的三步逻辑
    cp 官方 -> 先整体重签(此时仍是官方id, 签名必然有效) -> 最后改 bundle id
    顺序不能反过来：先改 id 再签在部分环境下会被签名工具拒绝。
    名称可为中文(仅用于应用名), BundleID 固定用纯 ASCII 序号,
    避免沙盒数据容器路径出现中文。
    """
    if not os.path.exists(OFFICIAL_PATH):
        return {"ok": False, "error": "未找到官方微信 /Applications/WeChat.app"}
    if not writable_dir(CLONE_DIR):
        return {"ok": False,
                "error": f"无写入权限：{CLONE_DIR}。本地服务当前在受限环境中运行，"
                         f"请从「访达」双击或「终端」重新启动管理器后再试"}
    name = re.sub(r"[^A-Za-z0-9\u4e00-\u9fa5]", "", name or "").strip()
    if not name or len(name) > 12:
        return {"ok": False, "error": "名称仅限中文/字母/数字，≤12字"}
    target = os.path.join(CLONE_DIR, f"WeChat{name}.app")
    if os.path.exists(target):
        return {"ok": False, "error": f"分身 [{name}] 已存在"}
    bid = f"{BUNDLE_BASE}.clone.{next_clone_index()}"
    try:
        # 1. 复制官方本体。务必用 cp -Rp 保留符号链接/权限:
        #    shutil.copytree 会展开符号链接, 破坏 WeChatAppEx.app 结构,
        #    导致 codesign 报 "bundle format is ambiguous"
        cr = subprocess.run(["cp", "-Rp", OFFICIAL_PATH, target],
                            capture_output=True, text=True)
        if cr.returncode != 0:
            shutil.rmtree(target, ignore_errors=True)
            return {"ok": False, "error": f"复制失败: {(cr.stderr or cr.stdout).strip()}"}
        # 2. 先整体重签(此刻 plist 仍是官方, 签名必然成功)
        r = subprocess.run(["codesign", "--force", "--deep", "--sign", "-", target],
                           capture_output=True, text=True)
        if r.returncode != 0:
            shutil.rmtree(target, ignore_errors=True)
            return {"ok": False, "error": sign_error(target, r.stderr or r.stdout)}
        # 3. 最后才改 bundle id
        p = subprocess.run(
            ["/usr/libexec/PlistBuddy", "-c",
             f'Set :CFBundleIdentifier {bid}',
             os.path.join(target, "Contents", "Info.plist")],
            capture_output=True, text=True)
        if p.returncode != 0:
            shutil.rmtree(target, ignore_errors=True)
            return {"ok": False, "error": f"修改捆绑ID失败: {(p.stderr or p.stdout).strip()}"}
        return {"ok": True, "path": target, "bundle_id": bid,
                "note": f"创建成功：数据路径 {data_path_of(bid)}（首次启动需登录一次）"}
    except Exception as e:
        shutil.rmtree(target, ignore_errors=True)
        return {"ok": False, "error": f"创建失败: {perror(e)}"}


def clone_sync(path):
    """用官方微信覆盖更新分身本体(数据容器独立, 不受影响)"""
    if not os.path.exists(OFFICIAL_PATH):
        return {"ok": False, "error": "未找到官方微信"}
    if is_official(path):
        return {"ok": False, "error": "官方微信无需同步"}
    was_running, still = quit_app(path)
    if still:
        return {"ok": False, "error": "分身仍在运行，无法更新，请手动退出后重试"}
    _, bid0, _ = app_bundle_id(path, "")  # 保留原 bundle id 需先读
    try:
        shutil.rmtree(path)
    except Exception as e:
        return {"ok": False, "error": f"清理分身失败: {perror(e)}"}
    try:
        cr = subprocess.run(["cp", "-Rp", OFFICIAL_PATH, path],
                            capture_output=True, text=True)
        if cr.returncode != 0:
            return {"ok": False, "error": f"复制失败: {(cr.stderr or cr.stdout).strip()}"}
        # 与新建一致: 先整体重签(官方id) -> 再改回分身自己的 bundle id
        sr = subprocess.run(["codesign", "--force", "--deep", "--sign", "-", path],
                            capture_output=True, text=True)
        if sr.returncode != 0:
            return {"ok": False,
                    "error": sign_error(path, sr.stderr or sr.stdout)}
        pr = subprocess.run(
            ["/usr/libexec/PlistBuddy", "-c",
             f'Set :CFBundleIdentifier {bid0}',
             os.path.join(path, "Contents", "Info.plist")],
            capture_output=True, text=True)
        if pr.returncode != 0:
            return {"ok": False,
                    "error": f"更新失败(改回分身ID): {(pr.stderr or pr.stdout).strip()}"}
        if was_running:
            restart_app(path)
        return {"ok": True, "note": running_note(was_running, "分身已更新为官方最新版")}
    except Exception as e:
        return {"ok": False, "error": f"更新失败: {perror(e)}"}


def clone_start(path):
    if not os.path.exists(path):
        return {"ok": False, "error": "路径不存在"}
    # 先清除隔离属性, 减少 Gatekeeper 弹“无法打开”拦截
    if not is_official(path):
        subprocess.run(["xattr", "-dr", "com.apple.quarantine", path],
                       capture_output=True)
    # 方式1: 直接 LaunchServices 打开。
    # 用户实测: 改过 bundle id 的克隆即使 codesign verify 报 invalid 也能正常跑,
    # 所以不在这里做强校验阻拦, 先按真实运行的方式打开。
    r = subprocess.run(["open", path], capture_output=True, text=True)
    if r.returncode == 0:
        return {"ok": True, "note": "已启动"}
    # 方式2: LaunchServices 拒绝(Gatekeeper)时, 先整体重签修复再打开
    if sign_app(path):
        r2 = subprocess.run(["open", path], capture_output=True, text=True)
        if r2.returncode == 0:
            return {"ok": True, "note": "已启动(已自动修复签名)"}
    # 方式3: 仍不行则绕开 launchd, 直接运行主程序二进制
    try:
        exe_name = "WeChat"
        with open(os.path.join(path, "Contents", "Info.plist"), "rb") as f:
            exe_name = plistlib.load(f).get("CFBundleExecutable", "WeChat")
        exe = os.path.join(path, "Contents", "MacOS", exe_name)
        if not os.path.exists(exe):
            return {"ok": False,
                    "error": f"启动失败: {r.stderr.strip() or 'LaunchServices 拒绝启动该应用'}"}
        subprocess.Popen([exe], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
        return {"ok": True, "note": "已启动(LaunchServices 被系统拦截，已改用直接运行主程序)"}
    except Exception as e:
        return {"ok": False, "error": f"启动失败: {r.stderr.strip() or perror(e)}"}


def clone_stop(path):
    """按 app 路径结束微信进程"""
    try:
        subprocess.run(["pkill", "-f", path], capture_output=True)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": f"退出失败: {perror(e)}"}


def is_system_meta(p):
    """是否 macOS 容器系统标记文件(不含任何聊天记录, 由系统生成/回收)"""
    return os.path.basename(p).startswith(".com.apple.")


def remove_tree_best_effort(target):
    """删除目录。macOS 会把容器内的系统元数据文件(如
    .com.apple.containermanagerd.metadata.plist)设为不可删, 普通进程 rm -rf 会在
    该文件上报 Operation not permitted。此时退化为逐项删除, 返回 (是否彻底删除, 残留列表)"""
    try:
        shutil.rmtree(target)
        return True, []
    except Exception:
        pass
    leftover = []
    try:
        names = os.listdir(target)
    except Exception:
        return False, [target]
    for n in names:
        p = os.path.join(target, n)
        try:
            if os.path.isdir(p) and not os.path.islink(p):
                shutil.rmtree(p)
            else:
                os.unlink(p)
        except Exception:
            leftover.append(p)
    if not leftover:
        try:
            os.rmdir(target)
            return True, []
        except Exception:
            pass
    return False, leftover


def clone_delete(path, with_data=False):
    if is_official(path):
        return {"ok": False, "error": "不能删除官方微信"}
    was_running, still = quit_app(path)
    if still:
        return {"ok": False, "error": "分身仍在运行，无法删除，请手动退出后重试"}
    deleted = ["应用本体"]
    _, bid, _ = app_bundle_id(path, "")
    try:
        shutil.rmtree(path)
    except Exception as e:
        return {"ok": False, "error": f"删除失败: {perror(e)}"}
    # 需要连带删除数据容器时, 清除其 bundle id 对应的数据容器
    warn = None
    if with_data:
        if bid and bid != BUNDLE_BASE:
            container = data_path_of(bid)
            if container and os.path.isdir(container):
                full, left = remove_tree_best_effort(container)
                if full:
                    deleted.append("数据容器")
                elif left and all(is_system_meta(x) for x in left):
                    # Data 目录(聊天记录/登录态)已清空, 只残留系统标记文件
                    deleted.append("数据")
                    warn = ("数据已清空；容器内残留 " + str(len(left)) +
                            " 个 macOS 系统标记文件（不含任何聊天记录，系统会自动回收）。"
                            "如需立刻移除，可在终端执行：sudo rm -rf \"" + container + "\"")
                else:
                    return {"ok": False,
                            "error": ("分身已删，但数据未删净（用户数据仍在）：" + container +
                                      "。请在终端执行：sudo rm -rf \"" + container +
                                      "\"；或给「终端」开启「完全磁盘访问权限」后重试")}
    note = "已删除分身(" + " + ".join(deleted) + ")"
    if was_running:
        note += "（删除前已自动退出分身）"
    res = {"ok": True, "note": note}
    if warn:
        res["warn"] = warn
    return res


# ---------------------------------------------------------------------------
# 修复失效分身(丢失数据存储路径)
# ---------------------------------------------------------------------------

def clone_container_ids():
    """仅取名字, 不统计大小(检测阶段要快): 所有可能属于分身的数据容器"""
    base = os.path.expanduser("~/Library/Containers")
    try:
        names = os.listdir(base)
    except Exception:
        return []
    return [n for n in names
            if n.startswith(BUNDLE_BASE + ".") and n not in NON_CLONE_IDS
            and os.path.isdir(os.path.join(base, n))]


def list_clone_containers(with_size=True):
    """分身可能的数据容器(可选统计占用大小), 最近的在前"""
    base = os.path.expanduser("~/Library/Containers")
    out = []
    for n in clone_container_ids():
        p = os.path.join(base, n)
        try:
            mt = os.path.getmtime(p)
        except Exception:
            mt = 0
        out.append({"bundle_id": n, "path": p,
                    "size": dir_size(p) if with_size else 0, "mtime": mt})
    out.sort(key=lambda x: -x["mtime"])
    return out


def claimed_clone_ids():
    """已被某个分身占用的 BundleID(不统计大小, 用于快速判定"未被认领"的容器)"""
    ids = set()
    for base in ("/Applications", CLONE_DIR):
        for p in glob.glob(base + "/*.app"):
            _, bid, _ = app_bundle_id(p, "")
            if bid and bid.startswith(BUNDLE_BASE + "."):
                ids.add(bid)
    return ids


def repair_info(path):
    """修复前诊断: 只回答两件事 —— ID 是不是分身自己的、它指向的数据目录在不在

      own_id=False ① BundleID 被还原成官方 ID(于是指向官方数据) -> 需重新指定数据目录
      数据目录丢失  ② ID 正常但数据目录被改名/移动/删除          -> 需重新指定数据目录
      auto=True    ③ ID 正常且数据目录在 -> 只是签名失效, 直接重新签名即可, 不必弹窗
    (软链断裂不再单列一类: 容器不存在时 is_symlink 一并报出, 归「数据路径」模块处理)
    """
    if not path or not os.path.exists(path):
        return {"ok": False, "error": "分身路径不存在"}
    if is_official(path):
        return {"ok": False, "error": "官方微信无需修复"}
    _, bid, _ = app_bundle_id(path, "")
    bid = bid or ""
    cur = data_path_of(bid) if bid else None
    exists = bool(cur and os.path.exists(cur))
    is_link = bool(cur and os.path.islink(cur))
    own_id = bid.startswith(BUNDLE_BASE + ".") and bid not in NON_CLONE_IDS

    # 候选 = 未被任何分身认领的容器(选它不会抢走别的分身的数据), 最近修改的在前
    orphans = []
    if not (own_id and exists):
        claimed = claimed_clone_ids()
        orphans = [c for c in list_clone_containers(with_size=True)
                   if c["bundle_id"] not in claimed]

    # 只有"ID 是自己的"且"数据目录在, 或已彻底没有可认领的旧目录"时, 才无需用户选择
    auto = own_id and (exists or not orphans)
    # ID 不是自己的、又没有可认领的旧目录 -> 分配一个新序号, 让分身有独立数据目录(从零开始)
    suggest_new = None
    if not own_id and not orphans:
        suggest_new = f"{BUNDLE_BASE}.clone.{next_clone_index()}"

    return {
        "ok": True,
        "path": path,
        "name": os.path.basename(path).replace(".app", ""),
        "bundle_id": bid or "-",
        "data_path": cur,
        "data_exists": exists,
        "is_symlink": is_link,
        "own_id": own_id,
        "auto": auto,
        "candidates": orphans,
        "suggest_new": suggest_new,
    }


def _rebuild_in_place(path):
    """原地重建: 给被 macOS「App 管理」拦截的包换一个新身份, 从而恢复可写。
    拦截依据是这个包自身(由其他 App 安装的登记), 与路径/文件权限无关
    (实测: 整包 mv 到别处仍被拦, 而同字节 cp -c -R 复制出的新包即可写)。
    做法: 原包改名备份(保留原身份) -> cp -c -R 克隆回原位(新身份, APFS 克隆不额外占空间)。
    返回 (ok, bak, err): 成功时 bak 为备份路径(供失败回滚), 失败时 bak=None。"""
    bak = f"{path}.bak-{int(time.time())}"
    try:
        os.rename(path, bak)
    except Exception as e:
        return False, None, f"无法备份原分身: {perror(e)}"
    r = subprocess.run(["cp", "-c", "-R", bak, path], capture_output=True, text=True)
    if r.returncode != 0:
        try:
            os.rename(bak, path)
        except Exception:
            pass
        return False, None, f"原地重建分身失败: {(r.stderr or r.stdout).strip()}"
    return True, bak, ""


def _lsregister(path):
    """重建后的包身份已变, 通知 LaunchServices 刷新登记, 保证仍能被正常启动"""
    reg = ("/System/Library/Frameworks/CoreServices.framework/Frameworks/"
           "LaunchServices.framework/Support/lsregister")
    subprocess.run([reg, "-f", path], capture_output=True)


def _repair_write(path, plist, bundle_id):
    """执行一次写操作: (可选)写回 BundleID + 重签名。
    返回 None 表示成功, 否则返回原始报错文本(用于判断是否属系统拦截)。"""
    if bundle_id:
        p = subprocess.run(["/usr/libexec/PlistBuddy", "-c",
                            f"Set :CFBundleIdentifier {bundle_id}", plist],
                           capture_output=True, text=True)
        if p.returncode != 0:
            return f"写入 BundleID 失败: {(p.stderr or p.stdout).strip()}"
    strip_finder_detritus(path)
    c = subprocess.run(["codesign", "--force", "--deep", "--sign", "-", path],
                       capture_output=True, text=True)
    if c.returncode != 0:
        return (c.stderr or c.stdout or "").strip()
    return None


def clone_repair(path, bundle_id=None):
    """修复分身, 只两条命令的量级:
      bundle_id 为空 -> 只重新签名(签名失效导致系统拒绝访问数据, ID 与数据目录都正常)
      传了 bundle_id -> 写回 BundleID(决定数据存储路径) 再重新签名:
                        PlistBuddy -c "Set :CFBundleIdentifier <id>" <app>/Contents/Info.plist
                        codesign --force --deep --sign - <app>
    写操作若被 macOS「App 管理」拦截(Operation not permitted), 自动原地重建分身
    (换新身份)后再重试一次; 重建后仍失败则回滚原分身, 返回「App 管理 / sudo」提示。
    """
    if not path or not os.path.exists(path):
        return {"ok": False, "error": "分身路径不存在"}
    if is_official(path):
        return {"ok": False, "error": "官方微信不可修复"}
    was_running, still = quit_app(path)
    if still:
        return {"ok": False, "error": "分身仍在运行，无法修复，请手动退出后重试"}

    plist = os.path.join(path, "Contents", "Info.plist")
    bundle_id = (bundle_id or "").strip()
    if bundle_id:
        if not bundle_id.startswith(BUNDLE_BASE + "."):
            return {"ok": False, "error": "数据存储路径无效(需选择 com.tencent.xinWeChat.* 目录)"}
        if bundle_id in NON_CLONE_IDS:
            return {"ok": False, "error": "不能把分身指向官方数据目录"}
        if not os.path.exists(plist):
            return {"ok": False, "error": "未找到 Info.plist"}

    bak, err, healed = None, None, False
    try:
        for attempt in (1, 2):
            err = _repair_write(path, plist, bundle_id)
            if err is None:
                break
            # 首次失败且属「App 管理」拦截 -> 原地重建分身换身份, 再重试一次
            if attempt == 1 and "not permitted" in err.lower():
                ok, b, herr = _rebuild_in_place(path)
                if not ok:
                    return {"ok": False, "error": herr}
                bak, healed = b, True
                continue
            break
    except Exception as e:
        err = f"修复失败: {perror(e)}"

    if err is not None:
        # 失败: 回滚到原分身(保留其原有身份与系统登记)
        if bak:
            shutil.rmtree(path, ignore_errors=True)
            try:
                os.rename(bak, path)
            except Exception:
                pass
        if err.startswith("写入 BundleID 失败"):
            return {"ok": False, "error": err}
        return {"ok": False, "error": sign_error(path, err)}

    if healed:
        # 备份与克隆共享数据块: 删掉备份不释放空间, 也不影响新包
        shutil.rmtree(bak, ignore_errors=True)
        _lsregister(path)
    if was_running:
        restart_app(path)
    tail = "；已自动重建分身绕过系统拦截" if healed else ""
    if bundle_id:
        return {"ok": True, "note": running_note(
            was_running,
            f"已修复：BundleID 设为 {bundle_id}，数据路径指向 {data_path_of(bundle_id)}{tail}")}
    return {"ok": True, "note": running_note(was_running, "已重新签名" + tail)}


# ---------------------------------------------------------------------------
# 数据路径迁移(软链)
# ---------------------------------------------------------------------------

def restart_service():
    """重启本地服务: 由独立子进程等旧进程退出后重新拉起(端口自动复用)"""
    cmd = launch_command()
    cwd = resource_dir()
    inner = ('sleep 1; cd "%s" && nohup %s >/tmp/wxclone-manager.log 2>&1 &'
             % (cwd, " ".join('"%s"' % c for c in cmd)))
    try:
        subprocess.Popen(["/bin/bash", "-c", inner], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    except Exception as e:
        return {"ok": False, "error": f"重启失败: {e}"}
    threading.Timer(0.4, os._exit, args=(0,)).start()
    return {"ok": True, "note": "本地服务正在重启…"}


def stop_service():
    """关闭本地服务: 应答后结束本进程(页面随即失联)。
    重新打开「微信分身管理」App 或运行 start.command 即可再次启动。"""
    threading.Timer(0.5, os._exit, args=(0,)).start()
    return {"ok": True, "note": "本地服务已关闭"}


def open_finder(path):
    """在 Finder 中定位并前移窗口打开给定路径"""
    if not path or not os.path.exists(path):
        return {"ok": False, "error": "路径不存在"}
    safe = path.replace("\\", "\\\\").replace('"', '\\"')
    script = ('tell application "Finder" to reveal POSIX file "' + safe + '"' +
              '\ntell application "Finder" to activate')
    try:
        subprocess.run(["osascript", "-e", script], check=True, capture_output=True)
        return {"ok": True, "note": "已在 Finder 中定位"}
    except Exception as e:
        return {"ok": False, "error": f"打开失败: {perror(e)}"}


def update_deco(path, name=None, icon_b64=None, is_icns=False):
    """修改分身: 显示名称 / 应用图标(替换 AppIcon.icns)"""
    if is_official(path):
        return {"ok": False, "error": "官方微信不可修改"}
    plist = os.path.join(path, "Contents", "Info.plist")
    try:
        with open(plist, "rb") as f:
            info = plistlib.load(f)
    except Exception:
        return {"ok": False, "error": "读取应用信息失败"}
    # 先做无副作用的参数校验, 避免参数有误时白白退出分身
    if name is not None:
        name = name.strip()
        if not name or not re_safe(name) or len(name) > 12:
            return {"ok": False, "error": "名称仅限中文/字母/数字，≤12字"}
    old_icns = os.path.join(path, "Contents", "Resources", "AppIcon.icns")
    if icon_b64 and not os.path.exists(old_icns):
        return {"ok": False, "error": "未找到应用图标文件"}
    if name is None and not icon_b64:
        return {"ok": False, "error": "没有需要修改的内容"}

    # 写文件需分身处于退出状态, 自动退出, 完成后自动重启
    was_running, still = quit_app(path)
    if still:
        return {"ok": False, "error": "分身仍在运行，无法修改，请手动退出后重试"}

    def fail(msg):
        if was_running:
            restart_app(path)
        return {"ok": False, "error": msg}

    try:
        changed = False
        icon_changed = False
        if name is not None:
            info["CFBundleDisplayName"] = name
            info["CFBundleName"] = name
            changed = True
        if icon_b64:
            if not os.path.exists(old_icns + ".bak"):
                shutil.copy2(old_icns, old_icns + ".bak")
            if is_icns:
                # 直接上传 icns: 校验魔数后原样写入, 跳过尺寸转换
                raw = base64.b64decode(icon_b64 or b"")
                if raw[:4] != b"icns":
                    return fail("所选文件不是有效的 icns 格式")
                with open(old_icns, "wb") as f:
                    f.write(raw)
            elif not make_app_icon(icon_b64, old_icns):
                return fail("图标生成失败，请确认文件为有效的 PNG/JPG 图片")
            # 关键: 微信的图标实际来自 Assets.car(asset catalog)。
            # 移除 CFBundleIconName 后系统才会回退读取 AppIcon.icns, 让自定义图标生效
            info.pop("CFBundleIconName", None)
            info["CFBundleIconFile"] = "AppIcon"
            icon_changed = True
            changed = True
        if not changed:
            return fail("没有需要修改的内容")
        with open(plist, "wb") as f:
            plistlib.dump(info, f)
        if not sign_app(path):
            return fail(sign_error(path))
        if icon_changed:
            refresh_icon(path)
        if was_running:
            restart_app(path)
        return {"ok": True,
                "note": running_note(was_running, "已修改名称/图标（原图标已备份 AppIcon.icns.bak）")}
    except Exception as e:
        return fail(f"保存失败: {perror(e)}")


def restore_icon(path):
    """恢复原始图标: 优先用备份 AppIcon.icns.bak; 没有备份时退回官方微信的图标。
    恢复后不删除备份, 便于再次自定义后仍可还原。"""
    if is_official(path):
        return {"ok": False, "error": "官方微信不可修改"}
    icns = icon_file_of(path)
    if not icns:
        return {"ok": False, "error": "未找到应用图标文件"}
    was_running, still = quit_app(path)
    if still:
        return {"ok": False, "error": "分身仍在运行，无法恢复，请手动退出后重试"}

    def fail(msg):
        if was_running:
            restart_app(path)
        return {"ok": False, "error": msg}

    bak = icns + ".bak"
    try:
        if os.path.exists(bak):
            shutil.copy2(bak, icns)
            src = "备份"
        else:
            off_icns = icon_file_of(OFFICIAL_PATH)
            if not off_icns or not os.path.exists(off_icns):
                return fail("没有可恢复的备份，也找不到官方微信图标")
            shutil.copy2(off_icns, icns)
            src = "官方版"
        if not sign_app(path):
            return fail(sign_error(path))
        refresh_icon(path)
        if was_running:
            restart_app(path)
        return {"ok": True, "note": running_note(was_running, f"已从{src}恢复原始图标")}
    except Exception as e:
        return fail(f"恢复失败: {perror(e)}")


def clone_rename(path, new_name):
    """改名: 直接重命名 .app 目录(即 App 名称), 不改内部文件、不重签名"""
    if is_official(path):
        return {"ok": False, "error": "官方微信不可改名"}
    new_name = (new_name or "").strip()
    if not new_name or not re_safe(new_name) or len(new_name) > 12:
        return {"ok": False, "error": "名称仅限中文/字母/数字，≤12字"}
    base = os.path.dirname(path)
    new_path = os.path.join(base, f"WeChat{new_name}.app")
    if os.path.abspath(new_path) != os.path.abspath(path) and os.path.exists(new_path):
        return {"ok": False, "error": f"已存在名为 {new_name} 的应用"}
    # 改名要求分身退出, 自动退出, 改名后按新路径重新启动
    was_running, still = quit_app(path)
    if still:
        return {"ok": False, "error": "分身仍在运行，无法改名，请手动退出后重试"}
    try:
        os.rename(path, new_path)
        if was_running:
            restart_app(new_path)
        return {"ok": True, "note": running_note(was_running, f"已改名为“{new_name}”")}
    except Exception as e:
        if was_running:
            restart_app(path)
        return {"ok": False, "error": f"改名失败: {perror(e)}"}


def make_app_icon(icon_b64, out_icns):
    """把 base64 图片生成多尺寸 icns 覆盖 out_icns"""
    import base64
    import tempfile
    raw = base64.b64decode(icon_b64 or "")
    if not raw:
        return False
    work = tempfile.mkdtemp()
    try:
        src = os.path.join(work, "src.png")
        with open(src, "wb") as f:
            f.write(raw)
        iconset = os.path.join(work, "AppIcon.iconset")
        os.makedirs(iconset)
        specs = [
            ("icon_16x16.png", 16), ("icon_16x16@2x.png", 32),
            ("icon_32x32.png", 32), ("icon_32x32@2x.png", 64),
            ("icon_128x128.png", 128), ("icon_128x128@2x.png", 256),
            ("icon_256x256.png", 256), ("icon_256x256@2x.png", 512),
            ("icon_512x512.png", 512), ("icon_512x512@2x.png", 1024),
        ]
        for n, px in specs:
            subprocess.run(["sips", "-z", str(px), str(px), src,
                            "--out", os.path.join(iconset, n)],
                           capture_output=True, check=True)
        r = subprocess.run(["iconutil", "-c", "icns", iconset, "-o", out_icns],
                           capture_output=True)
        return r.returncode == 0
    except Exception:
        return False
    finally:
        shutil.rmtree(work, ignore_errors=True)


_ICON_CACHE = {}  # (icns路径, mtime) -> PNG 字节, 避免每次刷新都重跑 sips


def icon_file_of(app_path):
    """定位应用图标文件: 优先 AppIcon.icns, 否则取 Resources 下任意 icns"""
    res_dir = os.path.join(app_path, "Contents", "Resources")
    icns = os.path.join(res_dir, "AppIcon.icns")
    if os.path.exists(icns):
        return icns
    cands = sorted(glob.glob(os.path.join(res_dir, "*.icns")))
    return cands[0] if cands else None


def app_icon_png(app_path):
    """把应用的 icns 转成 PNG 字节, 供界面卡片显示当前图标"""
    icns = icon_file_of(app_path)
    if not icns:
        return None
    try:
        key = (icns, os.path.getmtime(icns))
    except Exception:
        key = (icns, 0)
    if key in _ICON_CACHE:
        return _ICON_CACHE[key]
    work = tempfile.mkdtemp()
    try:
        out = os.path.join(work, "icon.png")
        r = subprocess.run(["sips", "-s", "format", "png", "-Z", "256", icns,
                            "--out", out], capture_output=True)
        if r.returncode != 0 or not os.path.exists(out):
            return None
        with open(out, "rb") as f:
            data = f.read()
        if len(_ICON_CACHE) > 40:
            _ICON_CACHE.clear()
        _ICON_CACHE[key] = data
        return data
    except Exception:
        return None
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------
# HTTP 服务
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/api/ping":
            # 就绪探针: 不做任何扫描, 供启动器判断服务是否已可用
            self._respond(200, '{"ok":true}', "application/json; charset=utf-8")
        elif url.path == "/api/wechat":
            try:
                body = '{"ok":true,' + json.dumps(scan_wechat(), ensure_ascii=False)[1:]
            except Exception as e:
                body = '{"ok":false,"error":' + json.dumps(str(e), ensure_ascii=False) + "}"
            self._respond(200, body, "application/json; charset=utf-8")
        elif url.path == "/api/icon":
            qs = parse_qs(url.query)
            p = (qs.get("path") or [""])[0]
            data = app_icon_png(p) if p and os.path.exists(p) else None
            if data:
                self._respond(200, data, "image/png")
            else:
                self._respond(404, b"", "image/png")
        elif url.path == "/api/version":
            self._respond(200, json.dumps(check_update(), ensure_ascii=False),
                          "application/json; charset=utf-8")
        elif url.path in ("/", "/index.html"):
            page = os.path.join(resource_dir(), "page.html")
            self._respond(200, open(page, encoding="utf-8").read(),
                          "text/html; charset=utf-8")
        else:
            self._respond(404, "not found", "text/plain")

    def _read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n == 0:
            return {}
        return json.loads(self.rfile.read(n).decode("utf-8"))

    def _post(self, action):
        try:
            req = self._read_json()
            if action == "clone":
                if validate_name(req.get("name")):
                    return {"ok": False, "error": validate_name(req.get("name"))}
                return clone_create(req["name"])
            if action == "sync":
                return clone_sync(req["path"])
            if action == "syncall":
                failed = []
                for a in scan_wechat().get("apps", []):
                    if a["is_clone"] and not a["sync"]:
                        r = clone_sync(a["path"])
                        if not r.get("ok"):
                            failed.append(a["name"] + ":" + r.get("error", "?"))
                return {"ok": not failed, "note": "全部分身已更新" if not failed
                        else "部分更新失败: " + "；".join(failed)}
            if action == "start":
                return clone_start(req["path"])
            if action == "stop":
                return clone_stop(req["path"])
            if action == "delete":
                return clone_delete(req["path"], req.get("with_data"))
            if action == "open":
                return open_finder(req.get("path"))
            if action == "update":
                return update_deco(req.get("path"), req.get("name"),
                                   req.get("icon_b64"),
                                   bool(req.get("icns") or req.get("is_icns")))
            if action == "restore_icon":
                return restore_icon(req.get("path"))
            if action == "rename":
                return clone_rename(req.get("path"), req.get("name"))
            if action == "repairinfo":
                return repair_info(req.get("path"))
            if action == "repair":
                return clone_repair(req.get("path"), req.get("bundle_id"))
            if action == "open_fda":
                # 直接跳到「完全磁盘访问权限」设置面板, 免去找路径
                subprocess.run(
                    ["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"],
                    capture_output=True)
                return {"ok": True, "note": "已打开系统设置"}
            if action == "diag":
                return {"ok": True, "text": diag_text()}
            if action == "open_url":
                u = (req.get("url") or "").strip()
                if not u.startswith(("http://", "https://")):
                    return {"ok": False, "error": "仅支持打开网页链接"}
                subprocess.run(["open", u], capture_output=True)
                return {"ok": True}
            if action == "restart":
                return restart_service()
            if action == "shutdown":
                return stop_service()
            return {"ok": False, "error": "未知操作"}
        except Exception as e:
            return {"ok": False, "error": f"操作失败: {e}"}

    def do_POST(self):
        action = urlparse(self.path).path.rsplit("/", 1)[-1]
        res = self._post(action)
        # 操作后强制重扫返回最新状态
        if action in ("clone", "sync", "start", "stop", "delete", "update", "restore_icon", "rename", "repair"):
            res["apps"] = scan_wechat()
        body = json.dumps(res, ensure_ascii=False)
        self._respond(200, body, "application/json; charset=utf-8")

    def _respond(self, code, body, ctype):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


# ---------------------------------------------------------------------------
# 启动
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import socket as _s
    import time as _t
    with _s.socket() as _sock:
        busy = _sock.connect_ex(("127.0.0.1", PORT)) == 0
    if busy:
        print("端口 %d 已被占用, 可能已有服务在运行: http://127.0.0.1:%d" % (PORT, PORT), flush=True)
    else:
        print("微信分身管理 启动中…", flush=True)
        print("  服务端口: %d" % PORT, flush=True)
        print("  访问地址: http://127.0.0.1:%d" % PORT, flush=True)
    # 重启时旧进程刚释放端口, 稍等重试, 避免 Address already in use 导致服务起不来
    srv = None
    for _ in range(20):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
            break
        except OSError:
            _t.sleep(0.3)
    if srv is None:
        raise SystemExit("无法绑定端口 %d" % PORT)
    print("已就绪: http://127.0.0.1:%d" % PORT, flush=True)
    srv.serve_forever()