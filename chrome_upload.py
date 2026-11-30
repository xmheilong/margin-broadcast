#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""兼容层：Chrome 下载已并入 download_queue.py 的下载队列。

保留本文件仅为向后兼容（旧的 `python chrome_upload.py --dry-run` 调用、
runner.py 的 chrome_upload 别名）。实际逻辑全部在 download_queue.py。

新增下载任务请编辑 netdisk_tasks.json（唯一真相源）。
"""
import json
import sys

import download_queue


def run(ctx):
    """转调下载队列（chrome 作业在 netdisk_tasks.json 清单里）。"""
    return download_queue.run(ctx)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="[兼容层] Chrome 下载 → download_queue")
    ap.add_argument("--dry-run", action="store_true", help="只打印流转，不下单")
    args = ap.parse_args()
    res = run({"dry_run": args.dry_run, "force": False})
    print(json.dumps(res, ensure_ascii=False, indent=2))
    sys.exit(0 if res["ok"] else 1)
