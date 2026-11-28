#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Chrome 稳定版三平台安装包 → 百度网盘（每周日任务，由 runner.py 调度）。

架构（2026-11-28 改为百度离线下载 + 版本目录隔离）：
    旧方案：GitHub Runner 下载 625MB → 分片上传（慢、易超时）
    中间方案：cloud_dl 直落平台目录 → 版本更新遇同名，百度自动加 (1)/(2) 副本
    当前方案：HEAD 取 ETag → 按 ETag 分版本子目录 → 只拉缺失平台。
              save_path 传 {平台目录}/{etag}/，百度在该目录内创建原名文件；
              每个版本一个独立目录，永不撞名，也不需要 state 标记文件。

鉴权：cloud_dl 是网页端离线下单接口，用 BDUSS Cookie（不是 OAuth token）：
    BAIDU_BDUSS / BAIDU_STOKEN / BAIDU_CVSRF 从 GitHub Secrets 注入。

配置（环境变量）：
    BAIDU_BDUSS       百度网页登录 cookie（必需）
    BAIDU_STOKEN      百度 STOKEN cookie（必需）
    BAIDU_CVSRF       bdstoken（cloud_dl 下单需要）
    CHROME_REMOTE_BASE 网盘根路径，默认 /apps/文件上传/chrome
    CHROME_WIN_URL / CHROME_MAC_URL / CHROME_LINUX_URL 覆盖下载源

用法：
    python chrome_upload.py --dry-run   # 只打印流转，不真的下单
    python chrome_upload.py             # 实际执行
"""
import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

REMOTE_BASE = os.environ.get("CHROME_REMOTE_BASE", "/apps/文件上传/chrome")

PLATFORMS = [
    {
        "key": "win64", "label": "Windows 64位 (MSI)",
        "url": os.environ.get("CHROME_WIN_URL",
            "https://dl.google.com/dl/chrome/install/googlechromestandaloneenterprise64.msi"),
        "filename": "googlechromestandaloneenterprise64.msi",
        "remote_dir": f"{REMOTE_BASE}/win64",
    },
    {
        "key": "mac", "label": "macOS Universal (dmg)",
        "url": os.environ.get("CHROME_MAC_URL",
            "https://dl.google.com/chrome/mac/stable/GGRO/googlechrome.dmg"),
        "filename": "googlechrome.dmg",
        "remote_dir": f"{REMOTE_BASE}/mac",
    },
    {
        "key": "linux64", "label": "Linux 64位 (deb)",
        "url": os.environ.get("CHROME_LINUX_URL",
            "https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb"),
        "filename": "google-chrome-stable_current_amd64.deb",
        "remote_dir": f"{REMOTE_BASE}/linux64",
    },
]

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
CLOUD_DL_URL = "https://pan.baidu.com/rest/2.0/services/cloud_dl"
XPAN_FILE_URL = "https://pan.baidu.com/rest/2.0/xpan/file"
CHECK_INTERVAL = 15   # 任务状态轮询间隔（秒）
CHECK_TIMEOUT = 1800  # 等待离线任务完成的最大时间（秒）


def baidu_cookie():
    """拼 BDUSS Cookie。缺失返回 ''，由调用方降级。"""
    bduss = os.environ.get("BAIDU_BDUSS", "")
    if not bduss:
        return ""
    return "BDUSS={}; STOKEN={}".format(bduss, os.environ.get("BAIDU_STOKEN", ""))


def baidu_get(url, params, timeout=60):
    """网页端 GET（BDUSS Cookie 鉴权）。"""
    cookie = baidu_cookie()
    if not cookie:
        raise RuntimeError("BAIDU_BDUSS 未配置")
    q = dict(params)
    q.setdefault("app_id", 250528)
    q.setdefault("t", int(time.time()))
    req = urllib.request.Request(
        url + "?" + urllib.parse.urlencode(q),
        headers={"User-Agent": UA, "Cookie": cookie, "Referer": "https://pan.baidu.com/disk/home"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    try:
        return json.loads(raw)
    except ValueError:
        raise RuntimeError("响应非 JSON: {}".format(raw[:200]))


def baidu_post_form(url, params, form, timeout=60):
    """网页端 POST form（BDUSS Cookie 鉴权）。"""
    cookie = baidu_cookie()
    if not cookie:
        raise RuntimeError("BAIDU_BDUSS 未配置")
    q = dict(params)
    q.setdefault("app_id", 250528)
    q.setdefault("t", int(time.time()))
    req = urllib.request.Request(
        url + "?" + urllib.parse.urlencode(q),
        data=urllib.parse.urlencode(form).encode("utf-8"),
        headers={
            "User-Agent": UA, "Cookie": cookie, "Referer": "https://pan.baidu.com/disk/home",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    try:
        return json.loads(raw)
    except ValueError:
        raise RuntimeError("响应非 JSON: {}".format(raw[:200]))


def http_head_etag(url):
    """HEAD 取 ETag（剥引号），失败返回 ''。"""
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=60) as resp:
            return (resp.headers.get("ETag") or "").strip().strip('"')
    except Exception as e:
        print("[chrome:state] HEAD 失败 {}: {!r}".format(url, e), file=sys.stderr)
        return ""


def version_dir(remote_dir, etag):
    """版本子目录：{remote_dir}/{etag}/，如 .../linux64/73336d9/。

    ETag 是 Google 官方稳定版的版本标识，随版本变化。cloud_dl 落盘时把
    save_path 当目录，在里面创建原名文件——用版本目录隔离开不同版本，
    就不会触发百度的 (1)/(2) 自动重命名。
    """
    safe = "".join(c for c in etag if c.isalnum() or c in "-_") or "na"
    return "{}/{}".format(remote_dir.rstrip("/"), safe)


def xpan_list(dir_path):
    """xpan list（BDUSS Cookie 鉴权），返回文件名集合。失败抛异常。"""
    data = baidu_get(XPAN_FILE_URL, {
        "method": "list", "dir": dir_path, "order": "name", "start": 0, "limit": 1000,
    })
    if data.get("errno", 0) != 0:
        raise RuntimeError("xpan list errno={}".format(data.get("errno")))
    # 网页端 BDUSS 鉴权返回 server_filename；OAuth token 返回 name。两者都兼容
    return [f.get("name") or f.get("server_filename") for f in (data.get("list") or [])]


def version_synced(p, etag):
    """某平台的版本目录里是否已有安装包。异常降级为 False（漏传代价 > 重复代价）。"""
    d = version_dir(p["remote_dir"], etag)
    try:
        names = xpan_list(d)
    except Exception as e:
        return False, "list {} 失败: {!r}".format(d, e)
    if p["filename"] in names:
        return True, "{} 已在网盘 {}".format(p["key"], d)
    return False, "{} 缺 {}".format(p["key"], d)


def cloud_dl_add(source_url, save_dir):
    """提交离线下载任务。返回 task_id；百度秒传时 rapid_download=1。"""
    csrf = os.environ.get("BAIDU_CVSRF", "")
    data = baidu_post_form(CLOUD_DL_URL,
        {"method": "add_task", "bdstoken": csrf},
        {"method": "add_task", "source_url": source_url, "save_path": save_dir},
    )
    if data.get("error_code") or data.get("errno", 0) not in (0, None):
        raise RuntimeError("cloud_dl 下单失败: {}".format(data))
    task_id = data.get("task_id")
    if not task_id:
        raise RuntimeError("cloud_dl 未返回 task_id: {}".format(data))
    print("[chrome:dl] 任务 {} 已提交 rapid={} → {}".format(
        task_id, data.get("rapid_download"), data.get("save_path")), file=sys.stderr)
    return task_id


def cloud_dl_wait(task_ids, timeout=CHECK_TIMEOUT):
    """轮询任务直到全部完成。返回 (ok, 说明)。

    百度任务列表里消失视为完成（成功或失败都查不到）；
    status 语义：0/1=等待/下载中，2=完成，-1=失败。
    """
    pending = set(task_ids)
    deadline = time.time() + timeout
    last_info = {}
    while pending and time.time() < deadline:
        try:
            data = baidu_get(CLOUD_DL_URL, {"method": "list_task"})
        except Exception as e:
            print("[chrome:dl] 查询任务状态失败: {!r}".format(e), file=sys.stderr)
            time.sleep(CHECK_INTERVAL)
            continue
        tasks = {str(t.get("task_id")): t for t in (data.get("task_info") or [])}
        for tid in list(pending):
            t = tasks.get(tid)
            if not t:
                pending.discard(tid)  # 从列表消失 = 已结束（秒传通常立即消失）
                continue
            status = t.get("status")
            last_info[tid] = {k: t.get(k) for k in ("status", "percent", "error_code")}
            if status == 2:
                pending.discard(tid)
            elif status in (-1, 4, 5):
                return False, "任务 {} 失败: {}".format(tid, last_info[tid])
        if pending:
            time.sleep(CHECK_INTERVAL)
    if pending:
        return False, "任务超时未完成: {} 最后状态 {}".format(sorted(pending), last_info)
    return True, "全部 {} 个离线任务完成".format(len(task_ids))


def run(ctx):
    """任务入口：HEAD ETag → 逐平台查版本目录 → 只拉缺失平台。"""
    dry = ctx.get("dry_run", False)

    # 1) 取三平台当前 ETag
    etags = {}
    for p in PLATFORMS:
        etags[p["key"]] = http_head_etag(p["url"])
        if not etags[p["key"]]:
            # ETag 拿不到就没法定位版本目录，本平台跳过（下次再试），不误下单
            print("[chrome] {} ETag 为空，本平台跳过".format(p["key"]), file=sys.stderr)

    if dry:
        print("[chrome] dry-run: 跳过预检与离线拉取", file=sys.stderr)
        tasks = [{"name": "离线拉取 {}".format(p["label"]), "ok": True, "dry_run": True,
                  "version_dir": version_dir(p["remote_dir"], etags[p["key"]])}
                 for p in PLATFORMS]
        return {"ok": True, "status": "ok",
                "message": "dry-run (3 平台离线拉取跳过)",
                "stages": {"download": tasks, "upload": []}}

    # 2) 逐平台预检：版本目录里已有安装包 → 该平台跳过
    missing = []
    already = []
    for p in PLATFORMS:
        etag = etags[p["key"]]
        if not etag:
            continue
        ok, why = version_synced(p, etag)
        print("[chrome:state] {}".format(why), file=sys.stderr)
        if ok:
            already.append(p["key"])
        else:
            missing.append(p)

    # 3) 仅对缺失平台提交离线下载任务（save_path = 版本目录）
    task_ids = []
    submitted = []
    if ctx.get("force"):
        missing = PLATFORMS  # --force 强制全量重拉（仍进各自版本目录，不撞名）
    for p in missing:
        vdir = version_dir(p["remote_dir"], etags[p["key"]])
        try:
            tid = cloud_dl_add(p["url"], vdir)
            task_ids.append(tid)
            submitted.append({"name": "离线拉取 {}".format(p["label"]),
                              "ok": True, "task_id": tid, "version_dir": vdir})
        except Exception as e:
            submitted.append({"name": "离线拉取 {}".format(p["label"]),
                              "ok": False, "status": "error", "message": repr(e),
                              "version_dir": vdir})

    if not task_ids:
        if already and not submitted:
            return {"ok": True, "status": "up_to_date",
                    "message": "三平台版本目录均已存在: {}".format(already),
                    "stages": {"download": [], "upload": []}}
        return {"ok": False, "status": "error", "message": "离线任务全部提交失败",
                "stages": {"download": submitted, "upload": []}}

    # 4) 等待任务完成
    ok, why = cloud_dl_wait(task_ids)
    for r in submitted:
        if r.get("ok"):
            r["detail"] = why
    if not ok:
        return {"ok": False, "status": "error", "message": why,
                "stages": {"download": submitted, "upload": []}}

    return {"ok": True, "status": "ok",
            "message": "离线拉取完成 {}（版本目录隔离，无 (1) 副本）: {}".format(
                [r.get("version_dir") for r in submitted], why),
            "stages": {"download": submitted, "upload": [], "already_ok": already}}


def is_sunday():
    """周日调度判断（本地日期）。"""
    return datetime.datetime.now().weekday() == 6


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Chrome 三平台稳定版安装包 → 百度网盘（离线下载）")
    ap.add_argument("--dry-run", action="store_true", help="只打印流转，不真的下单")
    args = ap.parse_args()
    res = run({"dry_run": args.dry_run})
    print(json.dumps(res, ensure_ascii=False))
    sys.exit(0 if res["ok"] else 1)
