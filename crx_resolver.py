#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Chrome 插件 CRX 直链解析（海外 Runner 用）。

chromeId → clients2.google.com/service/update2/crx → 302 Location = 最终 CRX 直链。
本机不可达 google，真实解析只在 GitHub Actions Runner 上跑；解析出的直链
供百度/迅雷离线服务端直接拉取（不经 Runner 下载）。

用法：
    python crx_resolver.py <chromeId> [--prodversion 131.0.0.0]
    python crx_resolver.py --url 'https://example.com/redirect'
"""
import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request

UPDATE_URL = "https://clients2.google.com/service/update2/crx"
UA = "Mozilla/5.0 (compatible; margin-broadcast/1.0)"
DEFAULT_PRODVERSION = "131.0.0.0"


def build_crx_url(chrome_id, prodversion=DEFAULT_PRODVERSION):
    """构造 update2/crx 请求 URL。

    x=id=<chromeId>&uc 会被 urlencode 成 id%3D<id>%26uc，这是 Google 要求的格式。
    """
    if not chrome_id or not str(chrome_id).strip():
        raise ValueError("chromeId 不能为空")
    return UPDATE_URL + "?" + urllib.parse.urlencode({
        "response": "redirect",
        "prodversion": prodversion,
        "acceptformat": "crx2,crx3",
        "x": "id={}&uc".format(str(chrome_id).strip()),
    })


def resolve_crx_url(url, timeout=30):
    """只取一次 302 Location，不下载文件体。

    返回 (location, error)：成功 location 非空、error 为空；失败反之。
    与 download_queue.resolve_asset_url 的 NoRedirect 手法一致。
    """
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def __init__(self):
            self.location = None

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            self.location = newurl
            return None  # 不跟随，只记录 Location

    nr = _NoRedirect()
    opener = urllib.request.build_opener(nr)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Range": "bytes=0-0"})
    try:
        opener.open(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        # 302 被 NoRedirect 拦下后以 HTTPError 抛出；Location 优先取回调记录的，
        # 兜底从响应头取（不同 urllib 版本行为可能不同）
        if not nr.location and exc.headers:
            nr.location = exc.headers.get("Location")
    except Exception as exc:  # noqa: BLE001
        return "", repr(exc)
    return nr.location or "", ""


def resolve_chrome_id(chrome_id, prodversion=DEFAULT_PRODVERSION, timeout=30):
    """一步到位：chromeId → 最终 CRX 直链。返回 dict。"""
    try:
        url = build_crx_url(chrome_id, prodversion)
    except ValueError as exc:
        return {"ok": False, "chromeId": chrome_id, "error": str(exc)}
    location, err = resolve_crx_url(url, timeout=timeout)
    if not location:
        return {"ok": False, "chromeId": chrome_id, "resolve_url": url,
                "error": err or "未取得 302 Location"}
    return {"ok": True, "chromeId": chrome_id, "resolve_url": url,
            "crx_url": location, "filename": location.rsplit("/", 1)[-1].split("?")[0]}


def main(argv=None):
    ap = argparse.ArgumentParser(description="chromeId → CRX 最终直链")
    ap.add_argument("chrome_id", nargs="?", help="Chrome 扩展 ID（32 位小写字母）")
    ap.add_argument("--prodversion", default=DEFAULT_PRODVERSION, help="Chrome 版本号")
    ap.add_argument("--url", help="直接解析给定 URL 的 302（本地测试用）")
    ap.add_argument("--timeout", type=int, default=30)
    args = ap.parse_args(argv)

    if args.url:
        location, err = resolve_crx_url(args.url, timeout=args.timeout)
        out = {"ok": bool(location), "input_url": args.url,
               "crx_url": location, "error": err}
    else:
        if not args.chrome_id:
            ap.error("需要 chromeId 或 --url")
        out = resolve_chrome_id(args.chrome_id, args.prodversion, args.timeout)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
