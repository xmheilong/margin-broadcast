#!/usr/bin/env python3
"""百度网盘 PCS 分片上传（precreate -> superfile2 逐片 -> create）。

小文件（<4MB）只有 1 片，同样走这套流程；precreate 返回的 block_list
表示服务端真正需要上传的片序号（已存在的片会秒传跳过）。

用法:
    python3 baidu_upload.py <本地文件> <远端路径> [--part-size 4]

凭据从环境变量 BAIDU_ACCESS_TOKEN 读取，不落盘、不打印。
"""
import argparse
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PRECREATE_URL = "https://pan.baidu.com/rest/2.0/xpan/file?method=precreate"
CREATE_URL = "https://pan.baidu.com/rest/2.0/xpan/file?method=create"
SUPERFILE_URL = "https://d.pcs.baidu.com/rest/2.0/pcs/superfile2"


def api_post_json(url, token, payload, retries=2, timeout=30):
    # 百度 xpan precreate/create 实际接受 form-urlencoded；block_list 需是 JSON 数组字符串。
    form = dict(payload)
    if "block_list" in form:
        form["block_list"] = json.dumps(form["block_list"], ensure_ascii=False)
    body = urllib.parse.urlencode(form).encode("utf-8")
    last = None
    for attempt in range(retries):
        req = urllib.request.Request(
            f"{url}&access_token={urllib.parse.quote(token)}",
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "margin-broadcast-upload"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if data.get("errno", 0) != 0:
                raise RuntimeError(f"API {url.split('method=')[-1]} 返回 errno={data.get('errno')}: {data}")
            return data
        except (urllib.error.URLError, TimeoutError) as e:
            last = e
            print(f"  [warn] {url.split('method=')[-1]} 第 {attempt + 1}/{retries} 次失败: {str(e)[:80]}", flush=True)
            if attempt < retries - 1:
                time.sleep(2 ** attempt)
    raise RuntimeError(f"API {url} 网络失败（重试 {retries} 次）: {last}")


def upload_part(token, remote_path, uploadid, partseq, chunk, retries=4, timeout=120):
    params = urllib.parse.urlencode({
        "method": "upload",
        "access_token": token,
        "type": "tmpfile",
        "path": remote_path,
        "uploadid": uploadid,
        "partseq": partseq,
    })
    last = None
    for attempt in range(retries):
        req = urllib.request.Request(
            f"{SUPERFILE_URL}?{params}",
            data=chunk,
            headers={"Content-Type": "application/octet-stream", "User-Agent": "margin-broadcast-upload"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if data.get("error_code") or data.get("errno", 0) != 0:
                raise RuntimeError(f"分片 {partseq} 失败: {data}")
            return data
        except (urllib.error.URLError, TimeoutError) as e:
            last = e
            print(f"    [warn] 分片 {partseq} 第 {attempt + 1}/{retries} 次失败: {str(e)[:80]}", flush=True)
            if attempt < retries - 1:
                time.sleep(2 ** attempt)
    raise RuntimeError(f"分片 {partseq} 网络失败（重试 {retries} 次）: {last}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("local_file")
    ap.add_argument("remote_path")
    ap.add_argument("--part-size", type=int, default=4, help="每片 MB，默认 4（百度标准）")
    ap.add_argument("--timeout", type=int, default=120, help="单次 HTTP 超时秒数，默认 120")
    ap.add_argument("--retries", type=int, default=4, help="失败重试次数，默认 4")
    args = ap.parse_args()

    token = os.environ.get("BAIDU_ACCESS_TOKEN", "")
    if not token:
        print("::error::缺少 BAIDU_ACCESS_TOKEN 环境变量", file=sys.stderr)
        return 1
    if not args.remote_path.startswith("/apps/"):
        print("::error::远端路径必须以 /apps/ 开头", file=sys.stderr)
        return 1
    if not os.path.isfile(args.local_file):
        print(f"::error::本地文件不存在: {args.local_file}", file=sys.stderr)
        return 1

    size = os.path.getsize(args.local_file)
    part_bytes = args.part_size * 1024 * 1024
    with open(args.local_file, "rb") as f:
        chunks = []
        block_list = []
        while True:
            chunk = f.read(part_bytes)
            if not chunk:
                break
            chunks.append(chunk)
            block_list.append(hashlib.md5(chunk).hexdigest())

    print(f"文件 {args.local_file}: {size} bytes, {len(chunks)} 片 ({args.part_size} MB/片)", flush=True)

    started = time.time()
    pre = api_post_json(PRECREATE_URL, token, {
        "path": args.remote_path,
        "size": size,
        "isdir": 0,
        "autoinit": 1,
        "block_list": block_list,
    }, retries=args.retries, timeout=args.timeout)
    uploadid = pre.get("uploadid")
    if not uploadid:
        raise RuntimeError(f"precreate 未返回 uploadid: {pre}")
    need = pre.get("block_list", [])
    print(f"precreate OK: uploadid 已取得, 服务端需上传片序号 = {need}", flush=True)

    if isinstance(need, list):
        total = len(need)
        for n, seq in enumerate(need, 1):
            idx = int(seq)
            t0 = time.time()
            print(f"上传分片 {n}/{total} (序号 {idx}, {len(chunks[idx])} bytes) ...", flush=True)
            upload_part(token, args.remote_path, uploadid, idx, chunks[idx],
                        retries=args.retries, timeout=args.timeout)
            print(f"  分片 {idx} 完成，耗时 {time.time() - t0:.1f}s", flush=True)

    result = api_post_json(CREATE_URL, token, {
        "path": args.remote_path,
        "size": size,
        "isdir": 0,
        "block_list": block_list,
        "uploadid": uploadid,
    }, retries=args.retries, timeout=args.timeout)
    print(f"create OK: path={result.get('path')} size={result.get('size')} "
          f"耗时={int(time.time() - started)}s", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
