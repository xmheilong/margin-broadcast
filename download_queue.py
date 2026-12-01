#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下载队列任务（runner.py 注册，清单驱动，按任务调度）。

唯一真相源是 netdisk_tasks.json：读清单 → 调度过滤 → 展开作业 → 逐作业同步。

两种任务类型：
    - fixed：jobs 静态写在清单里（chrome 三平台 × 两网盘共 6 条）。
    - github_release：运行时查 GitHub Releases API 取最新 tag + assets，
      每个 asset 都展开成「文件 × 网盘」作业（子目录名从文件名派生，不依赖平台映射），
      版本目录用 release tag（如 v1.0.31），同 tag 已有同名文件即 up_to_date。

通用能力：HEAD ETag → 版本目录隔离 → 增量预检 → 网盘离线下单 → 轮询。
支持两个并列驱动（按作业 driver 字段分发，默认 baidu）：
    - baidu：baidu_offline.sync_job（cloud_dl，逐作业等待）
    - xunlei：xunlei_offline.sync_jobs（api-pan.xunlei.com UPLOAD_TYPE_URL；
      共享一个会话先全部下单再统一轮询，多个云添加并行，只受账号额度限制）

调度：每个任务的 schedule.weekdays（Python weekday，周日=6）；--force / --only 只绕过
     调度门禁，同名去重预检始终保留（手动触发走同一条处理链）。
     只有显式 --redownload 才跳过去重预检强制重下。--dry-run 只展开并打印版本目录（不下单）。
新增任务：只改 netdisk_tasks.json 加一条 dict，不动本文件。
"""
import datetime
import json
import os
import re
import sys
import urllib.error
import urllib.request

import baidu_offline
import xunlei_offline

DRIVERS = {
    "baidu": baidu_offline.sync_job,
    "xunlei": xunlei_offline.sync_job,
}

MANIFEST_PATH = os.environ.get(
    "NETDISK_TASKS_MANIFEST",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "netdisk_tasks.json"),
)
GITHUB_API = "https://api.github.com"
ENV_PLACEHOLDER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*):-([^}]*)\}")
UA = "Mozilla/5.0 (compatible; margin-broadcast/1.0)"


# ---------------------------------------------------------------------------
# 清单读取 + 环境变量占位符（保留 CHROME_*_URL / CHROME_REMOTE_BASE 覆盖能力）
# ---------------------------------------------------------------------------
def _resolve_env(value):
    """递归替换 ${VAR:-default}；环境变量存在（含空串）就用其值，否则用 default。"""
    if isinstance(value, str):
        return ENV_PLACEHOLDER.sub(
            lambda m: os.environ.get(m.group(1), m.group(2)), value)
    if isinstance(value, list):
        return [_resolve_env(v) for v in value]
    if isinstance(value, dict):
        return {k: _resolve_env(v) for k, v in value.items()}
    return value


def load_manifest():
    with open(MANIFEST_PATH, "r", encoding="utf-8") as f:
        return _resolve_env(json.load(f))


def is_scheduled(task, force=False, only=False):
    """任务级调度门禁：weekdays 命中才跑；--force / --only 绕过调度窗口。

    注意这里只决定是否「今天跑」，不涉及作业内部的同名去重预检。
    """
    if force or only:
        return True
    schedule = task.get("schedule") or {}
    weekdays = schedule.get("weekdays")
    if not weekdays:
        return True
    return datetime.datetime.now().weekday() in weekdays


# ---------------------------------------------------------------------------
# GitHub Releases 发现
# ---------------------------------------------------------------------------
def _github_json(url):
    """GET GitHub API 返回 JSON；有 GITHUB_TOKEN 就带上（匿名限 60 次/小时）。"""
    headers = {"User-Agent": UA, "Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN", "")
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def asset_subdir(asset_name):
    """从 asset 文件名派生子目录名：去掉常见扩展名，保留版本号里的点。

    例：OpenBrowser-Linux-x86_64-with-kernel.tar.gz -> OpenBrowser-Linux-x86_64-with-kernel
        opencode-desktop-linux-amd64.deb            -> opencode-desktop-linux-amd64
    去不干净也无妨，只要稳定唯一即可（同 tag 同文件名 → 同目录）。
    """
    name = asset_name
    for ext in (".tar.gz", ".tar.xz", ".tar.bz2", ".tgz", ".zip", ".dmg",
                ".exe", ".deb", ".rpm", ".msi", ".pkg", ".dmg", ".tar",
                ".gz", ".xz", ".bz2", ".7z", ".rar", ".bin", ".apk"):
        if name.lower().endswith(ext):
            return name[:-len(ext)]
    return name


def _resolve_302(url, extra_headers=None, timeout=60):
    """用 NoRedirect 只取 302 Location，不下载文件体。返回 Location 或 ''。"""
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def __init__(self):
            self.location = None

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            self.location = newurl
            return None  # 不跟随，只记录 Location

    nr = _NoRedirect()
    opener = urllib.request.build_opener(nr)
    headers = {"User-Agent": UA, "Range": "bytes=0-0"}
    headers.update(extra_headers or {})
    req = urllib.request.Request(url, headers=headers)
    try:
        opener.open(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        # 302 被 NoRedirect 拦下后以 HTTPError 抛出：Location 优先取回调记录的，
        # 兜底从响应头取（不同 urllib 版本行为可能不同）
        if not nr.location:
            nr.location = exc.headers.get("Location") if exc.headers else None
    except Exception:
        return ""
    return nr.location or ""


def resolve_asset_url(url, log_prefix="gh", api_url=""):
    """把 GitHub release 的下载地址解析成最终直链。

    browser_download_url 指向 github.com，会 302 到 release-assets.githubusercontent.com
    的带签名直链；百度/迅雷离线服务端抓不到这层跳转，必须喂最终直链。
    用 Range: bytes=0-0 + 自定义 NoRedirect handler 只读 Location，不下载文件体。

    两级解析（本地网络对 github.com 主站下载路径可能超时，但 api.github.com 可达）：
      1. browser_download_url（github.com）
      2. 失败时回退 api_url = api.github.com/repos/.../releases/assets/{id}
         （带 Accept: application/octet-stream 同样 302 到最终直链）
    解析失败时回退原 URL（并告警），不阻断下单。
    """
    # 优先 api.github.com（本地网络对 github.com 主站下载路径常超时）；
    # 失败再兜底 browser_download_url（github.com，CI 上通常可达）。
    loc = ""
    if api_url:
        loc = _resolve_302(api_url, extra_headers={"Accept": "application/octet-stream"},
                           timeout=15)
    if not loc:
        print("[{}] api.github.com 直链解析失败，改试 github.com browser_download_url".format(
            log_prefix), file=sys.stderr)
        loc = _resolve_302(url, timeout=15)
    if loc:
        return loc
    print("[{}] 未取得 302 Location，回退原 URL: {}".format(log_prefix, url),
          file=sys.stderr)
    return url


def expand_github_release(task, defaults):
    """查最新 release → 展开「平台 × 网盘」作业。返回 (jobs, error)。"""
    repo = task["repo"]
    try:
        release = _github_json("{}/repos/{}/releases/latest".format(GITHUB_API, repo))
    except Exception as e:
        return [], "查询 {} 最新 release 失败: {!r}".format(repo, e)

    tag = release.get("tag_name")
    if not tag:
        return [], "{} 最新 release 无 tag_name".format(repo)

    assets = release.get("assets") or []
    exclude = set(task.get("exclude") or [])
    drivers = task.get("drivers") or defaults.get("drivers") or ["baidu"]
    remote_base = task.get("remote_dir") or defaults.get("remote_base", "/apps/文件上传")

    jobs = []
    skipped = []
    url_cache = {}  # browser_download_url -> 解析后的直链，同一资产多网盘共用
    for asset in assets:
        name = asset.get("name", "")
        url = asset.get("browser_download_url")
        if not name or not url:
            skipped.append("{}（无文件名或下载地址）".format(name))
            continue
        subdir = asset_subdir(name)
        if subdir in exclude or name in exclude:
            skipped.append("{}（exclude）".format(name))
            continue
        # 关键：解析 302 → 直链（百度/迅雷离线服务端抓不到 GitHub 的跳转）
        if url not in url_cache:
            asset_id = asset.get("id")
            api_url = "{}/repos/{}/releases/assets/{}".format(GITHUB_API, repo, asset_id) if asset_id else ""
            url_cache[url] = resolve_asset_url(url, log_prefix=task["key"], api_url=api_url)
        url = url_cache[url]
        for driver in drivers:
            label = "百度" if driver == "baidu" else "迅雷"
            jobs.append({
                "key": "{}_{}_{}".format(task["key"], subdir, driver),
                "name": "{} {} [{}]".format(task["key"], subdir, label),
                "url": url,
                "filename": name,
                "remote_dir": "{}/{}".format(remote_base.rstrip("/"), subdir),
                "driver": driver,
                "version": tag,
            })

    if skipped:
        print("[{}] 跳过 assets: {}".format(task["key"], ", ".join(skipped)),
              file=sys.stderr)
    return jobs, None


def expand_fixed(task):
    """静态作业原样展开，driver 默认 baidu。"""
    jobs = []
    for raw in task.get("jobs") or []:
        job = dict(raw)
        job.setdefault("driver", "baidu")
        jobs.append(job)
    return jobs, None


def expand_tasks(manifest, force=False, only=False):
    """返回 [(task_key, jobs, error, state), ...]，已按 schedule 过滤。"""
    defaults = manifest.get("defaults") or {}
    expanded = []
    for task in manifest.get("tasks") or []:
        key = task.get("key", "?")
        if not is_scheduled(task, force=force, only=only):
            expanded.append((key, [], None, "skipped"))
            continue
        ttype = task.get("type", "fixed")
        if ttype == "github_release":
            jobs, err = expand_github_release(task, defaults)
        elif ttype == "fixed":
            jobs, err = expand_fixed(task)
        else:
            jobs, err = [], "未知任务类型: {}".format(ttype)
        expanded.append((key, jobs, err, "ok"))
    return expanded


# ---------------------------------------------------------------------------
# 任务入口
# ---------------------------------------------------------------------------
def run(ctx):
    dry = ctx.get("dry_run", False)
    force = ctx.get("force", False)            # 只绕过调度窗口
    only = ctx.get("only")
    redownload = ctx.get("redownload", False)  # 显式强制重下才跳过去重

    manifest = load_manifest()
    expanded = expand_tasks(manifest, force=force, only=only)

    results = []
    xunlei_slots = []  # (results 下标, job, task_key)：迅雷作业统一批量处理
    for key, jobs, err, state in expanded:
        if state == "skipped":
            results.append({"ok": True, "status": "skipped", "task": key,
                            "key": key, "name": key, "version_dir": "",
                            "message": "今日不在调度窗口"})
            continue
        if err:
            results.append({"ok": False, "status": "error", "task": key,
                            "key": key, "name": key, "version_dir": "",
                            "message": err})
            continue
        for job in jobs:
            if job.get("enabled") is False:
                continue
            driver = job.get("driver", "baidu")
            if driver == "xunlei":
                # 占位：稍后由 sync_jobs 一次下单全部迅雷作业、统一轮询，
                # 云添加并行进行（下载在迅雷服务器侧）。占位保持结果顺序不变。
                slot = len(results)
                results.append(None)
                xunlei_slots.append((slot, job, key))
                continue
            try:
                sync = DRIVERS.get(driver)
                if sync is None:
                    r = {"ok": False, "status": "error", "key": job.get("key"),
                         "name": job.get("name"), "version_dir": "",
                         "message": "未知 driver: {}".format(driver)}
                else:
                    # force 已在 expand_tasks 里消费掉（仅调度门禁），不能再透传给
                    # sync_job——否则手动触发会跳过去重预检，产生 (1)/(2) 副本。
                    # 只有显式 redownload 才允许跳过去重。
                    r = sync(job, force=redownload, dry=dry)
            except Exception as e:
                r = {"ok": False, "status": "error", "key": job.get("key"),
                     "name": job.get("name"), "version_dir": "", "message": repr(e)}
            r["task"] = key
            results.append(r)

    if xunlei_slots:
        xjobs = [job for _, job, _ in xunlei_slots]
        try:
            rs = xunlei_offline.sync_jobs(xjobs, force=redownload, dry=dry)
        except Exception as e:
            rs = [{"ok": False, "status": "error",
                   "message": "迅雷批量下单失败: {!r}".format(e)} for _ in xjobs]
        for (slot, job, task_key), r in zip(xunlei_slots, rs):
            r["task"] = task_key
            results[slot] = r

    failed = [r for r in results if not r.get("ok") or r.get("status") == "error"]
    ok = not failed
    if dry:
        status = "ok"
        message = "dry-run: {} 个作业（不下单）".format(len(results))
    elif ok and results and all(r.get("status") in ("up_to_date", "skipped") for r in results):
        status = "up_to_date"
        message = "全部 {} 个作业已是最新版本".format(len(results))
    else:
        status = "ok" if ok else "error"
        message = "下载队列 {} 个作业，失败 {} 个".format(len(results), len(failed))

    return {"ok": ok, "status": status, "message": message,
            "stages": {"download": results}}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="网盘离线下载队列（清单驱动，百度+迅雷并行）")
    ap.add_argument("--dry-run", action="store_true", help="只展开并打印作业版本目录，不下单")
    ap.add_argument("--force", action="store_true", help="绕过调度门禁（同名去重预检仍保留）")
    ap.add_argument("--redownload", action="store_true",
                    help="强制重新下载（跳过同名去重，仅确认文件损坏时用）")
    args = ap.parse_args()
    res = run({"dry_run": args.dry_run, "force": args.force,
               "redownload": args.redownload})
    print(json.dumps(res, ensure_ascii=False, indent=2))
    sys.exit(0 if res["ok"] else 1)
