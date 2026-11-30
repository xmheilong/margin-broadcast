#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""百度网盘离线下载通用库（2026-11-28 从 chrome_upload.py 抽出）。

职责（无业务知识，可用于任何"源 URL → 网盘"的下载任务）：
    - BDUSS Cookie 鉴权（cloud_dl / xpan 网页端接口）
    - HEAD 取源 URL 的 ETag 作为版本标识
    - ETag 版本目录隔离：{remote_dir}/{etag}/，百度在该目录内创建原名文件，
      不同版本物理隔离，永不产生 (1)/(2) 重复副本
    - cloud_dl 下单 + list_task 轮询
    - sync_job(job, force, dry)：单作业完整流程，返回结果 dict

不负责：作业清单、调度规则、结果汇总格式（这些在 download_queue.py）。

凭据读取：GitHub Actions 走环境变量（Secrets 注入）；本地测试从 .env.local 读取
（与 xunlei_offline 一致，不覆盖已有环境变量）：
    BAIDU_BDUSS   百度网页登录 cookie（必需）
    BAIDU_STOKEN  STOKEN cookie（必需）
    BAIDU_CVSRF   csrfToken / bdstoken（下单必需）

单作业字典格式：
    {
        "key": "chrome_win64",           # 唯一标识
        "name": "Chrome Win64 MSI",      # 显示名
        "url": "https://...",            # 源 URL
        "filename": "xxx.msi",           # 落盘文件名（预检用）
        "remote_dir": "/apps/.../win64", # 网盘子目录
    }
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
CLOUD_DL_URL = "https://pan.baidu.com/rest/2.0/services/cloud_dl"
XPAN_FILE_URL = "https://pan.baidu.com/rest/2.0/xpan/file"
CHECK_INTERVAL = 15   # 任务状态轮询间隔（秒）
CHECK_TIMEOUT = 1800  # 等待离线任务完成的最大时间（秒）


def load_env_local():
    """把 .env.local 的 KEY=VALUE 注入进程（本地测试用，不覆盖已有环境变量）。"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env.local")
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


def baidu_cookie():
    """拼 BDUSS Cookie。缺失返回 ''。"""
    load_env_local()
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


def http_head_etag(url, log_prefix="dl"):
    """HEAD 取 ETag（剥引号），失败返回 ''。"""
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=60) as resp:
            return (resp.headers.get("ETag") or "").strip().strip('"')
    except Exception as e:
        print("[{}] HEAD 失败 {}: {!r}".format(log_prefix, url, e), file=sys.stderr)
        return ""


def version_dir(remote_dir, version):
    """版本子目录 {remote_dir}/{version}/（只留安全字符，支持 v1.0.31 这类带点的 tag）。"""
    safe = "".join(c for c in version if c.isalnum() or c in "-_.") or "na"
    if safe in (".", ".."):
        safe = "na"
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


def cloud_dl_add(source_url, save_dir, log_prefix="dl"):
    """提交离线下载任务。返回 (task_id, save_path)。"""
    load_env_local()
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
    print("[{}] 任务 {} 已提交 rapid={} → {}".format(
        log_prefix, task_id, data.get("rapid_download"), data.get("save_path")),
        file=sys.stderr)
    return task_id, data.get("save_path", "")


def cloud_dl_wait(task_ids, log_prefix="dl", timeout=CHECK_TIMEOUT):
    """轮询任务直到全部完成。返回 (ok, 说明)。

    百度任务列表里消失视为完成（秒传通常立即消失）；
    status 语义：0/1=等待/下载中，2=完成，-1/4/5=失败。
    """
    # task_id 在 cloud_dl_add 里是 int，list_task 里是 str；统一成 str 才能匹配，
    # 否则 tasks.get(int) 永远 None → 首轮即误判「任务消失=完成」，非秒传源会提前返回。
    pending = {str(tid) for tid in task_ids}
    deadline = time.time() + timeout
    last_info = {}
    while pending and time.time() < deadline:
        try:
            data = baidu_get(CLOUD_DL_URL, {"method": "list_task"})
        except Exception as e:
            print("[{}] 查询任务状态失败: {!r}".format(log_prefix, e), file=sys.stderr)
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


def sync_job(job, force=False, dry=False):
    """单作业完整流程：HEAD ETag → 版本目录预检 → 缺则下单轮询。

    返回 dict：{ok, status, key, name, version_dir, task_id, save_path, message}
    status: ok / up_to_date / dry_run / error
    """
    key = job.get("key", "?")
    name = job.get("name", key)
    prefix = key  # 日志前缀用作业 key，便于队列里区分

    def result(ok, status, message, vdir="", tid=None, save_path=""):
        return {"ok": ok, "status": status, "key": key, "name": name,
                "version_dir": vdir, "task_id": tid, "save_path": save_path,
                "message": message}

    # 作业可预置 version（如 GitHub release tag）直接当版本目录名；否则 HEAD 取 ETag
    version = job.get("version")
    if version:
        vdir = version_dir(job["remote_dir"], version)
    else:
        etag = http_head_etag(job["url"], log_prefix=prefix)
        if not etag:
            return result(False, "error", "ETag 获取失败", dry and "(dry)" or "")
        vdir = version_dir(job["remote_dir"], etag)

    if dry:
        return result(True, "dry_run", "dry-run 不下单", vdir)

    if not force:
        # 预检失败不能盲目下单：网络抖动会造成 (1) 副本。重试后仍失败则报错，
        # 让下次 run 重新预检（errno=-9 是目录确实不存在，按缺失处理）。
        names = None
        last_err = None
        for attempt in range(3):
            try:
                names = xpan_list(vdir)
                break
            except Exception as e:
                last_err = e
                if "errno=-9" in str(e):
                    names = []
                    break
                if attempt < 2:
                    print("[{}] 预检 list 失败，重试 {}/2: {!r}".format(
                        prefix, attempt + 1, e), file=sys.stderr)
                    time.sleep(3)
        if names is None:
            return result(False, "error",
                          "预检 list 失败（不盲目下单，避免重复）: {!r}".format(last_err), vdir)
        if job["filename"] in names:
            return result(True, "up_to_date", "版本目录已有 {}".format(job["filename"]), vdir)

    try:
        tid, save_path = cloud_dl_add(job["url"], vdir, log_prefix=prefix)
    except Exception as e:
        return result(False, "error", "下单失败: {!r}".format(e), vdir)

    ok, why = cloud_dl_wait([tid], log_prefix=prefix)
    if not ok:
        return result(False, "error", why, vdir, tid, save_path)
    return result(True, "ok", why, vdir, tid, save_path)
