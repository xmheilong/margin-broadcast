#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""迅雷云盘离线下载通用库（与 baidu_offline.py 并列）。

职责（无业务知识，可用于任何"源 URL → 网盘"的下载任务）：
    - 网页端凭据鉴权（Authorization + X-Captcha-Token + 设备头）
    - HEAD 取源 URL 的 ETag 作为版本标识
    - ETag 版本目录隔离：{remote_dir}/{etag}/，不同版本物理隔离，永不产生 (1)/(2)
    - 沿路径逐级 mkdir → 得到末级目录 ID（迅雷用目录 ID 而非路径下单）
    - 提交 URL 离线任务（UPLOAD_TYPE_URL）+ 轮询 tasks?type=offline 判 phase
    - sync_job(job, force, dry)：单作业完整流程，返回结果 dict

接口契约来自 OpenList drivers/thunder（api-pan.xunlei.com/drive/v1）：
    POST /files            {"kind":"drive#file","name":...,"parent_id":...,
                            "upload_type":"UPLOAD_TYPE_URL","space":...,
                            "url":{"url":source_url}}
    GET  /files            ?parent_id=...&filters=...  （列目录）
    POST /files            {"kind":"drive#folder","name":...,"parent_id":...,"space":...}
    GET  /tasks            ?type=offline&limit=10000&page_token=...&space=...
    PATCH /files/{id}/trash           （移入回收站，可恢复）
    phase: PHASE_TYPE_PENDING/RUNNING/COMPLETE/ERROR

环境变量（GitHub Secrets 注入 / 本地 .env.local）：
    XUNLEI_REFRESH_TOKEN  推荐：链头 refresh_token（a1. 开头，从 Windows 迅雷
                          进程内存提取），自动换 access_token，长期首选
    XUNLEI_ACCESS_TOKEN   可选：现成 Bearer token（有 refresh_token 时可省略）
    XUNLEI_USER_ID        必需：user_id（Android 体系 captcha 签名需要）
    XUNLEI_DEVICE_ID      可选：默认用 Android 常量 c24ecadc44c643637d127fb847dbe36d
    XUNLEI_COOKIE         可选：网页 Cookie（Android 申请 captcha 不需要）
    XUNLEI_SPACE          可选：网盘 space（个人云通常留空）

实测结论（2026-11-29，详见 xunlei-notes/）：
    - refresh 不带 client_secret（带了 invalid_grant）
    - 链头刷新一次即被服务端标记（再刷报 `has been refresh at ...`），
      仅有一个短宽限窗口内可重试；**每次刷新后必须回写响应里的新链头**。
      本模块在 refresh_access_token 内原子回写 .env.local（有文件时）并同步
      更新进程环境变量；CI 由 broadcast.yml 在刷新后把新链头写回 GitHub
      Secret XUNLEI_REFRESH_TOKEN，下次 run 自动接力，不依赖本地机器
    - captcha 必须用 Android 体系（网页版签名是服务端动态下发混淆算法，不可本地复现）
    - captcha 与网盘 API 的 client_id / device_id 必须同一套

单作业字典格式（与 baidu_offline.sync_job 完全兼容）：
    {
        "key": "chrome_win64",
        "name": "Chrome Win64 MSI",
        "url": "https://...",
        "filename": "xxx.msi",
        "remote_dir": "/apps/.../win64",
        "driver": "xunlei",             # 可选，download_queue 按此分发
    }
"""
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API_URL = "https://api-pan.xunlei.com/drive/v1"
FILE_API_URL = API_URL + "/files"
TASK_API_URL = API_URL + "/tasks"
XLUSER_API_URL = "https://xluser-ssl.xunlei.com/v1"

# Android 客户端体系（2026-11-29 实测：网页版 captcha 签名是服务端动态下发
# 的混淆算法，无法本地复现；Android 这套的 10 轮 MD5 签名可稳定申请 captcha）
CLIENT_ID = "Xp6vsxz_7IYVw2BB"
CLIENT_VERSION = "8.31.0.9726"
PACKAGE_NAME = "com.xunlei.downloadprovider"
DEFAULT_DEVICE_ID = "c24ecadc44c643637d127fb847dbe36d"
REFERER = "https://pan.xunlei.com/"
DEFAULT_UA = ("ANDROID-com.xunlei.downloadprovider/8.31.0.9726 netWorkType/5G "
              "appid/40 deviceName/margin-broadcast deviceModel/margin-broadcast "
              "OSVersion/12 protocolVersion/301 platformVersion/10 sdkVersion/512000 "
              "Oauth2Client/0.9 (Linux 4_14_186-perf-gddfs8vbb238b) (JAVA 0)")

FOLDER = "drive#folder"
FILE = "drive#file"
UPLOAD_TYPE_URL = "UPLOAD_TYPE_URL"

CHECK_INTERVAL = 15
CHECK_TIMEOUT = 1800

# 这些错误码表示 token 过期，需 refresh_token 续票后重试（OpenList 同款）
TOKEN_EXPIRED_CODES = (4122, 4121, 10, 16)

# captcha_token 申请所需的签名算法（OpenList ThunderExpert 默认值）
CAPTCHA_ALGORITHMS = (
    "9uJNVj/wLmdwKrJaVj/omlQ,Oz64Lp0GigmChHMf/6TNfxx7O9PyopcczMsnf,"
    "Eb+L7Ce+Ej48u,jKY0,ASr0zCl6v8W4aidjPK5KHd1Lq3t+vBFf41dqv5+fnOd,"
    "wQlozdg6r1qxh0eRmt3QgNXOvSZO6q/GXK,gmirk+ciAvIgA/cxUUCema47jr/YToixTT+Q6O,"
    "5IiCoM9B1/788ntB,P07JH0h6qoM6TSUAK2aL9T5s2QBVeY9JWvalf,+oK0AN"
).split(",")


def load_env_local():
    """把 .env.local 的 KEY=VALUE 注入进程（仅本项目用，不覆盖已有值）。"""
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


def persist_refresh_token(new_rt, path=None):
    """把新链头原子回写 .env.local，保留其它行、注释与原有换行风格。

    链头是轮换式的：refresh 一次后旧链头即被服务端标记，必须立刻落盘，
    否则下次运行报 `has been refresh at ...`。文件不存在时返回 False（仅更新
    进程内存）；CI 会预建空 .env.local，让新链头落盘后由 workflow 读回并
    写回 GitHub Secret，实现跨 run 自接力。
    """
    path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env.local")
    if not new_rt or not os.path.isfile(path):
        return False
    with open(path, "r", encoding="utf-8", newline="") as f:
        raw = f.read()
    eol = "\r\n" if "\r\n" in raw else "\n"
    lines = raw.splitlines()
    replaced = False
    out = []
    for line in lines:
        s = line.strip()
        if s.startswith("XUNLEI_REFRESH_TOKEN=") and not s.startswith("#"):
            out.append("XUNLEI_REFRESH_TOKEN=" + new_rt)
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append("XUNLEI_REFRESH_TOKEN=" + new_rt)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(eol.join(out) + eol)
    os.replace(tmp, path)
    return True


def acquire_captcha_token(uid, device, ua, action="GET:/drive/v1/files", timeout=30):
    """用 Android 体系 10 轮 MD5 签名申请 captcha_token（2026-11-28 实测可行）。

    captcha_token 与 action 绑定，不同 method/path 需要各自的 token；
    且必须与网盘 API 用同一套 client_id / device_id，否则报 client_id not match。
    """
    cookie = os.environ.get("XUNLEI_COOKIE", "")
    ts = str(int(time.time() * 1000))
    str_to_hash = CLIENT_ID + CLIENT_VERSION + PACKAGE_NAME + device + ts
    for algorithm in CAPTCHA_ALGORITHMS:
        str_to_hash = hashlib.md5((str_to_hash + algorithm).encode("utf-8")).hexdigest()
    body = {
        "action": action.lower(),
        "captcha_token": "",
        "client_id": CLIENT_ID,
        "device_id": device,
        "meta": {"client_version": CLIENT_VERSION, "package_name": PACKAGE_NAME,
                 "user_id": uid, "timestamp": ts, "captcha_sign": "1." + str_to_hash},
        "redirect_uri": "xlaccsdk01://xunlei.com/callback?state=harbor",
    }
    headers = {"Content-Type": "application/json", "User-Agent": ua}
    if cookie:
        headers["Cookie"] = cookie
    req = urllib.request.Request(
        XLUSER_API_URL + "/shield/captcha/init",
        data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = _check(json.loads(resp.read().decode("utf-8")))
    token = data.get("captcha_token", "")
    if not token:
        raise RuntimeError("captcha/init 未返回 captcha_token: {}".format(str(data)[:200]))
    return token


def _session():
    """拼鉴权会话。

    两种起步方式，任选其一（refresh_token 更长期）：
        - XUNLEI_ACCESS_TOKEN：现成 Bearer token
        - XUNLEI_REFRESH_TOKEN：链头 refresh_token，自动刷新出 access_token
    captcha_token 无需配置：按 action 用 Android 10 轮 MD5 自动申请。
    """
    load_env_local()
    uid = os.environ.get("XUNLEI_USER_ID", "")
    refresh = os.environ.get("XUNLEI_REFRESH_TOKEN", "")
    token = os.environ.get("XUNLEI_ACCESS_TOKEN", "")
    # 空字符串 Secret 会让环境变量存在但为空，必须回退默认值（否则 captcha 签名 400）
    device = os.environ.get("XUNLEI_DEVICE_ID") or DEFAULT_DEVICE_ID
    ua = os.environ.get("XUNLEI_USER_AGENT", DEFAULT_UA)
    if not token:
        if not refresh:
            raise RuntimeError("迅雷凭据缺失: XUNLEI_ACCESS_TOKEN 与 XUNLEI_REFRESH_TOKEN 至少给一个")
        if not uid:
            uid = os.environ.get("XUNLEI_USER_ID", "")
        token = refresh_access_token(refresh, device, ua)
    if not token.lower().startswith("bearer "):
        token = "Bearer " + token
    if not uid:
        uid = os.environ.get("XUNLEI_USER_ID", "")
    if not uid:
        raise RuntimeError("迅雷凭据缺失: XUNLEI_USER_ID（captcha 签名需要）")
    return {
        "token": token,
        "uid": uid,
        "refresh": os.environ.get("XUNLEI_REFRESH_TOKEN", ""),
        "device": device,
        "space": os.environ.get("XUNLEI_SPACE", ""),
        "ua": ua,
        "captcha_cache": {},
    }


def _headers(sess):
    return {
        "User-Agent": sess["ua"],
        "Accept": "application/json;charset=UTF-8",
        "Content-Type": "application/json",
        "Authorization": sess["token"],
        "Referer": REFERER,
        "x-device-id": sess["device"],
        "x-client-id": CLIENT_ID,
        "x-client-version": CLIENT_VERSION,
    }


def _check(data):
    """迅雷响应：error_code/error/error_description 任一非空即失败。"""
    code = data.get("error_code", 0) or 0
    msg = data.get("error") or data.get("error_description") or ""
    if code or msg:
        err = RuntimeError("迅雷 API error_code={} msg={}".format(code, msg))
        err.code = int(code)
        raise err
    return data


def _captcha_for(method, url, sess):
    """按 method:path 取 captcha_token：优先用浏览器抓取的现成 token，
    失效时再用 cookie + 动态盐签名自动申请。"""
    path = urllib.parse.urlparse(url).path
    action = "{}:{}".format(method, path)
    cache = sess.setdefault("captcha_cache", {})
    if action not in cache:
        preset = os.environ.get("XUNLEI_CAPTCHA_TOKEN", "")
        if preset:
            cache[action] = preset
            print("[xunlei] 使用预设 captcha_token: {}".format(action), file=sys.stderr)
        else:
            cache[action] = acquire_captcha_token(
                sess["uid"], sess["device"], sess["ua"], action=action)
            print("[xunlei] captcha_token 已自动申请: {}".format(action), file=sys.stderr)
    return cache[action]


def _request(method, url, sess, params=None, body=None, timeout=60, _retry=True):
    """统一请求：带鉴权头；captcha/token 失效时自动续期重试。"""
    qs = dict(params or {})
    qs.setdefault("space", sess["space"])
    full = url + ("?" + urllib.parse.urlencode(qs) if qs else "")
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = _headers(sess)
    headers["X-Captcha-Token"] = _captcha_for(method, url, sess)
    req = urllib.request.Request(full, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        if not raw.strip():
            return {}
        return _check(json.loads(raw))
    except RuntimeError as e:
        code = getattr(e, "code", None)
        if code == 9 and _retry:
            sess["captcha_cache"].pop("{}:{}".format(method, urllib.parse.urlparse(url).path), None)
            os.environ.pop("XUNLEI_CAPTCHA_TOKEN", None)  # 预设失效，强制走自动申请
            return _request(method, url, sess, params, body, timeout, _retry=False)
        if code in TOKEN_EXPIRED_CODES and _retry and sess["refresh"]:
            refresh_token(sess)
            return _request(method, url, sess, params, body, timeout, _retry=False)
        raise
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except ValueError:
            raise RuntimeError("迅雷 HTTP {}: {}".format(e.code, raw[:200]))
        code = parsed.get("error_code", 0) or 0
        if code == 9 and _retry:
            sess["captcha_cache"].pop("{}:{}".format(method, urllib.parse.urlparse(url).path), None)
            os.environ.pop("XUNLEI_CAPTCHA_TOKEN", None)  # 预设失效，强制走自动申请
            return _request(method, url, sess, params, body, timeout, _retry=False)
        if code in TOKEN_EXPIRED_CODES and _retry and sess["refresh"]:
            refresh_token(sess)
            return _request(method, url, sess, params, body, timeout, _retry=False)
        _check(parsed)
        raise RuntimeError("迅雷 HTTP {}: {}".format(e.code, raw[:200]))


def refresh_access_token(refresh, device, ua, timeout=60, persist=True):
    """用链头 refresh_token 换 access_token，并立即回写新链头。

    实测（2026-11-29）：必须不带 client_secret（带了返回 invalid_grant）。
    链头刷新一次即被服务端标记，仅短宽限窗口内可重试；拿到响应里的新
    refresh_token 后必须落盘（.env.local）+ 更新进程环境变量，否则下次
    运行必报 `has been refresh at ...`。CI 预建空 .env.local，使新链头落盘后
    由 workflow 读回并写回 GitHub Secret。
    """
    body = {"grant_type": "refresh_token", "client_id": CLIENT_ID, "refresh_token": refresh}
    req = urllib.request.Request(
        XLUSER_API_URL + "/auth/token",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": ua,
                 "x-device-id": device, "x-client-id": CLIENT_ID},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = _check(json.loads(resp.read().decode("utf-8")))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        if "invalid_grant" in raw or "refresh" in raw.lower():
            raise RuntimeError(
                "refresh_token 已失效（改密码、服务端吊销或长期未使用）。"
                "需在 Windows 侧重新引导：python xunlei_session_token.py，"
                "把新链头写入 GitHub Secret XUNLEI_REFRESH_TOKEN。"
                "服务端: {}".format(raw[:160]))
        raise

    new_rt = data.get("refresh_token") or ""
    if persist and new_rt and new_rt != refresh:
        os.environ["XUNLEI_REFRESH_TOKEN"] = new_rt
        if persist_refresh_token(new_rt):
            print("[xunlei] 新链头已回写 .env.local", file=sys.stderr)
    return "{} {}".format(data.get("token_type") or "Bearer", data["access_token"])


def refresh_token(sess):
    """就地用链头 refresh_token 刷新 access_token（链头同步更新）。"""
    sess["token"] = refresh_access_token(sess["refresh"], sess["device"], sess["ua"])
    sess["refresh"] = os.environ.get("XUNLEI_REFRESH_TOKEN", sess["refresh"])
    print("[xunlei] access_token 已续票", file=sys.stderr)
    return sess


def http_head_etag(url, log_prefix="xunlei"):
    """HEAD 取 ETag（剥引号），失败返回 ''。"""
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": DEFAULT_UA})
        with urllib.request.urlopen(req, timeout=60) as resp:
            return (resp.headers.get("ETag") or "").strip().strip('"')
    except Exception as e:
        print("[{}] HEAD 失败 {}: {!r}".format(log_prefix, url, e), file=sys.stderr)
        return ""


def version_dir(remote_dir, version):
    """版本子目录 {remote_dir}/{version}/（与百度同规则，支持带点的 tag）。"""
    safe = "".join(c for c in version if c.isalnum() or c in "-_.") or "na"
    if safe in (".", ".."):
        safe = "na"
    return "{}/{}".format(remote_dir.rstrip("/"), safe)


def list_dir(dir_id, sess, timeout=60):
    """列目录，返回 [{name, id, kind}]。dir_id='' 表示根目录。"""
    params = {
        "__type": "drive", "refresh": "true", "__sync": "true",
        "parent_id": dir_id, "page_token": "", "with_audit": "true",
        "limit": "100",
        "filters": json.dumps({"phase": {"eq": "PHASE_TYPE_COMPLETE"},
                               "trashed": {"eq": False}}, separators=(",", ":")),
    }
    out = []
    token = ""
    while True:
        params["page_token"] = token
        data = _request("GET", FILE_API_URL, sess, params=params, timeout=timeout)
        for f in (data.get("files") or []):
            out.append({"name": f.get("name"), "id": f.get("id"), "kind": f.get("kind")})
        token = data.get("next_page_token") or ""
        if not token:
            break
    return out


def mkdir(parent_id, name, sess, timeout=60):
    """创建目录并返回新目录 ID；同名已存在时返回其 ID。"""
    for f in list_dir(parent_id, sess, timeout):
        if f["name"] == name and f["kind"] == FOLDER:
            return f["id"]
    data = _request("POST", FILE_API_URL, sess, body={
        "kind": FOLDER, "name": name, "parent_id": parent_id,
    }, timeout=timeout)
    return data.get("id") or (data.get("file") or {}).get("id") or ""


def ensure_remote_dir(remote_path, sess, timeout=60):
    """沿 '/a/b/c' 逐级创建目录，返回末级目录 ID。"""
    parts = [p for p in remote_path.split("/") if p]
    parent = ""
    for part in parts:
        parent = mkdir(parent, part, sess, timeout)
        if not parent:
            raise RuntimeError("无法创建/定位目录: {}".format(part))
    return parent


def find_remote_dir(remote_path, sess, timeout=60):
    """沿 '/a/b/c' 逐级查目录 ID；任一级不存在返回 ''。"""
    parent = ""
    for part in [p for p in remote_path.split("/") if p]:
        found = ""
        for f in list_dir(parent, sess, timeout):
            if f["name"] == part and f["kind"] == FOLDER:
                found = f["id"]
                break
        if not found:
            return ""
        parent = found
    return parent


def trash_remote_dir(remote_path, sess, timeout=60):
    """把远端目录移入回收站（可恢复）；目录不存在返回 False。"""
    dir_id = find_remote_dir(remote_path, sess, timeout)
    if not dir_id:
        return False
    _request("PATCH", "{}/{}/trash".format(FILE_API_URL, dir_id), sess,
             body={}, timeout=timeout)
    return True


def offline_add(source_url, parent_id, filename, sess, timeout=60):
    """提交 URL 离线下载任务，返回 task dict。"""
    data = _request("POST", FILE_API_URL, sess, body={
        "kind": FILE,
        "name": filename,
        "parent_id": parent_id,
        "upload_type": UPLOAD_TYPE_URL,
        "url": {"url": source_url},
    }, timeout=timeout)
    task = data.get("task") or {}
    if not task.get("id"):
        raise RuntimeError("离线任务下单未返回 task.id: {}".format(str(data)[:300]))
    print("[xunlei] 任务 {} 已提交 → {}".format(task["id"], filename), file=sys.stderr)
    return task


def _poll_offline(task_ids, sess, timeout=CHECK_TIMEOUT, log_prefix="xunlei"):
    """轮询一批离线任务直到全部完成/失败/超时。

    一批任务共用一轮 `tasks?type=offline` 查询（而不是每个任务各轮询一轮）。
    返回 (ok, 说明, {task_id: 最后状态})。
    """
    pending = {str(t) for t in task_ids}
    deadline = time.time() + timeout
    last = {}
    while pending and time.time() < deadline:
        try:
            data = _request("GET", TASK_API_URL, sess, params={
                "type": "offline", "limit": "10000", "page_token": "",
            }, timeout=60)
        except Exception as e:
            print("[{}] 查询任务失败: {!r}".format(log_prefix, e), file=sys.stderr)
            time.sleep(CHECK_INTERVAL)
            continue
        tasks = {str(t.get("id")): t for t in (data.get("tasks") or [])}
        for tid in list(pending):
            t = tasks.get(tid)
            if not t:
                continue
            phase = t.get("phase")
            last[tid] = {"phase": phase, "progress": t.get("progress"),
                         "message": t.get("message"), "file_name": t.get("file_name")}
            if phase == "PHASE_TYPE_COMPLETE":
                pending.discard(tid)
            elif phase == "PHASE_TYPE_ERROR":
                return False, "任务 {} 失败: {}".format(tid, last[tid]), last
        if pending:
            time.sleep(CHECK_INTERVAL)
    if pending:
        return False, "任务超时未完成: {} 最后状态 {}".format(sorted(pending), last), last
    return True, "全部 {} 个离线任务完成".format(len(task_ids)), last


def offline_wait(task_ids, sess, timeout=CHECK_TIMEOUT, log_prefix="xunlei"):
    """单批任务的兼容包装：返回 (ok, 说明)。"""
    ok, why, _ = _poll_offline(task_ids, sess, timeout, log_prefix)
    return ok, why


def _result(job, ok, status, message, vdir="", tid=None, save_path=""):
    """统一单作业结果结构（与 baidu_offline.sync_job 一致）。"""
    return {"ok": ok, "status": status, "key": job.get("key", "?"),
            "name": job.get("name", job.get("key", "?")),
            "version_dir": vdir, "task_id": tid, "save_path": save_path,
            "message": message}


def _version_dir_for_job(job, log_prefix):
    """返回 (vdir, error)；预置 version（release tag）优先，否则 HEAD 取 ETag。"""
    version = job.get("version")
    if version:
        return version_dir(job["remote_dir"], version), None
    etag = http_head_etag(job["url"], log_prefix=log_prefix)
    if not etag:
        return "", "ETag 获取失败"
    return version_dir(job["remote_dir"], etag), None


def _already_exists(job, parent_id, sess, log_prefix):
    """同名预检，返回 (exists, error)。list 失败重试，仍失败则报错、不盲目下单。"""
    name = job["filename"]
    last_err = None
    for attempt in range(3):
        try:
            names = [f["name"] for f in list_dir(parent_id, sess)]
            return name in names, None
        except Exception as e:
            last_err = e
            if attempt < 2:
                print("[{}] 预检 list 失败，重试 {}/2: {!r}".format(
                    log_prefix, attempt + 1, e), file=sys.stderr)
                time.sleep(3)
    return False, "预检 list 失败（不盲目下单，避免重复）: {!r}".format(last_err)


def sync_job(job, force=False, dry=False):
    """单作业完整流程：HEAD ETag → 版本目录预检 → 缺则下单轮询。

    返回 dict 与 baidu_offline.sync_job 同结构：
    {ok, status, key, name, version_dir, task_id, save_path, message}
    status: ok / up_to_date / dry_run / error
    """
    prefix = job.get("key", "?")
    vdir, err = _version_dir_for_job(job, prefix)
    if err:
        return _result(job, False, "error", err)
    if dry:
        return _result(job, True, "dry_run", "dry-run 不下单", vdir)

    try:
        sess = _session()
        parent_id = ensure_remote_dir(vdir, sess)
    except Exception as e:
        return _result(job, False, "error", "目录准备失败: {!r}".format(e), vdir)

    if not force:
        exists, err = _already_exists(job, parent_id, sess, prefix)
        if err:
            return _result(job, False, "error", err, vdir)
        if exists:
            return _result(job, True, "up_to_date",
                           "版本目录已有 {}".format(job["filename"]), vdir)

    try:
        task = offline_add(job["url"], parent_id, job["filename"], sess)
    except Exception as e:
        return _result(job, False, "error", "下单失败: {!r}".format(e), vdir)

    tid = task.get("id")
    ok, why = offline_wait([tid], sess, log_prefix=prefix)
    if not ok:
        return _result(job, False, "error", why, vdir, tid)
    return _result(job, True, "ok", why, vdir, tid, vdir)


def sync_jobs(jobs, force=False, dry=False):
    """批量作业：先全部预检+下单，再一轮轮询，云添加并行进行。

    单个 sync_job 是「下单 → 等该文件下载完 → 再下一个」，N 个作业串行 N 次。
    这里拆成两段：阶段 1 在一个共享会话里把缺文件的作业全部下单（每次只有几个
    HTTP 请求，秒级）；阶段 2 用一轮 `tasks?type=offline` 查询同时轮询所有任务。
    下载由迅雷服务器完成，Runner 不下行不上传，所以并行只受账号额度限制。

    必须共享同一个 sess：refresh_token 是轮换式单次的，多线程各自 _session()
    会互相踢掉链头。这里全程单线程，只在等待阶段「同时」等 N 个任务。
    """
    results = [None] * len(jobs)
    pending = []  # (idx, job, task_id, vdir, prefix)
    sess = None

    # 阶段 1：预检 + 下单（串行但只有 API 请求；重复触发仍按同名去重跳过）
    for idx, job in enumerate(jobs):
        prefix = job.get("key", "?")
        vdir, err = _version_dir_for_job(job, prefix)
        if err:
            results[idx] = _result(job, False, "error", err)
            continue
        if dry:
            results[idx] = _result(job, True, "dry_run", "dry-run 不下单", vdir)
            continue
        try:
            if sess is None:
                sess = _session()
            parent_id = ensure_remote_dir(vdir, sess)
        except Exception as e:
            results[idx] = _result(job, False, "error",
                                   "目录准备失败: {!r}".format(e), vdir)
            continue
        if not force:
            exists, err = _already_exists(job, parent_id, sess, prefix)
            if err:
                results[idx] = _result(job, False, "error", err, vdir)
                continue
            if exists:
                results[idx] = _result(job, True, "up_to_date",
                                       "版本目录已有 {}".format(job["filename"]), vdir)
                continue
        try:
            task = offline_add(job["url"], parent_id, job["filename"], sess)
        except Exception as e:
            results[idx] = _result(job, False, "error",
                                   "下单失败: {!r}".format(e), vdir)
            continue
        pending.append((idx, job, task.get("id"), vdir, prefix))

    # 阶段 2：统一轮询所有已提交任务（下载在迅雷侧并行进行）
    if pending:
        ok, why, statuses = _poll_offline(
            [tid for _, _, tid, _, _ in pending], sess, log_prefix="xunlei-batch")
        for idx, job, tid, vdir, prefix in pending:
            if ok:
                results[idx] = _result(job, True, "ok", why, vdir, tid, vdir)
            else:
                st = statuses.get(str(tid), {})
                results[idx] = _result(
                    job, False, "error",
                    "任务 {} 未完成: {}（最后状态 {}）".format(tid, why, st),
                    vdir, tid)
    return results


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="迅雷云盘离线下载（清单驱动，单作业调试）")
    ap.add_argument("--url", required=True, help="源 URL")
    ap.add_argument("--filename", required=True, help="落盘文件名")
    ap.add_argument("--remote-dir", required=True, help="远端目录路径")
    ap.add_argument("--key", default="xunlei_test")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="只打印版本目录，不需要凭据")
    args = ap.parse_args()
    job = {"key": args.key, "name": args.key, "url": args.url,
           "filename": args.filename, "remote_dir": args.remote_dir}
    res = sync_job(job, force=args.force, dry=args.dry_run)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    sys.exit(0 if res["ok"] else 1)
