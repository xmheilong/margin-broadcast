#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""批量生成网盘分享链接（海外 Runner 用，单次手动触发）。

输入：web-tool 仓库的 data/netdisk-targets.json
      数组，50 条 {"id": <int>, "chromeId": <32位字母>, "ratingCount": <int>}
逐条：crx_download_test.run('baidu', chromeId) —— 复用已验证链路
      （内部 resolve → build_job 带 version → sync_job 落盘与预检，CI 实测能真正落盘）
      → 从结果 version_dir xpan list 拿文件 fs_id
      → share/set（period=30、pwd=1234）拿 shorturl
（注：裸 cloud_dl_add+自写 wait 与直喂 CF URL 均实测落盘失败；resolve 失败即停不降级）
产出：data/netdisk-urls.json —— 对象 map { "<id>": {"url": shorturl, "code": "1234"} }
      仅含成功项；失败项绝不写入（wt 不给失败插件注入 netdiskUrl）。
失败清单：data/netdisk-failed.json —— 数组 [{id,chromeId,reason}]，仅审计用，不污染产出。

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

    # 1) 复用已验证的 crx_download_test.run：内部完成 resolve → 带 version 的
    #    build_job → sync_job（含 xpan_list 预检 + 落盘判定）。CI 已实测能真正落盘。
    #    不直喂 CF URL、不自己写 cloud_dl/wait（那些路径实测落盘失败）。
    import crx_download_test as C
    r = C.run("baidu", chrome_id=chrome_id)
    if not r.get("ok"):
        sub = r.get("error") or (r.get("result") or {}).get("message") or ""
        return None, "crx_download_test.run 失败(stage={}): {}".format(r.get("stage"), sub)

    # 2) 从 run 结果取落盘目录 version_dir（sync_job 返回），xpan list 拿文件 fs_id
    version_dir = (r.get("result") or {}).get("version_dir")
    if not version_dir:
        return None, "run 未返回 version_dir"
    try:
        data = B.baidu_get(B.XPAN_FILE_URL, {
            "method": "list", "dir": version_dir, "order": "name",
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
    ap.add_argument("--out", required=True, help="data/netdisk-urls.json 输出路径（仅成功项）")
    ap.add_argument("--failed-out", default="data/netdisk-failed.json",
                    help="失败清单输出路径，仅审计用，不污染产出")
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
    failed = []
    for i, t in enumerate(targets):
        if i > 0:
            log("[batch] 间隔 {}s ...".format(INTERVAL_SEC))
            time.sleep(INTERVAL_SEC)
        pid = t.get("id")
        chrome_id = str(t.get("chromeId") or "")
        if pid is None:
            # 单条结构性错误同样只记录、跳过，不阻断后续
            reason = "缺 id"
            failed.append({"id": pid, "chromeId": chrome_id, "reason": reason})
            log("[batch] ({}/{}) id=None 失败：{}（跳过）".format(i + 1, len(targets), reason))
            continue
        log("[batch] ({}/{}) id={} chromeId={}".format(
            i + 1, len(targets), pid, chrome_id))
        entry, err = process_one(t)
        if err:
            # 失败仅记录、不重试、继续下一条；失败项绝不写入产出
            failed.append({"id": pid, "chromeId": chrome_id, "reason": err})
            log("[batch] ({}/{}) id={} 失败：{}（跳过，不写入产出）".format(
                i + 1, len(targets), pid, err))
            continue
        # stdout 只含 errno 与 shorturl（成对写入 code，不额外打印提取码以外的信息）
        print("id={} errno={} shorturl={}".format(pid, entry["errno"], entry["url"]))
        out[str(pid)] = {"url": entry["url"], "code": entry["code"]}

    # 产出只写成功项；失败清单独立文件，不污染 wt 消费的产出结构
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
