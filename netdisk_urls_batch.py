#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""批量生成网盘分享链接（海外 Runner 用，单次手动触发）。

输入：web-tool 仓库的 data/netdisk-targets.json
      数组，50 条 {"id": <int>, "chromeId": <32位字母>, "ratingCount": <int>}
逐条：crx_resolver 解析 chromeId → googleusercontent 真实 CRX 直链
      → 百度 cloud_dl 离线上传（不经 Runner 下载，直链经实测可落盘）
      → xpan list 拿落盘文件 fs_id
      → share/set（period=30、pwd=1234）拿 shorturl
（注：CF URL 直喂百度会落盘失败 list -9，故改用已验证的解析直链；resolve 失败即停不降级）
产出：data/netdisk-urls.json —— 对象 map { "<id>": {"url": shorturl, "code": "1234"} }

红线：
- 单次、不批量重入、不新建目标清单以外的文件；
- 每条间隔 >10 秒；任一步失败即停（不重试轰炸）；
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

REMOTE_BASE = "/apps/文件上传/netdisk-urls"
PERIOD = "30"
PWD = "1234"
INTERVAL_SEC = 12          # 每条间隔 >10 秒
SHARE_URL = "https://pan.baidu.com/share/set"


def log(msg):
    """进度日志走 stderr；不含任何凭据。"""
    print(msg, file=sys.stderr)


def result_url(r):
    """从 share/set 响应提取 shorturl（不回显响应体）。"""
    return r.get("shorturl") or r.get("link") or r.get("url") or ""


def process_one(target):
    """处理单条 target，返回 (entry, err)。entry={"url","code"}；err 为 None 或简短原因。"""
    chrome_id = str(target.get("chromeId") or "").strip()
    if not chrome_id:
        return None, "empty chromeId"

    save_dir = "{}/{}".format(REMOTE_BASE, chrome_id)

    # 1) 解析 chromeId → googleusercontent 真实 CRX 直链（已验证链路）。
    #    不直喂 CF URL：实测 CF URL 被百度离线抓取失败（list -9）。
    #    resolve 失败即停，不降级到 CF URL（那正是失败根因）。
    import crx_resolver
    r = crx_resolver.resolve_chrome_id(chrome_id)
    if not r.get("ok") or not r.get("crx_url"):
        return None, "resolve 失败: {}".format(r.get("error", "无 crx_url"))
    source_url = r["crx_url"]

    # 2) 离线上传：把真实 CRX 直链交给百度服务器直连拉取
    try:
        tid, _save_path = B.cloud_dl_add(source_url, save_dir, log_prefix=chrome_id[:8])
    except Exception as exc:
        return None, "cloud_dl 下单异常: {!r}".format(exc)

    # 2) 轮询落盘
    ok, why = B.cloud_dl_wait([tid], log_prefix=chrome_id[:8])
    if not ok:
        return None, "离线下载失败: {}".format(why)

    # 3) xpan list 拿该目录下文件的 fs_id（落盘后应有且仅有一个 CRX）
    try:
        data = B.baidu_get(B.XPAN_FILE_URL, {
            "method": "list", "dir": save_dir, "order": "name",
            "start": 0, "limit": 100,
        })
    except Exception as exc:
        return None, "list 请求异常: {!r}".format(exc)
    if data.get("errno", 0) != 0:
        return None, "list errno={}".format(data.get("errno"))
    files = [f for f in (data.get("list") or []) if int(f.get("isdir", 0)) == 0]
    if not files:
        return None, "目录内无文件（未落盘）"
    fs_id = files[0].get("fs_id")
    if not fs_id:
        return None, "文件无 fs_id"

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
        # 只输出 errno，不回显响应体（避免泄露任何敏感信息）
        return None, "share errno={}".format(errno)
    return {"url": shorturl, "code": PWD, "errno": errno}, None


def main(argv=None):
    ap = argparse.ArgumentParser(description="top50 插件网盘分享链接批量生成")
    ap.add_argument("--targets", required=True, help="data/netdisk-targets.json 路径")
    ap.add_argument("--out", required=True, help="data/netdisk-urls.json 输出路径")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 条（0=全部；单次实测用）")
    args = ap.parse_args(argv)

    with open(args.targets, encoding="utf-8") as f:
        targets = json.load(f)
    if not isinstance(targets, list):
        print("::error::targets 非数组")
        return 2
    if args.limit:
        targets = targets[:args.limit]
    log("[batch] 待处理 {} 条".format(len(targets)))

    out = {}
    for i, t in enumerate(targets):
        if i > 0:
            log("[batch] 间隔 {}s ...".format(INTERVAL_SEC))
            time.sleep(INTERVAL_SEC)
        pid = t.get("id")
        if pid is None:
            print("::error::第 {} 条缺 id，失败即停".format(i + 1))
            return 1
        log("[batch] ({}/{}) id={} chromeId={}".format(
            i + 1, len(targets), pid, t.get("chromeId")))
        entry, err = process_one(t)
        if err:
            print("::error::第 {} 条 id={} 失败：{}".format(i + 1, pid, err))
            return 1
        # stdout 只含 errno 与 shorturl（成对写入 code，不额外打印提取码以外的信息）
        print("id={} errno={} shorturl={}".format(pid, entry["errno"], entry["url"]))
        out[str(pid)] = {"url": entry["url"], "code": entry["code"]}

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
        f.write("\n")
    log("[batch] 完成，写出 {} 条到 {}".format(len(out), args.out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
