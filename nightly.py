#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
两融每日播报 — 本机备用触发器（由 Windows 计划任务 MarginBroadcastBackup 调用）

存在意义：GitHub 自带 cron 触发时间不准（2026-11-28 已停用），现由 Cloudflare
Worker 作唯一常规触发源；但 Worker 本身也可能故障，且"手动触发"会忘。
本脚本用操作系统级计划任务（每天 22:30 北京时间）兜底：

  1. 查「该播的播了没」：直连东财取交易所口径的最新两融交易日，再读仓库里
     两融历史数据.csv 的最后一行日期；两者相等（或仓库更新）说明已播报过，静默退出
     —— 注意这里判的是**结果**不是运行记录：no_new_data 空跑在 GitHub 眼里也是
     success，若按运行记录判断会把「数据还没发布时的空转」误认为已播报，导致
     当天真数据发布后反而没人管
  2. 该播未播 → 调 gh CLI dispatch 同一个工作流（执行仍在 GitHub Runner），
     dispatch 后轮询确认确实产生了新运行（防 API 返回成功但实际未启动），
     确认后发一条飞书 webhook 告知用户
  3. dispatch 失败或未产生运行（gh 认证过期等）→ 最后兜底：本机直接跑完整流水线，
     跑完把三份累积数据经 GitHub API 脚本回传仓库（git 传输被本机代理拦）

调度时点：本任务应在北京时间 22:30 之后执行（数据通常傍晚至夜间发布）。
判据幂等，一晚跑多次无害——第一次补完后，后续几次会自动静默退出。

用法：
    python nightly.py                  # 计划任务默认调用（无需参数）
    python nightly.py --ignore-today   # 无视「已播报」检查，强制走 dispatch（测试用）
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
import time
import urllib.parse
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(BASE, "nightly.log")
ENV_LOCAL = os.path.join(BASE, ".env.local")

REPO = "xmheilong/margin-broadcast"
WORKFLOW = "broadcast.yml"
REF = "main"

# 东财数据中心：取交易所口径的最新两融交易日（判断「该播的播了没」）
DATACENTER_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"

# 累积数据主文件（最后一行日期 = 最近一次真实播报的数据日期）
CSV_NAME = "两融历史数据.csv"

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
DATA_FILES = [CSV_NAME, "exchange_mv_history.csv", "board_turnover_cache.json"]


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


def fetch_latest_margin_date():
    """直连东财数据中心取两融最新交易日（交易所口径）。

    不依赖 GitHub、不依赖 astock 模块——本机兜底时依赖越少越好。
    返回 'YYYY-MM-DD'。
    """
    params = urllib.parse.urlencode({
        "reportName": "RPTA_RZRQ_LSHJ",
        "columns": "ALL",
        "filter": "",
        "pageNumber": "1",
        "pageSize": "3",
        "sortColumns": "dim_date",
        "sortTypes": "-1",
        "source": "WEB",
        "client": "WEB",
    })
    req = urllib.request.Request(
        DATACENTER_URL + "?" + params,
        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://data.eastmoney.com/"},
    )
    raw = urllib.request.urlopen(req, timeout=25).read().decode("utf-8")
    data = (json.loads(raw).get("result") or {}).get("data") or []
    if not data:
        raise RuntimeError("东财两融接口未返回数据")
    return str(data[0]["DIM_DATE"])[:10]


def fetch_repo_last_stored_date(gh):
    """读仓库里累积数据 两融历史数据.csv 的最后一行日期（= 最近一次真实播报的日期）。

    走 contents API（本机 git fetch 被代理拦）。文件不存在返回 ''。
    """
    enc = urllib.parse.quote(CSV_NAME)
    out = run([
        gh, "api", "repos/{}/contents/{}?ref={}".format(REPO, enc, REF),
        "--jq", ".content",
    ])
    if out.returncode != 0:
        msg = (out.stderr or out.stdout).strip()
        # 文件不存在（404）视为从未播报过
        if "404" in msg or "Not Found" in msg:
            return ""
        raise RuntimeError("读取仓库累积数据失败: {}".format(msg[:200]))
    raw = base64.b64decode("".join(out.stdout.split())).decode("utf-8-sig", errors="replace")
    dates = []
    for line in raw.strip().splitlines()[1:]:      # 跳过表头
        cell = line.split(",")[0].strip()
        if len(cell) == 10 and cell[4] == "-":
            dates.append(cell)
    return max(dates) if dates else ""


def is_already_broadcast(gh):
    """该播的播了没。

    判「结果」而非「运行记录」：比较交易所最新两融交易日 与 仓库累积数据最后日期。
    仓库 >= 交易所最新 → 已播报。这样 no_new_data 空跑不会被误认成已播报。
    返回 (bool, 说明)
    """
    latest = fetch_latest_margin_date()
    stored = fetch_repo_last_stored_date(gh)
    if not stored:
        return False, "仓库无累积数据（从未播报过），最新交易日 {}".format(latest)
    if stored >= latest:
        return True, "已播报：仓库最新 {} / 交易所最新 {}".format(stored, latest)
    return False, "未播报：仓库最新 {} / 交易所最新 {}".format(stored, latest)



def gh_dispatch(gh, dry=False):
    cmd = [gh, "workflow", "run", WORKFLOW, "--repo", REPO, "--ref", REF]
    if dry:
        cmd += ["-f", "dry=true"]
    out = run(cmd)
    if out.returncode != 0:
        raise RuntimeError(
            "gh workflow run 失败: {}".format((out.stderr or out.stdout).strip()[:300])
        )


def gh_new_run_id(gh, since_utc, timeout=90):
    """dispatch 后轮询确认真的产生了新运行（防 API 返回成功但 Actions 未启动）。

    since_utc: dispatch 之前的当前时刻；created_at >= 它即视为本次新产生的运行。
    返回 run id；超时未出现抛异常（调用方据此转本机兜底）。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        out = run([
            gh, "api",
            "repos/{}/actions/workflows/{}/runs?per_page=5".format(REPO, WORKFLOW),
            "--jq", ".workflow_runs[] | [.id, .created_at, .event] | @csv",
        ])
        if out.returncode == 0:
            for line in out.stdout.splitlines():
                parts = [p.strip().strip('"') for p in line.split(",")]
                if len(parts) < 3:
                    continue
                try:
                    created = datetime.datetime.fromisoformat(parts[1].replace("Z", "+00:00"))
                except ValueError:
                    continue
                if created >= since_utc:
                    return parts[0]
        time.sleep(10)
    raise RuntimeError("dispatch 后 {}s 内未见新运行（可能 API 假成功）".format(timeout))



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
    parser.add_argument("--ignore-today", action="store_true", help="无视「已播报」检查，强制 dispatch（测试用）")
    parser.add_argument("--local-only", action="store_true", help="跳过检查与 dispatch，直接本机跑流水线（测试用）")
    parser.add_argument("--dry", action="store_true", help="dispatch 时加 dry-run（测试用）")
    parser.add_argument("--check", action="store_true", help="只检查该播的播了没，不触发（排查用）")
    args = parser.parse_args()

    clean_env()
    load_env_local()  # 提前注入 .env.local：dispatch 补位时的飞书 webhook 提醒也需要凭据
    gh = find_gh()
    if not gh:
        log("错误：未找到 gh CLI（{}）".format(GH_CANDIDATES))
        return 2

    log("=== nightly 启动 ignore_today={} local_only={} dry={} check={} ===".format(
        args.ignore_today, args.local_only, args.dry, args.check))

    # 排查开关：只报告状态，不触发任何动作
    if args.check:
        try:
            done, why = is_already_broadcast(gh)
            log("检查结果：{} → {}".format("已播报" if done else "未播报", why))
            return 0 if done else 1
        except Exception as e:
            log("!!! 检查失败: {}".format(e))
            return 2

    # 测试开关：直接本机跑流水线
    if args.local_only:
        try:
            run_local_pipeline()
            log("=== local-only 完成 ===")
            return 0
        except Exception as e:
            log("!!! local-only 失败: {}".format(e))
            return 1

    # 1) 该播的播了没（判「仓库累积数据是否已跟上交易所最新交易日」）
    if not args.ignore_today:
        try:
            done, why = is_already_broadcast(gh)
        except Exception as e:
            # 判据查询失败不拦截，继续尝试 dispatch（宁可重复也别漏；重复由
            # margin_daily.py 的 no_new_data 分支自然消化，不会双推）
            log("查询播报状态失败（继续 dispatch）: {}".format(e))
            done, why = False, ""
        if done:
            log("{}，主链路正常，退出".format(why))
            return 0
        log("{}，进入补位流程".format(why or "状态未知"))

    # 2) 补位：dispatch 到 GitHub Runner 执行，并确认真的跑起来了
    try:
        since = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
        gh_dispatch(gh, dry=args.dry)
        log("已 dispatch 工作流 {}（执行在 GitHub Runner）".format(WORKFLOW))
        try:
            run_id = gh_new_run_id(gh, since, timeout=90)
            log("已确认新运行 id={}".format(run_id))
        except Exception as e:
            # dispatch 返回成功但没产生运行 —— 假成功，转本机兜底
            raise RuntimeError(str(e))
        if not args.dry:
            feishu_notify(
                "【两融播报·补位提醒】GitHub 今日未按时播报，已由本机备用触发器"
                "（计划任务 22:30）代为启动，播报将稍后到达。"
            )
        return 0
    except Exception as e:
        log("dispatch 未生效，转入本机兜底: {}".format(e))

    # 3) 最后兜底：本机跑完整流水线
    try:
        run_local_pipeline()
        feishu_notify(
            "【两融播报·本机兜底】GitHub 侧未能启动，已改由本机直接执行完整流水线并完成播报。"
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
