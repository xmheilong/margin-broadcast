#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CRX 直链离线下载实验（海外 Runner 用）。

chromeId → 解析 CRX 最终直链 → 交给百度/迅雷离线服务端拉取。
验证 googleusercontent.com 直链能否被网盘离线服务器识别并落盘。

关键点：用解析出的 filename 去 .crx 作 version，跳过 HEAD ETag
（googleusercontent 的 ETag 不稳定，且直链文件名已含准确版本号）。

用法：
    python crx_download_test.py --driver baidu <chromeId>
    python crx_download_test.py --driver xunlei <chromeId> --remote-dir /apps/文件上传/crx-test
    python crx_download_test.py --driver baidu --crx-url <url> --filename <name> --dry-run
"""
import argparse
import json
import os
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

DEFAULT_REMOTE_DIR = "/apps/文件上传/crx-test"


def build_job(chrome_id, crx_url, filename, remote_dir):
    """构造与 download_queue 同格式的作业 dict。"""
    version = filename[:-4] if filename.lower().endswith(".crx") else filename
    return {
        "key": "crx_test_{}".format(chrome_id or "manual"),
        "name": "CRX 实验 {}".format(filename),
        "url": crx_url,
        "filename": filename,
        "remote_dir": remote_dir,
        "version": version,
    }


def run(driver, chrome_id="", crx_url="", filename="", remote_dir=DEFAULT_REMOTE_DIR,
        dry=False, force=False, timeout=1800):
    """解析 → 下单 → 返回结果 dict。不抛异常（模块内已捕获为 ok=False）。"""
    import crx_resolver

    if not crx_url:
        r = crx_resolver.resolve_chrome_id(chrome_id)
        if not r.get("ok"):
            return {"ok": False, "stage": "resolve", "error": r.get("error", ""),
                    "chromeId": chrome_id}
        crx_url, filename = r["crx_url"], r["filename"]
    elif not filename:
        filename = crx_url.rsplit("/", 1)[-1].split("?")[0] or "unknown.crx"

    job = build_job(chrome_id, crx_url, filename, remote_dir)
    if driver == "baidu":
        import baidu_offline as mod
    elif driver == "xunlei":
        import xunlei_offline as mod
    else:
        return {"ok": False, "stage": "driver", "error": "未知 driver: {}".format(driver)}

    result = mod.sync_job(job, force=force, dry=dry)
    return {"ok": bool(result.get("ok")), "stage": "download",
            "driver": driver, "job": job, "result": result}


def main(argv=None):
    ap = argparse.ArgumentParser(description="CRX 直链离线下载实验")
    ap.add_argument("chrome_id", nargs="?", default="")
    ap.add_argument("--driver", choices=["baidu", "xunlei"], required=True)
    ap.add_argument("--crx-url", default="", help="直接给定直链（本地测试用，跳过解析）")
    ap.add_argument("--filename", default="")
    ap.add_argument("--remote-dir", default=DEFAULT_REMOTE_DIR)
    ap.add_argument("--dry-run", action="store_true", help="只算版本目录，不下单")
    ap.add_argument("--force", action="store_true", help="跳过同名去重（覆盖用）")
    args = ap.parse_args(argv)

    out = run(args.driver, args.chrome_id, args.crx_url, args.filename,
              args.remote_dir, args.dry_run, args.force)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
