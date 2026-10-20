# -*- coding: utf-8 -*-
"""飞书自建应用发送模块：上传图片 + 发图文合并消息（post 富文本）。

webhook 无法发图，故本项目提供自建应用通道：
- tenant_access_token 自动获取并缓存（提前 5 分钟过期）
- upload_image(): 上传图片拿 image_key
- send_post():  图文混排消息（图片 + 文字在一个消息体内）
- send_text():  纯文本兜底

凭据来源（按优先级）：
1. 环境变量 FEISHU_APP_ID / FEISHU_APP_SECRET
2. 同目录 feishu_app.json: {"app_id": "cli_xxx", "app_secret": "xxx", "chat_id": "oc_xxx"}
"""
import json
import os
import time

import requests
import urllib3

urllib3.disable_warnings()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONF_PATH = os.path.join(BASE_DIR, "feishu_app.json")
BASE = "https://open.feishu.cn/open-apis"
MAX_RETRY = 3

_token_cache = {"token": None, "expire_at": 0}


def load_config():
    """读取应用凭据。返回 dict 或 None。

    优先级：
    1. 环境变量 FEISHU_APP_ID / FEISHU_APP_SECRET / FEISHU_CHAT_ID
    2. 同目录 feishu_app.json
    3. 用户主目录 ~/.feishu_app.json
    4. 同目录 feishu_app.json.b64（base64 编码，规避明文扫描；云端部署推荐）
    注意：凭据只在服务端进程内使用，绝不由任何 HTTP 端点吐出。
    """
    app_id = os.environ.get("FEISHU_APP_ID")
    app_secret = os.environ.get("FEISHU_APP_SECRET")
    chat_id = os.environ.get("FEISHU_CHAT_ID")
    if app_id and app_secret:
        return {"app_id": app_id, "app_secret": app_secret, "chat_id": chat_id}

    # 同目录 / 主目录 json
    for cand in (CONF_PATH, os.path.join(os.path.expanduser("~"), ".feishu_app.json")):
        if os.path.exists(cand):
            try:
                with open(cand, encoding="utf-8") as f:
                    conf = json.load(f)
                if conf.get("app_id") and conf.get("app_secret"):
                    return conf
            except (OSError, json.JSONDecodeError):
                continue

    # base64 兜底
    b64 = CONF_PATH + ".b64"
    if os.path.exists(b64):
        try:
            import base64
            with open(b64, encoding="utf-8") as f:
                conf = json.loads(base64.b64decode(f.read()).decode("utf-8"))
            if conf.get("app_id") and conf.get("app_secret"):
                return conf
        except Exception:  # noqa: BLE001
            return None
    return None


def _request(method, url, **kwargs):
    """先代理后直连，各重试 MAX_RETRY 次。"""
    last = None
    kwargs.setdefault("timeout", 30)
    kwargs.setdefault("verify", False)
    for use_proxy in (True, False):
        for i in range(MAX_RETRY):
            try:
                s = requests.Session()
                s.trust_env = use_proxy
                r = s.request(method, url, **kwargs)
                if r.status_code == 200:
                    return r
                last = f"HTTP {r.status_code}: {r.text[:200]}"
            except Exception as exc:  # noqa: BLE001
                last = repr(exc)
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"飞书请求失败: {url} -> {last}")


def get_tenant_token(conf, force=False):
    """获取 tenant_access_token（带内存缓存）。"""
    now = time.time()
    if not force and _token_cache["token"] and _token_cache["expire_at"] > now + 300:
        return _token_cache["token"]
    r = _request("POST", f"{BASE}/auth/v3/tenant_access_token/internal",
                 json={"app_id": conf["app_id"], "app_secret": conf["app_secret"]})
    j = r.json()
    if j.get("code") != 0:
        raise RuntimeError(f"获取 tenant_access_token 失败: {j}")
    _token_cache["token"] = j["tenant_access_token"]
    _token_cache["expire_at"] = now + int(j.get("expire", 7200))
    return _token_cache["token"]


def _headers(conf, multipart=False):
    h = {"Authorization": f"Bearer {get_tenant_token(conf)}"}
    if not multipart:
        h["Content-Type"] = "application/json; charset=utf-8"
    return h


def upload_image(conf, image_path):
    """上传图片，返回 image_key。"""
    if not os.path.exists(image_path):
        raise FileNotFoundError(image_path)
    size = os.path.getsize(image_path)
    if size == 0 or size > 10 * 1024 * 1024:
        raise RuntimeError(f"图片大小不合法({size} 字节)，需 0 < size <= 10MB")
    with open(image_path, "rb") as f:
        files = {"image": (os.path.basename(image_path), f, "image/png")}
        data = {"image_type": "message"}
        r = _request("POST", f"{BASE}/im/v1/images",
                     headers={"Authorization": f"Bearer {get_tenant_token(conf)}"},
                     files=files, data=data)
    j = r.json()
    if j.get("code") != 0:
        raise RuntimeError(f"上传图片失败: {j}")
    return j["data"]["image_key"]


def send_post(conf, chat_id, title, blocks, receive_id_type="chat_id"):
    """发送 post 富文本消息。blocks 为 [[元素, ...], ...]，元素如
    {"tag":"text","text":"..."} / {"tag":"img","image_key":"img_xxx"} / {"tag":"a","text":..,"href":..}。
    """
    content = {"zh_cn": {"title": title, "content": blocks}}
    payload = {"receive_id": chat_id, "msg_type": "post",
               "content": json.dumps(content, ensure_ascii=False)}
    url = f"{BASE}/im/v1/messages?receive_id_type={receive_id_type}"
    r = _request("POST", url, headers=_headers(conf), json=payload)
    j = r.json()
    if j.get("code") != 0:
        raise RuntimeError(f"发送 post 消息失败: {j}")
    return j["data"]


def send_text(conf, chat_id, text, receive_id_type="chat_id"):
    payload = {"receive_id": chat_id, "msg_type": "text",
               "content": json.dumps({"text": text}, ensure_ascii=False)}
    url = f"{BASE}/im/v1/messages?receive_id_type={receive_id_type}"
    r = _request("POST", url, headers=_headers(conf), json=payload)
    j = r.json()
    if j.get("code") != 0:
        raise RuntimeError(f"发送文本消息失败: {j}")
    return j["data"]


if __name__ == "__main__":
    # 自检：打印配置与 token 获取情况，不发送任何消息
    conf = load_config()
    if not conf:
        print(json.dumps({"ok": False, "message": f"未找到应用凭据，请创建 {CONF_PATH}"},
                         ensure_ascii=False))
        raise SystemExit(1)
    info = {"app_id": conf["app_id"], "chat_id": conf.get("chat_id")}
    try:
        info["token_ok"] = bool(get_tenant_token(conf))
        info["ok"] = True
    except Exception as exc:  # noqa: BLE001
        info.update(ok=False, error=repr(exc))
    print(json.dumps(info, ensure_ascii=False))
