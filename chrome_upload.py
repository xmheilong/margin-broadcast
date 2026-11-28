#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Chrome 稳定版三平台安装包 → 百度网盘（每周日任务，由 runner.py 调度）。

架构（2026-11-28 改为百度离线下载）：
    旧方案：GitHub Runner 下载 625MB → 分片上传到百度网盘（慢、易超时）
    新方案：HEAD 取 ETag → 网盘查 state 标记 → 命中则跳过；
            未命中则调 cloud_dl 让百度服务器直接从 Google URL 拉取（秒传优先），
            全程不经 GitHub Runner，零下载零上传。

标记文件把三个 ETag 编码进文件名（state_w{etag}_m{etag}_l{etag}.json），
只在三平台离线任务全部成功后才写入，避免"标记已写但文件没拿到"。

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

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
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


def state_filename(etags):
    """state_w{etag}_m{etag}_l{etag}.json（ETag 里的引号已剥，只留安全字符）。"""
    def safe(s):
        return "".join(c for c in s if c.isalnum() or c in "-_") or "na"
    return "state_w{}_m{}_l{}.json".format(
        safe(etags.get("win64", "")), safe(etags.get("mac", "")), safe(etags.get("linux64", ""))
    )


def xpan_list(dir_path):
    """xpan list（BDUSS Cookie 鉴权），返回文件名集合。失败抛异常。"""
    data = baidu_get(XPAN_FILE_URL, {
        "method": "list", "dir": dir_path, "order": "name", "start": 0, "limit": 1000,
    })
    if data.get("errno", 0) != 0:
        raise RuntimeError("xpan list errno={}".format(data.get("errno")))
    # 网页端 BDUSS 鉴权返回 server_filename；OAuth token 返回 name。两者都兼容
    return [f.get("name") or f.get("server_filename") for f in (data.get("list") or [])]


def netdisk_has_state(etags):
    """网盘上是否已有当前版本的 state 标记。异常一律降级为 False（漏传代价 > 重复代价）。"""
    try:
        names = xpan_list(REMOTE_BASE)
    except Exception as e:
        return False, "网盘 list 失败，跳过预检: {!r}".format(e)
    name = state_filename(etags)
    if name in names:
        return True, "网盘已有标记 {}（三平台均为当前版本）".format(name)
    return False, "标记 {} 不在网盘（需离线拉取）".format(name)


def xpan_delete(paths):
    """删除网盘文件（filemanager opera=delete，同步）。paths 是完整路径列表。"""
    if not paths:
        return
    csrf = os.environ.get("BAIDU_CVSRF", "")
    params = {"method": "filemanager", "bdstoken": csrf, "opera": "delete"}
    form = {"async": "0", "filelist": json.dumps(paths, ensure_ascii=False)}
    data = baidu_post_form(XPAN_FILE_URL, params, form)
    if data.get("errno", 0) != 0:
        raise RuntimeError("删除旧文件失败 errno={}: {}".format(data.get("errno"), data))


def clear_old_installers(remote_dir, filename):
    """下单前清空目标目录的旧安装包（含百度自动加的 (1)/(2) 副本）。

    百度 cloud_dl 落盘时若同名文件已存在会自动加 (1) 后缀，造成版本更新后
    目录里堆积多个副本。下单前先删掉，落盘时目录为空，就不会产生 (1)。
    只删与 filename 主名匹配的文件，不碰其他内容。
    """
    stem = os.path.splitext(filename)[0]  # 如 google-chrome-stable_current_amd64
    try:
        names = xpan_list(remote_dir)
    except Exception as e:
        print("[chrome:clean] list {} 失败，跳过清理: {!r}".format(remote_dir, e), file=sys.stderr)
        return
    stale = [n for n in names if n and n.startswith(stem)]
    if not stale:
        return
    paths = ["{}/{}".format(remote_dir.rstrip("/"), n) for n in stale]
    try:
        xpan_delete(paths)
        print("[chrome:clean] 已清理 {} 个旧文件: {}".format(len(paths), stale), file=sys.stderr)
    except Exception as e:
        # 清理失败不阻断下单：最坏情况是又多一个 (1)，下次可再清
        print("[chrome:clean] 清理失败（继续下单）: {!r}".format(e), file=sys.stderr)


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


def write_state_marker(etags):
    """三平台全部成功后，在网盘写标记文件（文件名即状态，内容仅供参考）。

    复用 baidu_upload.py 上传一个几百字节的小文件——不经 625MB 传输，很快。
    失败只告警不致命：下次会重新拉取，不会漏文件。
    """
    import subprocess
    token = os.environ.get("BAIDU_ACCESS_TOKEN", "")
    if not token:
        print("[chrome:state] 无 BAIDU_ACCESS_TOKEN，跳过写标记", file=sys.stderr)
        return
    name = state_filename(etags)
    tmp = os.path.join(BASE_DIR, ".{}.tmp".format(name))
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps({
                "etags": etags,
                "written_at": datetime.datetime.now().isoformat(timespec="seconds"),
            }, ensure_ascii=False))
        cmd = [sys.executable, os.path.join(BASE_DIR, "baidu_upload.py"),
               tmp, "{}/{}".format(REMOTE_BASE, name), "--part-size", "4"]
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


def run(ctx):
    """任务入口：HEAD ETag → 网盘预检 → 离线拉取三平台 → 写 state 标记。"""
    dry = ctx.get("dry_run", False)

    # 1) 取三平台当前 ETag
    etags = {}
    for p in PLATFORMS:
        etags[p["key"]] = http_head_etag(p["url"])

    if dry:
        print("[chrome] dry-run: 跳过预检与离线拉取", file=sys.stderr)
        tasks = [{"name": "离线拉取 {}".format(p["label"]), "ok": True, "dry_run": True}
                 for p in PLATFORMS]
        return {"ok": True, "status": "ok",
                "message": "dry-run (3 平台离线拉取跳过)",
                "stages": {"download": tasks, "upload": []}}

    # 2) 预检：网盘已有当前版本标记 → 整段跳过
    if not ctx.get("force"):
        has, why = netdisk_has_state(etags)
        print("[chrome:state] 预检: {}".format(why), file=sys.stderr)
        if has:
            return {"ok": True, "status": "up_to_date", "message": why,
                    "stages": {"download": [], "upload": []}}

    # 3) 提交三个离线下载任务（百度服务器直接拉 Google URL）
    #    先清目标目录的旧安装包，避免百度自动加 (1)/(2) 造成副本堆积
    task_ids = []
    submitted = []
    for p in PLATFORMS:
        clear_old_installers(p["remote_dir"], p["filename"])
        try:
            tid = cloud_dl_add(p["url"], p["remote_dir"])
            task_ids.append(tid)
            submitted.append({"name": "离线拉取 {}".format(p["label"]),
                              "ok": True, "task_id": tid})
        except Exception as e:
            submitted.append({"name": "离线拉取 {}".format(p["label"]),
                              "ok": False, "status": "error", "message": repr(e)})
    if not task_ids:
        return {"ok": False, "status": "error", "message": "三个离线任务全部提交失败",
                "stages": {"download": submitted, "upload": []}}

    # 4) 等待任务完成
    ok, why = cloud_dl_wait(task_ids)
    for r in submitted:
        if r.get("ok") and not r.get("dry_run"):
            r["detail"] = why
    if not ok:
        return {"ok": False, "status": "error", "message": why,
                "stages": {"download": submitted, "upload": []}}

    # 5) 三平台全成功 → 写标记（下次预检命中即可跳过）
    write_state_marker(etags)
    return {"ok": True, "status": "ok",
            "message": "三平台离线拉取完成（不经 Runner 中转）: {}".format(why),
            "stages": {"download": submitted, "upload": []}}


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
