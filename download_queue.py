#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下载队列任务（runner.py 注册，每周日执行）。

新增下载任务：只在下面的 JOBS 清单里加一条 dict，零业务逻辑代码。
队列自动做：HEAD ETag → ETag 版本目录隔离 → 增量预检 → 网盘离线下单 → 轮询。

支持两个并列驱动（按作业的 driver 字段分发，默认 baidu）：
    - baidu：baidu_offline.sync_job（cloud_dl）
    - xunlei：xunlei_offline.sync_job（api-pan.xunlei.com UPLOAD_TYPE_URL）

Chrome 三平台在百度、迅雷两个独立网盘并行同步：每个平台各两条作业，
分别写入自己网盘的 /apps/文件上传/chrome/{平台}/{etag}/；单作业失败不阻断其他。
链头 refresh_token 刷新后由 xunlei_offline 自动原子回写 .env.local。

调度：周日统一跑全部；--force 强制全量重拉并绕过周日门禁；
      --dry-run 只打印每个作业的目标版本目录（不 HEAD、不下单）。
"""
import datetime
import json
import os
import sys

import baidu_offline
import xunlei_offline

DRIVERS = {
    "baidu": baidu_offline.sync_job,
    "xunlei": xunlei_offline.sync_job,
}

REMOTE_BASE = os.environ.get("CHROME_REMOTE_BASE", "/apps/文件上传/chrome")
CHROME_WIN_URL = os.environ.get("CHROME_WIN_URL",
    "https://dl.google.com/dl/chrome/install/googlechromestandaloneenterprise64.msi")
CHROME_MAC_URL = os.environ.get("CHROME_MAC_URL",
    "https://dl.google.com/chrome/mac/stable/GGRO/googlechrome.dmg")
CHROME_LINUX_URL = os.environ.get("CHROME_LINUX_URL",
    "https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb")

# ---------------------------------------------------------------------------
# 下载作业清单 —— 新增任务只加一条 dict；driver 默认 baidu，可选 xunlei
# ---------------------------------------------------------------------------
JOBS = [
    # --- 百度网盘（cloud_dl 离线下载）---
    {
        "key": "chrome_win64",
        "name": "Chrome Win64 MSI [百度]",
        "url": CHROME_WIN_URL,
        "filename": "googlechromestandaloneenterprise64.msi",
        "remote_dir": "{}/win64".format(REMOTE_BASE),
    },
    {
        "key": "chrome_mac",
        "name": "Chrome macOS Universal dmg [百度]",
        "url": CHROME_MAC_URL,
        "filename": "googlechrome.dmg",
        "remote_dir": "{}/mac".format(REMOTE_BASE),
    },
    {
        "key": "chrome_linux64",
        "name": "Chrome Linux64 deb [百度]",
        "url": CHROME_LINUX_URL,
        "filename": "google-chrome-stable_current_amd64.deb",
        "remote_dir": "{}/linux64".format(REMOTE_BASE),
    },
    # --- 迅雷云盘（URL 离线传）---
    # 与百度并行：两个独立网盘，路径结构相同，互不覆盖；单作业失败不阻断其他。
    {
        "key": "chrome_win64_xunlei",
        "name": "Chrome Win64 MSI [迅雷]",
        "url": CHROME_WIN_URL,
        "filename": "googlechromestandaloneenterprise64.msi",
        "remote_dir": "{}/win64".format(REMOTE_BASE),
        "driver": "xunlei",
    },
    {
        "key": "chrome_mac_xunlei",
        "name": "Chrome macOS Universal dmg [迅雷]",
        "url": CHROME_MAC_URL,
        "filename": "googlechrome.dmg",
        "remote_dir": "{}/mac".format(REMOTE_BASE),
        "driver": "xunlei",
    },
    {
        "key": "chrome_linux64_xunlei",
        "name": "Chrome Linux64 deb [迅雷]",
        "url": CHROME_LINUX_URL,
        "filename": "google-chrome-stable_current_amd64.deb",
        "remote_dir": "{}/linux64".format(REMOTE_BASE),
        "driver": "xunlei",
    },
    # 新增下载任务示例（照上面格式加一条即可）：
    # driver 可选："baidu"（默认，cloud_dl）/ "xunlei"（URL 离线传）
    # {
    #     "key": "chrome_plugin_x",
    #     "name": "Chrome 插件 x",
    #     "url": "https://.../plugin_x.crx",
    #     "filename": "plugin_x.crx",
    #     "remote_dir": "{}/plugins".format(REMOTE_BASE),
    # },
]


def is_sunday():
    """周日调度判断（本地日期）。"""
    return datetime.datetime.now().weekday() == 6


def run(ctx):
    """任务入口：遍历 JOBS 逐个 sync_job，单作业失败不阻断其他。"""
    dry = ctx.get("dry_run", False)
    force = ctx.get("force", False)

    # --only（单独指定本任务）视为强制，与 runner 层门禁保持一致
    if not force and not dry and not ctx.get("only") and not is_sunday():
        return {"ok": True, "status": "skipped",
                "message": "非周日，跳过下载队列（--force 或 --only 可强制）",
                "stages": {"download": []}}

    results = []
    for job in JOBS:
        if job.get("enabled") is False:
            continue
        try:
            driver = job.get("driver", "baidu")
            sync = DRIVERS.get(driver)
            if sync is None:
                r = {"ok": False, "status": "error", "key": job.get("key"),
                     "name": job.get("name"), "version_dir": "",
                     "message": "未知 driver: {}".format(driver)}
            else:
                r = sync(job, force=force, dry=dry)
        except Exception as e:
            r = {"ok": False, "status": "error", "key": job.get("key"),
                 "name": job.get("name"), "version_dir": "", "message": repr(e)}
        results.append(r)

    failed = [r for r in results if not r.get("ok")]
    ok = not failed
    if dry:
        status = "ok"
        message = "dry-run: {} 个作业（不下单）".format(len(results))
    elif ok and all(r.get("status") == "up_to_date" for r in results):
        status = "up_to_date"
        message = "全部 {} 个作业已是最新版本".format(len(results))
    else:
        status = "ok" if ok else "error"
        message = "下载队列 {} 个作业，失败 {} 个".format(len(results), len(failed))

    return {"ok": ok, "status": status, "message": message,
            "stages": {"download": results}}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="网盘离线下载队列（每周日，清单驱动，百度+迅雷并行）")
    ap.add_argument("--dry-run", action="store_true", help="只打印流转，不下单")
    ap.add_argument("--force", action="store_true", help="强制全量重拉（绕过周日门禁）")
    args = ap.parse_args()
    res = run({"dry_run": args.dry_run, "force": args.force})
    print(json.dumps(res, ensure_ascii=False, indent=2))
    sys.exit(0 if res["ok"] else 1)
