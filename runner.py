#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""任务池入口：Cloudflare Worker 触发 → GitHub Actions Runner 串行执行注册任务。

架构（2026-11-28 起）：
    Cloudflare Worker cron 08:45 UTC（唯一触发源，GitHub 自带 cron 已停用）
      └─ dispatch broadcast.yml（inputs: force / dry）
           └─ python runner.py [--force] [--dry-run]
                └─ 按 TASKS 注册顺序串行执行每个任务函数

新增任务只做两件事：
    1. 写一个函数 ``def my_task(ctx): ...``，返回 dict（建议含 ok/status/message）
    2. 用 ``@register("任务名")`` 装饰它

任务函数约定：
    - ctx: dict，含 dry_run / force / rebuild / redownload / extra 等本次运行开关
    - 返回值: dict，runner 汇总 JSON 会收集；异常会被捕获，不阻断后续任务
    - 依赖延迟 import：在任务函数内部 import，避免一个任务缺依赖拖垮整个池子
    - 打印到 stdout 的最后一行 JSON 会被解析为该任务的结构化结果（兼容原 margin_daily 契约）

用法：
    python runner.py                 # 跑全部注册任务
    python runner.py --dry-run       # dry 模式透传给各任务
    python runner.py --force         # 强制模式透传给各任务（下载任务只绕过调度门禁）
    python runner.py --redownload    # 下载任务：跳过同名去重强制重下（默认不去重不跳过）
    python runner.py --list          # 列出已注册任务（不需要任何业务依赖）
    python runner.py --only margin_daily   # 只跑指定任务
"""
import argparse
import contextlib
import io
import json
import sys
import traceback

# ---------------- 任务注册表 ----------------
TASKS = []


def register(name):
    """注册任务装饰器：按注册顺序串行执行。"""
    def decorator(fn):
        TASKS.append((name, fn))
        return fn
    return decorator


# ---------------- 任务：两融播报流水线 ----------------
@register("margin_daily")
def task_margin_daily(ctx):
    """原 margin_daily.py 的完整流水线：取数 + 图表 + 产物 + 飞书推送。

    延迟 import 是关键：margin_daily 顶层 import astock → numpy/pandas/akshare，
    在任务函数内部导入，任务池本身（--list / 其他任务）不依赖这些包。
    """
    try:
        import margin_daily
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "status": "error",
                "message": f"margin_daily 导入失败: {exc!r}"}

    # margin_daily.main() 从 sys.argv 读开关，这里临时替换并在 finally 恢复
    passthrough = [sys.argv[0]]
    if ctx["dry_run"]:
        passthrough.append("--dry-run")
    if ctx["force"]:
        passthrough.append("--force")
    if ctx["rebuild"]:
        passthrough.append("--rebuild")

    saved_argv = sys.argv
    buf = io.StringIO()
    try:
        sys.argv = passthrough
        with contextlib.redirect_stdout(buf):
            rc = margin_daily.main()
    finally:
        sys.argv = saved_argv

    # 原样转发任务 stdout（日志 + 结果 JSON 都保留，排查线索不丢）
    output = buf.getvalue()
    if output:
        sys.stdout.write(output if output.endswith("\n") else output + "\n")

    # 解析最后一行 JSON 作为该任务的结构化结果（沿用 broadcast.yml 校验契约）
    result = None
    for line in reversed(output.splitlines()):
        if line.strip().startswith("{"):
            try:
                result = json.loads(line)
                break
            except json.JSONDecodeError:
                continue

    if result is None:
        return {"ok": rc == 0, "status": "ok" if rc == 0 else "error",
                "message": "任务未输出结构化结果 JSON"}
    return {
        "ok": bool(result.get("ok", rc == 0)) and rc == 0,
        "status": result.get("status", "ok" if rc == 0 else "error"),
        "feishu_ok": result.get("feishu_ok"),
        "message": result.get("message", ""),
        "latest_date": result.get("latest_date", ""),
    }


# ---------------- 任务：网盘离线下载队列（清单驱动，调度在清单内） ----------------
@register("download_queue")
def task_download_queue(ctx):
    """读 netdisk_tasks.json，按每个任务的 schedule 过滤后同步作业。

    新增下载任务只改 netdisk_tasks.json，不改本函数。
    调度门禁（weekdays / --force / --only）统一在 download_queue 内部判断。
    --force 只绕过调度窗口；同名去重预检始终保留，只有 --redownload 才跳过。
    """
    try:
        import download_queue
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "status": "error",
                "message": f"download_queue 导入失败: {exc!r}"}
    return download_queue.run(ctx)


# 兼容别名：旧的 --only chrome_upload / 外部 dispatch 仍可用
@register("chrome_upload")
def task_chrome_upload(ctx):
    """[别名] 转调 download_queue，保持旧调用方式兼容。"""
    return task_download_queue(ctx)


# ---------------- 任务池调度 ----------------
def parse_args(argv):
    ap = argparse.ArgumentParser(description="两融播报任务池（Worker 触发，Runner 执行）")
    ap.add_argument("--dry-run", action="store_true", help="透传给任务：生成产物但不推送")
    ap.add_argument("--force", action="store_true", help="透传给任务：强制完整播报（下载任务只绕过调度）")
    ap.add_argument("--redownload", action="store_true", help="透传给下载任务：跳过同名去重强制重下")
    ap.add_argument("--rebuild", action="store_true", help="透传给任务：只重建产物不推送")
    ap.add_argument("--list", action="store_true", help="列出已注册任务，不执行")
    ap.add_argument("--only", metavar="NAME", help="只执行指定任务（默认跑全部）")
    return ap.parse_args(argv)


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)

    if args.list:
        print(json.dumps({"tasks": [name for name, _ in TASKS]}, ensure_ascii=False))
        return 0

    selected = [(name, fn) for name, fn in TASKS
                if not args.only or args.only == name]
    unknown = args.only and not selected
    if unknown:
        print(json.dumps({"ok": False, "status": "error",
                          "message": f"未知任务: {args.only}"}, ensure_ascii=False))
        return 2

    ctx = {
        "dry_run": args.dry_run,
        "force": args.force,
        "rebuild": args.rebuild,
        "only": args.only,
        "redownload": args.redownload,
    }
    print(f"[runner] 任务池启动：{len(selected)} 个任务 "
          f"(dry={args.dry_run}, force={args.force}, rebuild={args.rebuild}, "
          f"redownload={args.redownload})", file=sys.stderr)

    results = []
    for name, fn in selected:
        print(f"[runner] → 执行 {name}", file=sys.stderr)
        try:
            r = fn(ctx) or {}
            r["task"] = name
            r.setdefault("ok", True)
            r.setdefault("status", "ok" if r["ok"] else "error")
        except Exception as exc:  # noqa: BLE001
            r = {"task": name, "ok": False, "status": "error",
                 "message": repr(exc), "traceback": traceback.format_exc()}
            print(f"[runner] ✗ {name} 异常: {exc!r}", file=sys.stderr)
        results.append(r)
        print(f"[runner] ← {name}: ok={r.get('ok')} status={r.get('status')}",
              file=sys.stderr)

    failed = [r for r in results if not r.get("ok") or r.get("status") == "error"]
    # 汇总 JSON 顶层保留 status / feishu_ok，兼容 broadcast.yml 原有校验脚本：
    # - 有任务失败 → error（校验脚本会标红）
    # - 否则沿用最后一个任务的 status（如 no_new_data），避免周末空跑
    #   + 未配 webhook（feishu_ok=false）被误判失败
    last_status = results[-1].get("status", "ok") if results else "ok"
    summary = {
        "ok": not failed,
        "runner": "error" if failed else "ok",
        "status": "error" if failed else last_status,
        "feishu_ok": next((r["feishu_ok"] for r in results if "feishu_ok" in r), None),
        "tasks": results,
    }
    print(json.dumps(summary, ensure_ascii=False))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
