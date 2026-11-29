#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""任务池内的双队列：DownloadQueue → UploadQueue。

设计要点：
- 阶段依赖：download 队列**全部成功**后 upload 队列才启动；任一下载失败，
  upload 阶段整个跳过（绝不把半截文件传上去）。
- 队列即作业清单：每个 job 是 {"name", "fn", "kwargs"}，fn(ctx, **kwargs) -> dict，
  返回值含 ok 即视为该作业成功。
- 纯标准库、零外部依赖，runner.py 与 chrome_upload 共用；不落盘（Runner 每次
  干净检出，落盘无意义），进程结束即清空。
- 单作业异常被捕获为 ok=False，不炸队列；汇总结果写进 tasks 数组。

用法（任务函数内部）：

    from queues import StageQueues
    q = StageQueues(dry_run=ctx["dry_run"])
    q.download.add("拉 Chrome", download_fn, url=..., dest=...)
    q.upload.add("上传网盘", upload_fn, src=..., remote=...)
    return q.run(ctx)     # -> {"ok": bool, "status": str, "stages": {...}}
"""
import json
import sys
import traceback

STAGE_DOWNLOAD = "download"
STAGE_UPLOAD = "upload"


class JobQueue:
    """单个阶段的 FIFO 作业队列。"""

    def __init__(self, stage, dry_run=False):
        self.stage = stage
        self.dry_run = dry_run
        self.jobs = []

    def add(self, job_name, fn, **kwargs):
        """投递作业。fn 签名：fn(ctx, **kwargs) -> dict（需含 ok 键）。

        作业名用 job_name 而非 name，避免与下载函数的 name= 参数撞名。
        """
        self.jobs.append({"name": job_name, "fn": fn, "kwargs": kwargs})
        return self

    def __len__(self):
        return len(self.jobs)

    def drain(self, ctx):
        """按序消费全部作业，返回 [{name, ok, ...}, ...]。"""
        results = []
        for job in self.jobs:
            name = job["name"]
            print(f"[queue:{self.stage}] → {name}", file=sys.stderr)
            if self.dry_run:
                print(f"[queue:{self.stage}]   dry-run，实际执行跳过", file=sys.stderr)
                results.append({"name": name, "ok": True, "dry_run": True})
                continue
            try:
                r = job["fn"](ctx, **job["kwargs"]) or {}
                r.setdefault("ok", True)
                r["name"] = name
            except Exception as exc:  # noqa: BLE001
                r = {"name": name, "ok": False, "status": "error",
                     "message": repr(exc), "traceback": traceback.format_exc()}
                print(f"[queue:{self.stage}] ✗ {name} 异常: {exc!r}", file=sys.stderr)
            results.append(r)
            print(f"[queue:{self.stage}] ← {name}: ok={r.get('ok')}", file=sys.stderr)
        return results


class StageQueues:
    """双阶段队列：download 全成功才放行 upload。"""

    def __init__(self, dry_run=False):
        self.download = JobQueue(STAGE_DOWNLOAD, dry_run=dry_run)
        self.upload = JobQueue(STAGE_UPLOAD, dry_run=dry_run)

    def run(self, ctx):
        # 阶段间共享产物：download 作业的 artifacts 合并进 stage_ctx，
        # upload 作业函数通过这个 ctx 取上游产物（如 local_file）
        stage_ctx = dict(ctx)
        dl_results = self.download.drain(stage_ctx)
        stage_ctx["stage_artifacts"] = artifacts_from(dl_results)
        dl_ok = all(r.get("ok") for r in dl_results)

        if not dl_ok:
            print("[queue] 下载阶段有失败，上传阶段整体跳过", file=sys.stderr)
            up_results = [{"name": j["name"], "ok": False, "status": "skipped",
                           "message": "前置下载阶段失败"} for j in self.upload.jobs]
        else:
            up_results = self.upload.drain(stage_ctx)

        up_ok = all(r.get("ok") for r in up_results)
        ok = dl_ok and up_ok
        # 阶段产物透传：下游任务可从 ctx["stage_artifacts"] 取下载路径
        return {
            "ok": ok,
            "status": "ok" if ok else "error",
            "stages": {"download": dl_results, "upload": up_results},
            "message": (f"download={len(dl_results)} ok={dl_ok}; "
                        f"upload={len(up_results)} ok={up_ok}"),
        }


def artifacts_from(results):
    """从阶段结果里收集 artifacts 字段（供后续作业/任务取用）。"""
    out = {}
    for r in results:
        if r.get("artifacts"):
            out.update(r["artifacts"])
    return out


if __name__ == "__main__":
    # 自检：阶段依赖 + dry-run
    def d(ctx, dest):
        return {"ok": True, "artifacts": {"file": dest}}
    def u(ctx, file):
        return {"ok": True, "remote": file}

    q = StageQueues(dry_run=True)
    q.download.add("d1", d, dest="a.bin")
    q.upload.add("u1", u, file="a.bin")
    result = q.run({})
    print(json.dumps(result, ensure_ascii=False))
    assert result["ok"] and result["stages"]["download"][0]["dry_run"]
    print("QUEUE_SELFTEST_OK")
