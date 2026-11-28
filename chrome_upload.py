#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Chrome 稳定版三平台安装包 → 百度网盘（每周日任务，由 runner.py 调度）。

平台与网盘目录（按平台分目录）：
    win64    → /apps/文件上传/chrome/win64/   （MSI 企业版 64 位）
    mac      → /apps/文件上传/chrome/mac/     （Universal dmg，含 Intel+Apple Silicon）
    linux64  → /apps/文件上传/chrome/linux64/ （deb amd64）

队列依赖（由 queues.StageQueues 保证）：
    download 阶段：3 个平台全部下载成功后，upload 阶段才启动
    upload   阶段：3 个平台分别上传到自己的子目录
    —— 任一平台下载失败，上传阶段 3 个作业全部跳过（不会传半截文件）。

配置（环境变量）：
    BAIDU_ACCESS_TOKEN    百度网盘 token（上传必需，缺失时上传作业报失败）
    CHROME_TMP_DIR        本地临时目录，默认系统临时目录
    CHROME_WIN_URL        覆盖 win64 下载源
    CHROME_MAC_URL        覆盖 mac 下载源
    CHROME_LINUX_URL      覆盖 linux64 下载源
    CHROME_REMOTE_BASE    网盘根路径，默认 /apps/文件上传/chrome

用法：
    python chrome_upload.py --dry-run   # 只走队列流转，不真下载/上传
    python chrome_upload.py             # 实际执行 3 平台下载 + 上传
"""
import datetime
import json
import os
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REMOTE_BASE = os.environ.get("CHROME_REMOTE_BASE", "/apps/文件上传/chrome")
TMP_DIR = os.environ.get("CHROME_TMP_DIR", tempfile.gettempdir())

# 三平台稳定版官方安装器（URL 始终指向该平台最新稳定版）
PLATFORMS = [
    {
        "key": "win64",
        "label": "Windows 64位 (MSI)",
        "url": os.environ.get(
            "CHROME_WIN_URL",
            "https://dl.google.com/dl/chrome/install/googlechromestandaloneenterprise64.msi"),
        "filename": "googlechromestandaloneenterprise64.msi",
        "remote_dir": f"{REMOTE_BASE}/win64",
    },
    {
        "key": "mac",
        "label": "macOS Universal (dmg)",
        # 官方稳定版入口，302 → universal/stable/googlechrome.dmg（自动跟随）
        "url": os.environ.get(
            "CHROME_MAC_URL",
            "https://dl.google.com/chrome/mac/stable/GGRO/googlechrome.dmg"),
        "filename": "googlechrome.dmg",
        "remote_dir": f"{REMOTE_BASE}/mac",
    },
    {
        "key": "linux64",
        "label": "Linux 64位 (deb)",
        "url": os.environ.get(
            "CHROME_LINUX_URL",
            "https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb"),
        "filename": "google-chrome-stable_current_amd64.deb",
        "remote_dir": f"{REMOTE_BASE}/linux64",
    },
]

CHUNK = 1 << 20   # 1MB
TIMEOUT = 1800    # 30 分钟（单平台 ~300MB 慢网兜底）

# 百度 xpan list（只读，用于检查网盘上是否已存当前版本的 state 标记）
XPAN_LIST_URL = "https://pan.baidu.com/rest/2.0/xpan/file"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"


def http_head_etag(url):
    """HEAD 取 ETag（强/弱引号都剥掉），失败返回 ''。"""
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=60) as resp:
            return (resp.headers.get("ETag") or "").strip().strip('"')
    except Exception as e:
        print(f"[chrome:state] HEAD 失败 {url}: {e!r}", file=sys.stderr)
        return ""


def state_filename(etags):
    """用三平台 ETag 拼出标记文件名，如 state_w733e5b2_m7343a08-e441ac88_l73336d9.json。"""
    def safe(s):
        return "".join(c for c in s if c.isalnum() or c in "-_") or "na"
    return "state_w{}_m{}_l{}.json".format(
        safe(etags.get("win64", "")), safe(etags.get("mac", "")), safe(etags.get("linux64", ""))
    )


def netdisk_has_state(ctx):
    """检查网盘上是否已有当前版本的标记文件。

    返回 (bool, 说明)。任何异常（token 缺失、list 失败）都降级为 False
    ——让调用方照常下载上传，避免误判"已是最新"而漏传。
    """
    token = os.environ.get("BAIDU_ACCESS_TOKEN", "")
    if not token:
        return False, "无 BAIDU_ACCESS_TOKEN，跳过预检"

    etags = {}
    for p in PLATFORMS:
        e = http_head_etag(p["url"])
        if not e:
            return False, "{} ETag 获取失败，跳过预检".format(p["key"])
        etags[p["key"]] = e

    params = urllib.parse.urlencode({
        "method": "list", "access_token": token,
        "dir": REMOTE_BASE, "order": "name", "start": 0, "limit": 1000,
    })
    try:
        req = urllib.request.Request(XPAN_LIST_URL + "?" + params, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        return False, "网盘 list 失败: {!r}".format(e)
    if data.get("errno", 0) != 0:
        return False, "网盘 list errno={}".format(data.get("errno"))

    name = state_filename(etags)
    names = [f.get("name") for f in (data.get("list") or [])]
    if name in names:
        return True, "网盘已有标记 {}（三平台均为当前版本）".format(name)
    return False, "标记 {} 不在网盘（需下载上传）".format(name)


def write_state_marker(ctx, etags):
    """三平台全部上传成功后，在网盘写一个空标记文件（文件名编码三个 ETag）。

    用本地临时小文件 + 既有上传脚本；失败只告警不致命——下次会重复下载上传，
    不会漏传。
    """
    token = os.environ.get("BAIDU_ACCESS_TOKEN", "")
    if not token:
        print("[chrome:state] 无 token，跳过写标记", file=sys.stderr)
        return
    name = state_filename(etags)
    tmp = os.path.join(TMP_DIR, name)
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps({
                "etags": etags,
                "written_at": datetime.datetime.now().isoformat(timespec="seconds"),
            }, ensure_ascii=False))
        cmd = [sys.executable, os.path.join(BASE_DIR, "baidu_upload.py"),
               tmp, f"{REMOTE_BASE}/{name}", "--part-size", "4"]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=300)
        if proc.returncode != 0:
            print("[chrome:state] 写标记失败: {}".format(
                (proc.stderr or proc.stdout)[-300:]), file=sys.stderr)
        else:
            print("[chrome:state] 已写标记 {}".format(name), file=sys.stderr)
    except Exception as e:
        print("[chrome:state] 写标记异常: {!r}".format(e), file=sys.stderr)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def download_chrome(ctx, platform_key=None, url=None, filename=None):
    """下载作业：流式写盘。产物 artifacts 带平台前缀，避免三平台互相覆盖。"""
    p = next((x for x in PLATFORMS if x["key"] == platform_key), None)
    if not p:
        return {"ok": False, "status": "error", "message": f"未知平台 {platform_key}"}
    url = url or p["url"]
    filename = filename or p["filename"]

    dest = os.path.join(TMP_DIR, filename)
    print(f"[chrome:{p['key']}] 下载 {url} → {dest}", file=sys.stderr)
    req = urllib.request.Request(url, headers={"User-Agent": "margin-broadcast-chrome"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp, open(dest, "wb") as f:
        total = int(resp.headers.get("Content-Length") or 0)
        got = 0
        while True:
            chunk = resp.read(CHUNK)
            if not chunk:
                break
            f.write(chunk)
            got += len(chunk)
        if total and got != total:
            raise RuntimeError(f"下载不完整: {got}/{total} bytes")
    size = os.path.getsize(dest)
    print(f"[chrome:{p['key']}] 下载完成 {size} bytes", file=sys.stderr)
    return {
        "ok": True,
        "artifacts": {
            f"local_file_{p['key']}": dest,
            f"size_{p['key']}": size,
        },
        "detail": f"{p['label']} {filename} {size} bytes",
    }


def upload_chrome(ctx, platform_key=None, remote_dir=None):
    """上传作业：从 ctx["stage_artifacts"] 取本平台文件，分片上传到本平台子目录。"""
    p = next((x for x in PLATFORMS if x["key"] == platform_key), None)
    if not p:
        return {"ok": False, "status": "error", "message": f"未知平台 {platform_key}"}

    artifacts = ctx.get("stage_artifacts") or {}
    local_file = artifacts.get(f"local_file_{p['key']}")
    token = os.environ.get("BAIDU_ACCESS_TOKEN", "")
    if not token:
        return {"ok": False, "status": "error",
                "message": "缺少 BAIDU_ACCESS_TOKEN，无法上传网盘"}
    if not local_file:
        return {"ok": False, "status": "error",
                "message": f"{p['key']} 无本地文件（前置下载未提供）"}

    remote_dir = remote_dir or p["remote_dir"]
    remote_path = f"{remote_dir.rstrip('/')}/{os.path.basename(local_file)}"
    print(f"[chrome:{p['key']}] 上传 {local_file} → {remote_path}", file=sys.stderr)
    cmd = [sys.executable, os.path.join(BASE_DIR, "baidu_upload.py"),
           local_file, remote_path, "--part-size", "4"]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=TIMEOUT)
    if proc.returncode != 0:
        return {"ok": False, "status": "error",
                "message": f"{p['key']} 上传失败 rc={proc.returncode}: "
                           f"{(proc.stderr or proc.stdout)[-400:]}"}
    print(f"[chrome:{p['key']}] 上传完成", file=sys.stderr)
    return {"ok": True, "platform": p["key"], "remote_path": remote_path,
            "detail": "分片上传成功"}


def run(ctx):
    """runner.py 任务入口：网盘版本预检 → 3 平台下载队列 + 3 平台上传队列。

    --force 或 dry-run 时跳过预检（强制重下 / 只流转不落盘）；
    预检命中标记则整段跳过，避免每周重复下载上传 625MB。
    """
    from queues import StageQueues

    # 预检：网盘上已有当前三平台版本的标记 → 什么也不用做
    if not ctx.get("force") and not ctx.get("dry_run"):
        has, why = netdisk_has_state(ctx)
        print(f"[chrome:state] 预检: {why}", file=sys.stderr)
        if has:
            return {"ok": True, "status": "up_to_date", "message": why,
                    "stages": {"download": [], "upload": []}}

    q = StageQueues(dry_run=ctx.get("dry_run", False))
    for p in PLATFORMS:
        q.download.add(f"下载 {p['label']}", download_chrome,
                       platform_key=p["key"], url=p["url"], filename=p["filename"])
    for p in PLATFORMS:
        q.upload.add(f"上传 {p['label']} → {p['remote_dir']}", upload_chrome,
                     platform_key=p["key"], remote_dir=p["remote_dir"])

    result = q.run(ctx)
    if result["ok"] and not ctx.get("dry_run"):
        # 三平台全部上传成功后才写标记：先在标记里存好本次 ETag
        etags = {}
        for p in PLATFORMS:
            etags[p["key"]] = http_head_etag(p["url"])
        write_state_marker(ctx, etags)
    return {
        "ok": result["ok"],
        "status": result["status"],
        "message": result["message"],
        "stages": result["stages"],
    }


def is_sunday():
    """周日调度判断（本地日期）。"""
    return datetime.datetime.now().weekday() == 6


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Chrome 三平台稳定版安装包 → 百度网盘")
    ap.add_argument("--dry-run", action="store_true", help="只走队列流转，不真下载/上传")
    args = ap.parse_args()
    res = run({"dry_run": args.dry_run})
    print(json.dumps(res, ensure_ascii=False))
    sys.exit(0 if res["ok"] else 1)
