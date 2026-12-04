#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""批量生成网盘分享链接（海外 Runner 用，单次手动触发）。

输入：web-tool 的 .data/zips/url-manifest.json —— 取 `urls` 字段（dict: {"<id>": "https://crx.olymshop.xyz/<id>.zip"}，35 条）。
逐条：zip 公网 URL → 百度 cloud_dl 离线上传（服务端抓取，不经 Runner 下载）
      → xpan list 落盘目录拿文件 fs_id → share/set（period=30、pwd=1234）拿 shorturl。
      单条实测已验证：百度能抓 crx.olymshop.xyz 静态 zip 并落盘、无 504。
产出：data/netdisk-urls.json —— 对象 map { "<id>": {"url": shorturl, "code": "1234"} }
      仅含成功项；失败项绝不写入（wt 不给失败插件注入 netdiskUrl）。
失败清单：data/netdisk-failed.json —— 数组 [{id,reason}]，仅审计用，不污染产出。

红线：
- 单次、不批量重入、不新建目标清单以外的文件；
- 每条间隔 >10 秒；单条失败仅记录并跳过、不重试、继续下一条（不轰炸）；
- 不打印任何 cookie/token/bdstoken；stdout 只含进度与 errno/shorturl；
- period=30 链接保留、不 cancel；不接入每日定时任务。

凭据：BAIDU_BDUSS / BAIDU_STOKEN / BAIDU_CVSRF（GitHub Actions Secrets 注入）。
"""
import argparse
import json
import os
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import baidu_offline as B

PERIOD = "30"
PWD = "1234"
INTERVAL_SEC = 12          # 每条间隔 >10 秒
SHARE_URL = "https://pan.baidu.com/share/set"
REMOTE_DIR = "/apps/文件上传/crx-test"   # 与单条实测一致；百度按 zip 文件名建子目录


def log(msg):
    """进度日志走 stderr；不含任何凭据。"""
    print(msg, file=sys.stderr)


def result_url(r):
    """从 share/set 响应提取 shorturl（不回显响应体）。"""
    return r.get("shorturl") or r.get("link") or r.get("url") or ""


def process_one(target):
    """处理单条 target={"id":..., "url":...}，返回 (entry, err)。"""
    pid = target.get("id")
    zip_url = str(target.get("url") or "").strip()
    if not zip_url:
        return None, "empty zip url"

    # 1) 百度离线上传：让百度服务端抓取 crx.olymshop.xyz 静态 zip（不经 Runner 下载）
    save_dir = "{}/{}".format(REMOTE_DIR, zip_url.rstrip("/").rsplit("/", 1)[-1])
    try:
        tid, _save_path = B.cloud_dl_add(zip_url, REMOTE_DIR, log_prefix=str(pid))
    except Exception as exc:
        return None, "cloud_dl 下单异常: {!r}".format(exc)

    # 2) 轮询落盘
    ok, why = B.cloud_dl_wait([tid], log_prefix=str(pid))
    if not ok:
        return None, "离线下载失败: {}".format(why)

    # 3) xpan list 落盘子目录拿文件 fs_id（百度按 zip 文件名建子目录）
    #    优先 list save_dir；若该目录 list -9，回退 list REMOTE_DIR 找同名文件。
    data = None
    for d in (save_dir, REMOTE_DIR):
        try:
            r = B.baidu_get(B.XPAN_FILE_URL, {
                "method": "list", "dir": d, "order": "name", "start": 0, "limit": 1000,
            })
        except Exception as exc:
            return None, "list 请求异常: {!r}".format(exc)
        if r.get("errno", 0) != 0:
            continue
        data = r
        break
    if data is None:
        return None, "list 均失败（未落盘）"
    files = [f for f in (data.get("list") or []) if int(f.get("isdir", 0)) == 0]
    fs_id = files[0].get("fs_id") if files else None
    if not fs_id:
        return None, "未找到落盘文件或 fs_id"

    # 4) 建分享（网页端 cookie 鉴权，bdstoken 来自 BAIDU_CVSRF）
    form = {
        "fid_list": json.dumps([str(fs_id)], ensure_ascii=False),
        "schannel": "4",
        "channel_list": "[]",
        "period": PERIOD,
        "pwd": PWD,
    }
    try:
        r = B.baidu_post_form(SHARE_URL,
                              {"bdstoken": os.environ.get("BAIDU_CVSRF", "")}, form)
    except Exception as exc:
        return None, "share/set 请求异常: {!r}".format(exc)
    errno = r.get("errno", r.get("error_code"))
    shorturl = result_url(r)
    if errno != 0 or not shorturl:
        return None, "share errno={}".format(errno)
    return {"url": shorturl, "code": PWD, "errno": errno}, None


def main(argv=None):
    ap = argparse.ArgumentParser(description="top50 插件网盘分享链接批量生成（离线上传 zip URL）")
    ap.add_argument("--targets", required=True, help="url-manifest.json 路径（取 urls 字段）")
    ap.add_argument("--out", required=True, help="data/netdisk-urls.json 输出路径（仅成功项）")
    ap.add_argument("--failed-out", default="data/netdisk-failed.json",
                    help="失败清单输出路径，仅审计用，不污染产出")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 条（0=全部；单次实测用）")
    args = ap.parse_args(argv)

    with open(args.targets, encoding="utf-8") as f:
        manifest = json.load(f)
    url_map = manifest.get("urls") if isinstance(manifest, dict) else None
    if not isinstance(url_map, dict) or not url_map:
        print("::error::manifest 无 urls 字段或为空")
        return 2
    # urls 字段：{"<id>": "https://crx.olymshop.xyz/<id>.zip"}，35 条
    targets = [{"id": pid, "url": url} for pid, url in url_map.items()]
    if args.limit:
        targets = targets[:args.limit]
    log("[batch] 待处理 {} 条（crx.olymshop.xyz zip URL）".format(len(targets)))

    out = {}
    failed = []
    for i, t in enumerate(targets):
        if i > 0:
            log("[batch] 间隔 {}s ...".format(INTERVAL_SEC))
            time.sleep(INTERVAL_SEC)
        pid = t.get("id")
        log("[batch] ({}/{}) id={}".format(i + 1, len(targets), pid))
        entry, err = process_one(t)
        if err:
            failed.append({"id": pid, "reason": err})
            log("[batch] ({}/{}) id={} 失败：{}（跳过，不写入产出）".format(
                i + 1, len(targets), pid, err))
            continue
        print("id={} errno={} shorturl={}".format(pid, entry["errno"], entry["url"]))
        out[str(pid)] = {"url": entry["url"], "code": entry["code"]}

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
        f.write("\n")
    with open(args.failed_out, "w", encoding="utf-8") as f:
        json.dump(failed, f, ensure_ascii=False, indent=2)
        f.write("\n")
    log("[batch] 完成：成功 {} 条写入 {}；失败 {} 条写入 {}（未写入产出）".format(
        len(out), args.out, len(failed), args.failed_out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
