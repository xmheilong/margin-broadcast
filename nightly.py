#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
两融每日播报 — 本机备用触发器（由 Windows 计划任务 MarginBroadcastBackup 调用）

存在意义：GitHub Actions 的 cron 存在排队延迟甚至静默不触发的风险，
而"手动触发"会忘。本脚本用操作系统级计划任务（每天 17:30 北京时间）兜底：

  1. 查 GitHub Actions：今日 16:00（北京时间）之后是否已有「成功完成」的播报运行
     —— 有则主链路（GH cron）已生效，静默退出
  2. 没有 → 调 gh CLI dispatch 同一个工作流（执行仍在 GitHub Runner，已实测可用）
     —— 若走到这一步，说明 GH cron 没响，发一条飞书 webhook 告知用户
  3. dispatch 本身失败（gh 认证过期等）→ 最后兜底：本机直接跑完整流水线，
     跑完把三份累积数据经 GitHub API 脚本回传仓库（git 传输被本机代理拦）

用法：
    python nightly.py                  # 计划任务默认调用（无需参数）
    python nightly.py --ignore-today   # 无视"今日已运行"检查，强制走 dispatch（测试用）
    python nightly.py --local-only     # 跳过检查与 dispatch，直接本机跑流水线（测试兜底用）

日志：同目录 nightly.log（追加）
"""

import argparse
import base64
import datetime
import json
import os
import subprocess
import sys
import urllib.parse
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(BASE, "nightly.log")
ENV_LOCAL = os.path.join(BASE, ".env.local")

REPO = "xmheilong/margin-broadcast"
WORKFLOW = "broadcast.yml"
REF = "main"

# gh CLI 绝对路径（计划任务环境的 PATH 可能与交互 shell 不同，不依赖 PATH）
GH_CANDIDATES = [
    r"C:\Program Files\GitHub CLI\gh.exe",
    r"C:\Program Files (x86)\GitHub CLI\gh.exe",
]
# git 绝对路径（同上）
GIT_CANDIDATES = [
    r"C:\Program Files\Git\cmd\git.exe",
    r"C:\Program Files (x86)\Git\cmd\git.exe",
]
# GitHub API 推送脚本（git 传输被本机代理拦，历史回放走 API）
PUSH_SCRIPT = os.path.join(
    os.path.expanduser("~"), ".workbuddy", "skills", "github-api-push", "push_history_via_api.py"
)

# 三份累积数据（本机兜底跑完后需回传仓库）
DATA_FILES = ["两融历史数据.csv", "exchange_mv_history.csv", "board_turnover_cache.json"]


def log(msg):
    line = "[{}] {}".format(datetime.datetime.now().strftime("%Y-%m-%d %H:%M"), msg)
    try:
        print(line, flush=True)
    except Exception:
        pass  # 计划任务无控制台，编码异常不致命
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def find_gh():
    for p in GH_CANDIDATES:
        if os.path.isfile(p):
            return p
    return None


def find_git():
    for p in GIT_CANDIDATES:
        if os.path.isfile(p):
            return p
    return "git"


def clean_env():
    """清掉代理变量并设 no_proxy=*（计划任务会继承用户环境的代理设置，
    而本机到 github.com / 数据源的直连是通的，代理反而拦）。"""
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        os.environ.pop(k, None)
    os.environ["no_proxy"] = "*"
    os.environ["NO_PROXY"] = "*"


def run(cmd, timeout=300):
    return subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout
    )


def today_window_start():
    """今日 16:00（北京时间 = UTC 08:00）对应的 UTC 时刻。
    cron 16:45(UTC 08:45) 触发时，UTC 日期与北京时间同日，直接拼当日 08:00。"""
    now = datetime.datetime.now(datetime.timezone.utc)
    return datetime.datetime(now.year, now.month, now.day, 8, 0, 0, tzinfo=datetime.timezone.utc)


def gh_success_runs_today(gh):
    """今日 16:00(北京)之后成功完成的播报运行（created_at 列表）"""
    out = run([
        gh, "api", "repos/{}/actions/workflows/{}/runs?per_page=30".format(REPO, WORKFLOW),
        "--jq", ".workflow_runs[] | [.created_at, .status, .conclusion] | @csv",
    ])
    if out.returncode != 0:
        raise RuntimeError("gh api 查询运行失败: {}".format((out.stderr or out.stdout).strip()[:200]))
    window = today_window_start()
    ok = []
    for line in out.stdout.splitlines():
        parts = [p.strip().strip('"') for p in line.split(",")]
        if len(parts) < 3:
            continue
        try:
            created = datetime.datetime.fromisoformat(parts[0].replace("Z", "+00:00"))
        except ValueError:
            continue
        if created >= window and parts[1] == "completed" and parts[2] == "success":
            ok.append(parts[0])
    return ok


def gh_dispatch(gh, dry=False):
    cmd = [gh, "workflow", "run", WORKFLOW, "--repo", REPO, "--ref", REF]
    if dry:
        cmd += ["-f", "dry=true"]
    out = run(cmd)
    if out.returncode != 0:
        raise RuntimeError(
            "gh workflow run 失败: {}".format((out.stderr or out.stdout).strip()[:300])
        )


def load_env_local():
    """把 .env.local 里的 KEY=VALUE 注入本进程环境（本机兜底跑流水线用）"""
    if not os.path.isfile(ENV_LOCAL):
        return 0
    n = 0
    with open(ENV_LOCAL, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ[k.strip()] = v.strip()
            n += 1
    return n


def feishu_notify(text):
    """备用触发器补位时，经 webhook 告知用户（静默故障的唯一出口）。
    webhook 地址为空则跳过。"""
    url = os.environ.get("FEISHU_WEBHOOK_URL", "")
    if not url:
        return
    try:
        payload = json.dumps({"msg_type": "text", "content": {"text": text}}).encode("utf-8")
        req = urllib.request.Request(
            url, data=payload, headers={"Content-Type": "application/json"}
        )
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as e:
        log("飞书 webhook 通知失败: {}".format(e))


def sync_data_from_remote(gh):
    """本机兜底跑流水线前，先把仓库里最新的三份累积数据同步到本地
    （git fetch 被本机代理拦，走 contents API 逐份下载）。"""
    for name in DATA_FILES:
        enc = urllib.parse.quote(name)
        out = run([
            gh, "api", "repos/{}/contents/{}?ref={}".format(REPO, enc, REF),
            "--jq", ".content",
        ])
        if out.returncode != 0:
            raise RuntimeError("下载 {} 失败: {}".format(name, (out.stderr or "").strip()[:200]))
        raw = base64.b64decode("".join(out.stdout.split()))
        with open(os.path.join(BASE, name), "wb") as f:
            f.write(raw)
    log("已从仓库同步三份累积数据")


def run_local_pipeline():
    """最后兜底：本机直接跑完整流水线（取数 + 图表 + 飞书推送）"""
    load_env_local()
    sync_data_from_remote(find_gh())
    env = dict(os.environ)
    # 干净检出环境下图表产物缺失，关闭"产物缺失自愈"，避免无新数据时强制重播
    env["MARGIN_DISABLE_HEAL"] = "1"
    out = run([sys.executable, os.path.join(BASE, "margin_daily.py")], timeout=1800)
    tail = (out.stdout or "").strip().splitlines()
    log("本机流水线退出码={} 末尾输出: {}".format(out.returncode, tail[-1][:200] if tail else ""))
    if out.returncode != 0:
        raise RuntimeError("本机流水线失败: {}".format((out.stderr or "").strip()[:300]))
    # 有新数据入库 → 提交并经 API 脚本回传仓库（本机 git push 被代理拦）
    git = find_git()
    add = run([git, "add"] + DATA_FILES, cwd=BASE)
    if add.returncode != 0:
        raise RuntimeError("git add 失败: {}".format((add.stderr or "").strip()[:200]))
    diff = run([git, "diff", "--staged", "--quiet"], cwd=BASE)
    if diff.returncode == 0:
        log("本机流水线无新数据，跳过回传")
        return
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    commit = run([git, "commit", "-m", "data: 播报数据更新 {}（本机兜底）".format(stamp)], cwd=BASE)
    if commit.returncode != 0:
        raise RuntimeError("git commit 失败: {}".format((commit.stderr or "").strip()[:200]))
    push = run([sys.executable, PUSH_SCRIPT, "--dir", BASE, "--repo", REPO, "--branch", REF], timeout=600)
    if push.returncode != 0:
        raise RuntimeError("API 回传失败: {}".format((push.stderr or push.stdout).strip()[:300]))
    log("本机流水线数据已回传仓库")


def main():
    parser = argparse.ArgumentParser(description="两融播报本机备用触发器")
    parser.add_argument("--ignore-today", action="store_true", help="无视今日已运行检查，强制 dispatch（测试用）")
    parser.add_argument("--local-only", action="store_true", help="跳过检查与 dispatch，直接本机跑流水线（测试用）")
    parser.add_argument("--dry", action="store_true", help="dispatch 时加 dry-run（测试用）")
    args = parser.parse_args()

    clean_env()
    load_env_local()  # 提前注入 .env.local：dispatch 补位时的飞书 webhook 提醒也需要凭据
    gh = find_gh()
    if not gh:
        log("错误：未找到 gh CLI（{}）".format(GH_CANDIDATES))
        return 2

    log("=== nightly 启动 ignore_today={} local_only={} dry={} ===".format(
        args.ignore_today, args.local_only, args.dry))

    # 测试开关：直接本机跑流水线
    if args.local_only:
        try:
            run_local_pipeline()
            log("=== local-only 完成 ===")
            return 0
        except Exception as e:
            log("!!! local-only 失败: {}".format(e))
            return 1

    # 1) 今日是否已成功播报过
    if not args.ignore_today:
        try:
            runs = gh_success_runs_today(gh)
        except Exception as e:
            # 查询失败不拦截，继续尝试 dispatch（宁可重复也别漏）
            log("查询今日运行失败（继续 dispatch）: {}".format(e))
            runs = []
        if runs:
            log("今日 16:00(北京)后已有成功运行 {} 个，主链路正常，退出".format(len(runs)))
            return 0
        log("今日无成功播报运行，进入补位流程")

    # 2) 补位：dispatch 到 GitHub Runner 执行
    try:
        gh_dispatch(gh, dry=args.dry)
        log("已 dispatch 工作流 {}（执行在 GitHub Runner）".format(WORKFLOW))
        if not args.dry:
            feishu_notify(
                "【两融播报·补位提醒】今日 GitHub cron 未自动触发，已由本机备用触发器"
                "（Windows 计划任务 17:30）代为启动，播报将稍后到达。"
            )
        return 0
    except Exception as e:
        log("dispatch 失败，转入本机兜底: {}".format(e))

    # 3) 最后兜底：本机跑完整流水线
    try:
        run_local_pipeline()
        feishu_notify(
            "【两融播报·本机兜底】dispatch 失败，已改由本机直接执行完整流水线并完成播报。"
        )
        log("=== 本机兜底完成 ===")
        return 0
    except Exception as e:
        log("!!! 本机兜底也失败: {}".format(e))
        feishu_notify(
            "【两融播报·故障】dispatch 与本机兜底均失败：{}。请人工检查。".format(str(e)[:200])
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
