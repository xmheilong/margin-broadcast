# -*- coding: utf-8 -*-
"""
A股两融数据每日抓取 + 板块两融监控 + ETF两融监控 + 飞书群播报（本地版）

数据源（本环境实测可用）：
- 全市场两融余额：东财 datacenter RPTA_RZRQ_LSHJ（近3年历史）
- 板块融资买入额：东财 datacenter RPTA_WEB_BKJYMXN（行业板块）
- 板块成交额：同花顺行业指数日K stock_board_industry_index_ths（与两融数据同日期，
  盘前亦可用；实时接口 stock_board_industry_summary_ths 作为备源，盘前/未收盘返回 0）
- A股总成交额：腾讯行情 qt.gtimg.cn（上证指数+深证综指，仅收盘后为全天数据，best-effort）
- ETF两融：东财 datacenter RPTA_WEB_RZRQ_GGMX（自带每日收盘价 SPJ）
  - 流通市值(估)：天天基金季度规模锚点 -> 份额阶梯 x 当日收盘价
  - 成交额(估)：腾讯 ifzq 日K成交量 x 当日收盘价
- 推送：飞书自建应用图文消息（主通道，支持图片）；webhook 文字卡片（兜底通道）

数据层（2026-09-23 起）：东财三接口与腾讯K线改走 astock 模块
（from astock import eastmoney_datacenter, tencent_kline；模块由 a-stock-data
生成并内置于 lib/ 目录，开箱即用；内置东财 em_get 限流 + Retry、
腾讯三域名兜底冷却）。等价性已逐字段验证，
akshare / 天天基金 / 腾讯实时收盘判断三处 astock 无对应端点，保留原实现。

口径说明：
- 两融/板块融资买入额为交易所 T+1 发布，脚本取已发布的最新交易日 D；
- 板块成交额取同花顺行业指数 D 日全天成交额（与融资买入额同日期，直接可比）；
- A股总成交额为腾讯实时口径（收盘后运行即为当日全天，与两融日期 D 存在跨日）；
- 板块状态阈值：占比<5% 正常；5%~8% 升温；8%~10% 活跃；>=10% 过热预警。

用法：
    python margin_daily.py            # 正常运行（无新数据时只发提示）
    python margin_daily.py --dry-run  # 生成全部产物但不发飞书
    python margin_daily.py --force    # 即使无新数据也强制走完整播报流程
    python margin_daily.py --rebuild  # 只重建产物、不推送（容器重建后补产物用）
    python margin_daily.py --backfill # 独立回填交易所历史（慢任务，单独跑）

部署（2026-10-20 起，本仓库为唯一真身）：
    - 运行环境：GitHub Actions（ubuntu-latest），cron 每天 16:45（北京时间）
      触发：.github/workflows/broadcast.yml
    - 备用触发器：Cloudflare Worker Cron 同时点调 GitHub API 启动同一工作流
      （cloudflare-worker/ 目录，解决 GitHub cron 偶发延迟）
    - 凭据全部走环境变量（GitHub Secrets）：FEISHU_APP_ID / FEISHU_APP_SECRET /
      FEISHU_CHAT_ID / FEISHU_WEBHOOK_URL，详见 README.md
    - 累积数据（两融历史数据.csv / exchange_mv_history.csv / board_turnover_cache.json）
      随每次运行由 Actions 自动提交回仓库，形成版本化历史
"""
import json
import os
import re
import sys
import time
import traceback
import warnings
from datetime import datetime, timedelta

import requests
import urllib3

warnings.filterwarnings("ignore")
urllib3.disable_warnings()

# ---------------- 路径与常量 ----------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CSV_PATH = os.path.join(BASE_DIR, "两融历史数据.csv")
CACHE_PATH = os.path.join(BASE_DIR, "board_turnover_cache.json")
# 飞书 webhook 兜底通道：地址经环境变量 FEISHU_WEBHOOK_URL 注入
# （GitHub Actions Secrets / 本地 .env），不写入代码库；未配置时自动跳过该通道，
# 仅使用自建应用图文通道（FEISHU_APP_ID/SECRET/CHAT_ID，见 feishu_app.py）。
FEISHU_WEBHOOK = os.environ.get("FEISHU_WEBHOOK_URL", "").strip()

# 市场成交额/总市值监控（替代原 515080 ETF 两融监控）
# - 数据源：沪深交易所官方日度汇总（同源同口径，一致性好）
#     深市 ak.stock_szse_summary(date)   「股票」类 成交金额/总市值/流通市值  (2010 起)
#     沪市 ak.stock_sse_deal_daily(date) 「股票」行 成交金额/市价总值/流通市值  (~2022-03 起)
# - 口径：沪深两市「全部股票」(含B股，权重<0.1%)，与上证指数/深证综指一致
# - 单位：SZSE 元 -> 万亿 (/1e12)；SSE 亿元 -> 万亿 (/1e4)
MKT_CSV_PATH = os.path.join(BASE_DIR, "exchange_mv_history.csv")
MKT_CHART_PATH = os.path.join(BASE_DIR, "A股成交额市值监控.png")
MKT_COLS = ["日期", "成交额(万亿)", "总市值(万亿)", "流通市值(万亿)",
            "沪成交(万亿)", "深成交(万亿)", "覆盖"]

# 监控板块：数据源名称 -> 输出名称（"元件" 输出为 "元器件"）
WATCH_BOARDS = [
    ("半导体", "半导体"),
    ("元件", "元器件"),
    ("通信设备", "通信设备"),
    ("软件开发", "软件开发"),
    ("电池", "电池"),
]

THRESHOLD_TEXT = "判断标准：占比<5% 正常｜5%~8% 升温｜8%~10% 活跃｜≥10% 过热预警"

MARKET_HISTORY_ROWS = 800   # 主图趋势窗口（交易日，约3年）

# ---------------- astock 数据层 ----------------
# 云端自包含：astock shim 与真身都在同目录 lib/ 下，无 D:\ 绝对路径依赖。
# NO_PROXY='*'：国内官方站点直连（skill 推荐配置），飞书推送自行管理 trust_env 不受影响。
sys.path.insert(0, os.path.join(BASE_DIR, "lib"))
os.environ["NO_PROXY"] = "*"
from astock import eastmoney_datacenter  # noqa: E402
import akshare as ak  # noqa: E402  （交易所官方日度汇总，用于成交额/总市值）

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"),
}
MAX_RETRY = 3


# ---------------- 通用请求 ----------------
def _http_get(url, referer=None, timeout=25, use_proxy=True):
    headers = dict(HEADERS)
    if referer:
        headers["Referer"] = referer
    session = requests.Session()
    session.trust_env = use_proxy
    resp = session.get(url, headers=headers, timeout=timeout, verify=False)
    resp.raise_for_status()
    return resp


def get_json(url, referer=None, timeout=25):
    """GET JSON：先走系统代理，失败则直连兜底，各重试 MAX_RETRY 次。"""
    last_exc = None
    for use_proxy in (True, False):
        for i in range(MAX_RETRY):
            try:
                resp = _http_get(url, referer, timeout, use_proxy=use_proxy)
                return resp.json()
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"请求失败(代理+直连均已重试): {url[:80]}... -> {last_exc!r}")


def get_text(url, referer=None, timeout=25):
    last_exc = None
    for use_proxy in (True, False):
        for i in range(MAX_RETRY):
            try:
                resp = _http_get(url, referer, timeout, use_proxy=use_proxy)
                return resp.text
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"请求失败: {url[:80]}... -> {last_exc!r}")


def clear_proxy_env():
    saved = {}
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
              "ALL_PROXY", "all_proxy"):
        if k in os.environ:
            saved[k] = os.environ.pop(k)
    return saved


def restore_proxy_env(saved):
    os.environ.update(saved)


def yi(v):
    if v is None:
        return None
    return round(float(v) / 1e8, 2)


def pct(a, b):
    if not a or not b:
        return None
    return round(a / b * 100, 2)


# ---------------- 市场两融 ----------------
def fetch_market():
    """全市场两融余额近3年历史。返回 (latest, prev, df_all)。走 astock（em_get 限流）。"""
    import pandas as pd

    rows = eastmoney_datacenter("RPTA_RZRQ_LSHJ", page_size=MARKET_HISTORY_ROWS,
                                sort_columns="dim_date", sort_types="-1")
    if len(rows) < 2:
        raise RuntimeError("两融余额历史数据不足两条")
    rows.sort(key=lambda r: r["DIM_DATE"])
    df = pd.DataFrame([{
        "日期": str(r["DIM_DATE"])[:10],
        "融资余额(亿元)": yi(r.get("RZYE")),
        "融券余额(亿元)": yi(r.get("RQYE")),
        "两融余额(亿元)": yi(r.get("RZRQYE")),
        "流通市值(亿元)": yi(r.get("LTSZ")),
    } for r in rows])

    def norm(r):
        return {"date": str(r["DIM_DATE"])[:10],
                "rzye": yi(r.get("RZYE")), "rqye": yi(r.get("RQYE")),
                "rzrqye": yi(r.get("RZRQYE")), "rzmre": yi(r.get("RZMRE")),
                "rzyezb": round(r.get("RZYEZB"), 2) if r.get("RZYEZB") is not None else None}

    return norm(rows[-1]), norm(rows[-2]), df


# ---------------- 板块两融 ----------------
def fetch_board_margin():
    rows = eastmoney_datacenter("RPTA_WEB_BKJYMXN", page_size=500,
                                sort_columns="FIN_NETBUY_AMT", sort_types="-1",
                                filter_str='(BOARD_TYPE_CODE="005")')
    if not rows:
        raise RuntimeError("板块两融数据为空")
    dates = sorted({str(r["TRADE_DATE"])[:10] for r in rows})
    trade_date = dates[-1]
    latest = {r["BOARD_NAME"]: yi(r.get("FIN_BUY_AMT"))
              for r in rows if str(r["TRADE_DATE"])[:10] == trade_date}
    latest = {k: v for k, v in latest.items() if v is not None}
    return trade_date, latest


def fetch_ths_turnover():
    import akshare as ak

    df = ak.stock_board_industry_summary_ths()
    name_col = "板块"
    amt_col = next(c for c in df.columns if "成交额" in str(c))
    out = {}
    for _, r in df.iterrows():
        try:
            out[str(r[name_col]).strip()] = round(float(r[amt_col]), 2)
        except (TypeError, ValueError):
            continue
    return out


def fetch_ths_board_amounts(board_names, trade_date):
    """同花顺行业指数日K：取与两融数据同日期 D 的全天板块成交额。

    返回 {板块名: 亿元}。注意 日期 列为 datetime.date 对象，需先转 str 再过滤；
    end_date 含当天盘前时接口偶尔丢最后一行，故用重试 + 宽窗口。
    """
    import akshare as ak

    start = (datetime.strptime(trade_date, "%Y-%m-%d") - timedelta(days=7)).strftime("%Y%m%d")
    end = (datetime.now() + timedelta(days=1)).strftime("%Y%m%d")
    out = {}
    for name in board_names:
        for attempt in range(2):
            try:
                df = ak.stock_board_industry_index_ths(symbol=name, start_date=start, end_date=end)
                d = df.copy()
                d["日期"] = d["日期"].astype(str)
                row = d[d["日期"] == trade_date]
                if len(row):
                    v = float(row["成交额"].iloc[0])
                    if v > 0:
                        out[name] = round(v / 1e8, 2)
                break
            except Exception:  # noqa: BLE001
                if attempt == 0:
                    time.sleep(1.5)
    return out


def fetch_a_turnover_tencent():
    """沪深两市成交额（腾讯完整行情）。

    仅当行情时间戳为当日且已收盘(>=15:00)时采用：收盘后字段[37]为全天成交额；
    盘中/盘前返回 None，避免用半日成交额算出失真占比。
    """
    total = 0.0
    ok_count = 0
    today = datetime.now().strftime("%Y%m%d")
    for code in ("sh000001", "sz399106"):
        try:
            resp = _http_get(f"https://qt.gtimg.cn/q={code}", timeout=15, use_proxy=False)
            resp.encoding = "gbk"
            fields = resp.text.split('"')[1].split("~")
            ts = fields[30] if len(fields) > 37 else ""
            amount = float(fields[37]) * 1e4  # 成交额（万元 -> 元）
            if amount > 0 and ts.startswith(today) and ts[8:12] >= "1500":
                total += amount
                ok_count += 1
        except Exception:  # noqa: BLE001
            continue
    return yi(total) if ok_count == 2 else None


def board_status(ratio):
    if ratio is None:
        return "数据缺失"
    if ratio >= 10:
        return "过热"
    if ratio >= 8:
        return "活跃"
    if ratio >= 5:
        return "升温"
    return "正常"


def match_turnover(name, ths_map):
    if name in ths_map:
        return ths_map[name]
    for k, v in ths_map.items():
        if k.startswith(name) or name.startswith(k) or name in k or k in name:
            return v
    return None


# ---------------- 市场成交额 / 总市值（沪深交易所官方日度汇总） ----------------
from functools import lru_cache


@lru_cache(maxsize=1)
def _trade_days():
    """交易日集合 {'YYYY-MM-DD'}（新浪日历）。"""
    c = ak.tool_trade_date_hist_sina()
    return set(c["trade_date"].astype(str))


def _num(x):
    try:
        v = float(x)
    except Exception:  # noqa: BLE001
        return None
    return None if v != v else v


def _szse_row(df, key):
    sub = df[df["证券类别"] == key]
    if not len(sub):
        return None
    return (sub.iloc[0] if len(sub) == 1 else sub.sum(numeric_only=True)).to_dict()


def fetch_szse_market(date):
    """深市「股票」类：返回 (成交万亿, 总市值万亿, 流通万亿) 或 None。单位元。"""
    d = ak.stock_szse_summary(date=date)
    if "证券类别" not in d.columns:
        return None
    r = _szse_row(d, "股票")
    if r is None:
        return None
    a, m, f = _num(r.get("成交金额")), _num(r.get("总市值")), _num(r.get("流通市值"))
    if a is None or m is None:
        return None
    return a / 1e12, m / 1e12, (f or 0) / 1e12


def fetch_sse_market(date):
    """沪市「股票」行：返回 (成交万亿, 总市值万亿, 流通万亿) 或 None。单位亿元。"""
    d = ak.stock_sse_deal_daily(date=date)
    if "单日情况" not in d.columns or "股票" not in d.columns:
        return None
    g = d.set_index("单日情况")

    def gv(row):
        if row not in g.index:
            return None
        try:
            return _num(g.loc[row, "股票"])
        except Exception:  # noqa: BLE001
            return None

    a, m, f = gv("成交金额"), gv("市价总值"), gv("流通市值")
    if a is None or m is None:
        return None
    return a / 1e4, m / 1e4, (f or 0) / 1e4


def _retry_market(fn, date, tries=3):
    last = None
    for k in range(tries):
        try:
            return fn(date), None
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(0.5 * (k + 1))
    return None, repr(last)


def fetch_exchange_market(date):
    """合并沪深两市。date 'YYYY-MM-DD'。返回记录 dict 或 None（非交易日/无数据）。"""
    ymd = date.replace("-", "")
    sse, _e1 = _retry_market(fetch_sse_market, ymd)
    szse, _e2 = _retry_market(fetch_szse_market, ymd)
    if sse is None and szse is None:
        return None
    amt = (sse[0] if sse else 0) + (szse[0] if szse else 0)
    mv = (sse[1] if sse else 0) + (szse[1] if szse else 0)
    fmv = (sse[2] if sse else 0) + (szse[2] if szse else 0)
    cover = "沪深" if (sse and szse) else ("沪" if sse else "深")
    return {"日期": date, "成交额(万亿)": round(amt, 4), "总市值(万亿)": round(mv, 4),
            "流通市值(万亿)": round(fmv, 4),
            "沪成交(万亿)": round(sse[0], 4) if sse else None,
            "深成交(万亿)": round(szse[0], 4) if szse else None, "覆盖": cover}



def backfill_exchange_history(min_rows=60, batch=150, lookback_days=1600):
    """回填 exchange_mv_history.csv 历史（云端自愈用，**独立慢任务**）。

    云端容器重建后该文件会回到上传初态甚至丢失；若历史行数不足，
    「成交额/总市值」监控图会退化成单点（看起来像空图）。

    注意：单日取数约 8s（含重试），**绝不能放进播报主流程**。
    本函数由服务端的独立后台线程调用，每次补一批，可反复调用直到补齐。

    返回 (补齐条数, 备注)。
    """
    import pandas as pd

    try:
        cal = sorted(_trade_days())
    except Exception as exc:  # noqa: BLE001
        return 0, f"回填跳过（交易日历获取失败: {exc!r}）"

    if os.path.exists(MKT_CSV_PATH):
        try:
            hist = pd.read_csv(MKT_CSV_PATH, encoding="utf-8-sig")
            hist["日期"] = hist["日期"].astype(str)
        except Exception:  # noqa: BLE001
            hist = pd.DataFrame(columns=MKT_COLS)
    else:
        hist = pd.DataFrame(columns=MKT_COLS)

    if len(hist) >= min_rows:
        return 0, ""
    have = set(hist["日期"].tolist())

    # 目标区间：最近 lookback_days 个自然日内的交易日
    cutoff = (datetime.now() - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    # 归一化历史里的日期，避免格式差异导致误判缺失
    have = {str(d)[:10] for d in have}
    targets = [d for d in cal if d >= cutoff and d[:10] not in have]
    if not targets:
        return 0, ""
    # 从最近往回补（最新数据最有用）
    targets = list(reversed(targets))[:batch]

    added, new_rows = 0, []
    for ds in targets:
        try:
            r = fetch_exchange_market(ds)
        except Exception:  # noqa: BLE001
            r = None
        if r and r.get("总市值(万亿)"):
            new_rows.append(r)
            added += 1
        time.sleep(0.2)  # 限速，避免被交易所限流
    if not new_rows:
        return 0, ""

    for c in MKT_COLS:
        if c not in hist.columns:
            hist[c] = None
    hist = pd.concat([hist, pd.DataFrame(new_rows)], ignore_index=True)
    hist = hist.drop_duplicates(subset=["日期"], keep="last")
    hist = hist.sort_values("日期").reset_index(drop=True)
    hist.to_csv(MKT_CSV_PATH, index=False, encoding="utf-8-sig")
    print(f"[backfill] 成交额市值历史补齐 {added} 条（现有 {len(hist)} 条）", file=sys.stderr)
    return added, f"历史已补至 {len(hist)} 条"


def fetch_market_monitor(trade_date, max_back=8):
    """市场成交额/总市值/比值 全流程。

    取最近一个「沪深」全覆盖交易日（当日未发布则回溯）。返回 (DataFrame, 备注, 快照)。
    DataFrame 列：日期, 成交额(万亿), 总市值(万亿), 流通市值(万亿), 比值(%)
    """
    import pandas as pd
    cal = _trade_days()
    d0 = datetime.strptime(trade_date, "%Y-%m-%d")
    rec, note = None, ""
    tried = []
    for i in range(max_back):
        ds = (d0 - timedelta(days=i)).strftime("%Y-%m-%d")
        if ds not in cal:
            continue
        tried.append(ds)
        r = fetch_exchange_market(ds)
        if r and r["覆盖"] == "沪深":
            rec = r
            if ds != trade_date:
                note = f"市场数据取 {ds}（{trade_date} 未发布）"
            break
    if rec is None:  # 部分覆盖兜底
        for ds in tried:
            r = fetch_exchange_market(ds)
            if r:
                rec = r
                note = f"市场数据仅部分覆盖（{ds} {r['覆盖']}）"
                break
    if rec is None:
        raise RuntimeError(f"沪深交易所汇总未获取到（{trade_date} 及前 {max_back} 日）")

    # 累积历史 CSV（按日期去重合并）
    if os.path.exists(MKT_CSV_PATH):
        hist = pd.read_csv(MKT_CSV_PATH, encoding="utf-8-sig")
        hist["日期"] = hist["日期"].astype(str)
    else:
        hist = pd.DataFrame(columns=MKT_COLS)
    for c in MKT_COLS:
        if c not in hist.columns:
            hist[c] = None
    hist = hist[hist["日期"] != rec["日期"]]
    hist = pd.concat([hist, pd.DataFrame([rec])], ignore_index=True)
    hist = hist.sort_values("日期").reset_index(drop=True)
    hist.to_csv(MKT_CSV_PATH, index=False, encoding="utf-8-sig")

    df = hist.copy()
    df["比值(%)"] = (pd.to_numeric(df["成交额(万亿)"], errors="coerce")
                   / pd.to_numeric(df["总市值(万亿)"], errors="coerce") * 100).round(4)
    df = df[["日期", "成交额(万亿)", "总市值(万亿)", "流通市值(万亿)", "比值(%)"]]
    df["成交额(万亿)"] = pd.to_numeric(df["成交额(万亿)"], errors="coerce")
    df["总市值(万亿)"] = pd.to_numeric(df["总市值(万亿)"], errors="coerce")
    df["流通市值(万亿)"] = pd.to_numeric(df["流通市值(万亿)"], errors="coerce")

    snap = {
        "date": rec["日期"],
        "total_mv": rec["总市值(万亿)"],
        "float_mv": rec["流通市值(万亿)"],
        "turnover": rec["成交额(万亿)"],
        "ratio_pct": round(rec["成交额(万亿)"] / rec["总市值(万亿)"] * 100, 4),
    }
    return df, note, snap



# ---------------- 产物：CSV / Excel / txt ----------------
CSV_COLUMNS = ["日期", "融资余额(亿元)", "融券余额(亿元)", "两融余额(亿元)",
               "两融余额较上日变化(亿元)", "融资买入额(亿元)",
               "融资余额占流通市值比(%)", "融资买入额占A股成交额比(%)"]


def append_csv(market, chg_yi, rzmr_ratio):
    import pandas as pd

    row = {
        "日期": market["date"],
        "融资余额(亿元)": market["rzye"],
        "融券余额(亿元)": market["rqye"],
        "两融余额(亿元)": market["rzrqye"],
        "两融余额较上日变化(亿元)": chg_yi,
        "融资买入额(亿元)": market["rzmre"],
        "融资余额占流通市值比(%)": market["rzyezb"],
        "融资买入额占A股成交额比(%)": rzmr_ratio,
    }
    if os.path.exists(CSV_PATH):
        df = pd.read_csv(CSV_PATH, encoding="utf-8-sig")
    else:
        df = pd.DataFrame(columns=CSV_COLUMNS)
    df = df[df["日期"] != market["date"]]
    df = pd.concat([df, pd.DataFrame([row])], ignore_index=True)
    df = df.sort_values("日期").reset_index(drop=True)
    df.to_csv(CSV_PATH, index=False, encoding="utf-8-sig")
    return df


def save_excel(market, chg_yi, chg_pct, rzmr_ratio, boards, trade_date, mkt_df=None,
               ltsz_ratio=None):
    import pandas as pd

    path = os.path.join(BASE_DIR, f"两融快照_{trade_date}.xlsx")
    mkt = pd.DataFrame([{
        "交易日期": market["date"],
        "两融余额(亿元)": market["rzrqye"],
        "较上日变化(亿元)": chg_yi,
        "较上日变化(%)": chg_pct,
        "融资余额(亿元)": market["rzye"],
        "融资余额占两融余额比(%)": pct(market["rzye"] * 1e8, market["rzrqye"] * 1e8),
        "融券余额(亿元)": market["rqye"],
        "两融余额占流通市值比(%)": ltsz_ratio,
        "融资买入额(亿元)": market["rzmre"],
        "融资买入额占A股成交额比(%)": rzmr_ratio,
    }])
    bdf = pd.DataFrame([{
        "板块": b["out_name"], "融资买入额(亿元)": b["fin_buy"], "成交额(亿元)": b["turnover"],
        "融资买入占成交额比(%)": b["ratio"], "状态": b["status"],
    } for b in boards])
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        mkt.to_excel(writer, sheet_name="市场两融", index=False)
        bdf.to_excel(writer, sheet_name="板块监控", index=False)
        for name, widths in (("板块监控", [12, 18, 14, 22, 10]),
                             ("市场两融", [12, 14, 16, 14, 14, 20, 14, 22, 14, 24])):
            if name in writer.sheets:
                ws = writer.sheets[name]
                for col, w in zip("ABCDEFGHIJ", widths):
                    ws.column_dimensions[col].width = w
        if mkt_df is not None and len(mkt_df):
            mcols = ["日期", "总市值(万亿)", "流通市值(万亿)", "成交额(万亿)", "比值(%)"]
            xl = mkt_df[mcols].tail(1200).copy()
            xl.columns = ["日期", "总市值(万亿)", "流通市值(万亿)", "成交额(万亿)", "成交额/总市值(%)"]
            xl.to_excel(writer, sheet_name="成交额市值", index=False)
            ws = writer.sheets["成交额市值"]
            for col, w in zip("ABCDEF", [12, 14, 16, 10, 14, 18]):
                ws.column_dimensions[col].width = w
    return path


def save_txt(boards, trade_date):
    y, m, d = trade_date.split("-")
    lines = [f"【两融板块监控 - {int(y)}年{int(m)}月{int(d)}日】"]
    for b in boards:
        if b["ratio"] is None:
            fin = b["fin_buy"] if b["fin_buy"] is not None else "数据缺失"
            lines.append(f"{b['out_name']} | 融资买入: {fin}亿 | 成交额: 数据缺失"
                         f" | 占比: 数据缺失 | 状态: 数据缺失")
        else:
            turnover = b["turnover"] if b["turnover"] is not None else "数据缺失"
            lines.append(f"{b['out_name']} | 融资买入: {b['fin_buy']}亿 | 成交额: {turnover}亿"
                         f" | 占比: {b['ratio']}% | 状态: {b['status']}")
    hot = [b["out_name"] for b in boards if b["status"] == "过热"]
    lines.append(f"今日触发过热预警的板块：{'、'.join(hot) if hot else '无'}")
    lines.append(THRESHOLD_TEXT)
    path = os.path.join(BASE_DIR, f"两融板块监控_{trade_date}.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return path, "\n".join(lines)


# ---------------- 产物：图表 ----------------
def _setup_light_style():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager

    # 中文字体探测：Windows(微软雅黑/SimHei) -> Linux 沙箱(Noto/文泉驿/思源)
    # 云端沙箱无 Windows 字体，缺此回退会导致图中中文全变方框。
    candidates = ["Microsoft YaHei", "SimHei", "Noto Sans CJK SC",
                  "Noto Sans CJK JP", "Noto Sans SC", "Source Han Sans SC",
                  "WenQuanYi Zen Hei", "WenQuanYi Micro Hei",
                  "AR PL UMing CN", "Droid Sans Fallback"]
    chosen = None
    for fname in candidates:
        try:
            font_manager.findfont(fname, fallback_to_default=False)
            chosen = fname
            break
        except Exception:  # noqa: BLE001
            continue
    if chosen is None:
        # 再扫一遍已安装字体文件，找任一含 CJK 的
        for fp in font_manager.findSystemFonts():
            low = os.path.basename(fp).lower()
            if any(k in low for k in ("cjk", "hei", "song", "kai", "ming", "yahei", "noto")):
                try:
                    font_manager.fontManager.addfont(fp)
                    chosen = font_manager.FontProperties(fname=fp).get_name()
                    break
                except Exception:  # noqa: BLE001
                    continue
    if chosen:
        plt.rcParams["font.sans-serif"] = [chosen]
        print(f"[font] 使用中文字体: {chosen}", file=sys.stderr)
    else:
        print("[font] 警告：未找到中文字体，图中中文可能显示为方框", file=sys.stderr)
    plt.rcParams["axes.unicode_minus"] = False
    return plt


def make_chart(df_all, market, chg_yi, chg_pct, boards, trade_date):
    """主播报图（参考用户提供的样式）：KPI 头 + 近3年融资/融券双轴趋势 + 占流通市值比面积图 + 板块柱状图。"""
    plt = _setup_light_style()

    fig = plt.figure(figsize=(12.5, 10.4), dpi=110, facecolor="white")
    ax_kpi = fig.add_axes([0, 0.905, 1, 0.09]); ax_kpi.axis("off")
    ax_trend = fig.add_axes([0.07, 0.53, 0.88, 0.33])
    ax_area = fig.add_axes([0.07, 0.29, 0.88, 0.19])
    ax_bar = fig.add_axes([0.07, 0.05, 0.88, 0.19])

    fig.suptitle("A股两融数据汇总", color="#263238", fontsize=16,
                 fontweight="bold", x=0.05, ha="left", y=0.995)

    fin_ratio = pct(market["rzye"], market["rzrqye"])
    rzrq_ltsz = df_all["两融余额(亿元)"].iloc[-1] / df_all["流通市值(亿元)"].iloc[-1] * 100 \
        if df_all["流通市值(亿元)"].iloc[-1] else None

    # KPI 头（两行，参考附图）
    ax_kpi.text(0.05, 0.56, f"数据日期 {trade_date}", fontsize=12, fontweight="bold",
                color="#263238", transform=ax_kpi.transAxes)
    ax_kpi.text(0.36, 0.56, f"两融余额 {market['rzrqye']:,.0f}亿", fontsize=12,
                color="#263238", transform=ax_kpi.transAxes)
    chg_s = f"较上日 {chg_yi:+.0f}亿 / {chg_pct:+.2f}%" if chg_pct is not None else f"较上日 {chg_yi:+.0f}亿"
    ax_kpi.text(0.62, 0.56, chg_s, fontsize=12,
                color="#c0392b" if (chg_yi or 0) >= 0 else "#27ae60", transform=ax_kpi.transAxes)
    ax_kpi.text(0.05, 0.12, f"融资余额占比 {fin_ratio}%", fontsize=12, color="#263238",
                transform=ax_kpi.transAxes)
    ax_kpi.text(0.36, 0.12, f"融券余额 {market['rqye']:,.0f}亿", fontsize=12,
                color="#263238", transform=ax_kpi.transAxes)
    ax_kpi.text(0.62, 0.12, f"两融余额占流通市值 {rzrq_ltsz:.2f}%" if rzrq_ltsz else "两融余额占流通市值 —",
                fontsize=12, color="#263238", transform=ax_kpi.transAxes)

    # 趋势图：绿=融资余额(左)，红=融券余额(右)
    t = df_all
    days = [s[2:] for s in t["日期"]]
    x = range(len(t))
    ax_trend.plot(x, t["融资余额(亿元)"], color="#1b9e77", lw=1.6, label="融资余额(亿)")
    ax_trend.set_ylabel("融资余额(亿)", color="#1b9e77")
    ax_trend.tick_params(axis="y", labelcolor="#1b9e77")
    ax2 = ax_trend.twinx()
    ax2.plot(x, t["融券余额(亿元)"], color="#d62728", lw=1.4, label="融券余额(亿)")
    ax2.set_ylabel("融券余额(亿)", color="#d62728")
    ax2.tick_params(axis="y", labelcolor="#d62728")
    step = max(len(t) // 10, 1)
    tick_idx = sorted(set(list(x[::step]) + [len(t) - 1]))
    ax_trend.set_xticks([x[i] for i in tick_idx])
    ax_trend.set_xticklabels([days[i] for i in tick_idx], fontsize=9, color="#546e7a")
    ax_trend.set_title(f"两融余额趋势（近{len(t)}个交易日） 绿=融资余额 红=融券余额",
                       color="#37474f", fontsize=12)
    for spine in ax_trend.spines.values():
        spine.set_color("#cfd8dc")
    ax_trend.grid(color="#eceff1", lw=0.8)
    l1, la1 = ax_trend.get_legend_handles_labels()
    l2, la2 = ax2.get_legend_handles_labels()
    ax_trend.legend(l1 + l2, la1 + la2, loc="upper left", fontsize=9, framealpha=0.2)

    # 占比面积图：两融余额占流通市值比
    ratio_series = (t["两融余额(亿元)"] / t["流通市值(亿元)"] * 100).round(3)
    ax_area.fill_between(x, ratio_series, color="#4c96f7", alpha=0.75)
    ax_area.plot(x, ratio_series, color="#1e6fd9", lw=1.0)
    ax_area.set_ylabel("占比(%)", color="#37474f")
    ax_area.set_title("两融余额占A股流通市值比例", color="#37474f", fontsize=12)
    ax_area.set_xticks([x[i] for i in tick_idx])
    ax_area.set_xticklabels([days[i] for i in tick_idx], fontsize=9, color="#546e7a")
    for spine in ax_area.spines.values():
        spine.set_color("#cfd8dc")
    ax_area.grid(color="#eceff1", lw=0.8)
    ymin = float(ratio_series.min()) if len(ratio_series) else 0
    ymax = float(ratio_series.max()) if len(ratio_series) else 1
    pad = max((ymax - ymin) * 0.15, 0.1)
    ax_area.set_ylim(max(ymin - pad, 0), ymax + pad)

    # 板块柱状图
    names = [b["out_name"] for b in boards]
    ratios = [b["ratio"] if b["ratio"] is not None else 0 for b in boards]
    cmap = {"正常": "#26a69a", "升温": "#ffca28", "活跃": "#ff7043", "过热": "#ef5350", "数据缺失": "#90a4ae"}
    colors = [cmap.get(b["status"], "#90a4ae") for b in boards]
    bars = ax_bar.bar(names, ratios, color=colors, width=0.55)
    for bar, b in zip(bars, boards):
        label = f"{b['ratio']}%" if b["ratio"] is not None else "缺失"
        ax_bar.text(bar.get_x() + bar.get_width() / 2, bar.get_height() + 0.12,
                    label, ha="center", color="#37474f", fontsize=10, fontweight="bold")
    ax_bar.axhline(10, color="#ef5350", lw=1, ls=":", alpha=0.9)
    ax_bar.axhline(5, color="#26a69a", lw=1, ls=":", alpha=0.9)
    ax_bar.set_ylim(0, max(max(ratios, default=1) * 1.35, 4))
    ax_bar.set_title("板块融资买入额 / 板块成交额（%）", color="#37474f", fontsize=12)
    ax_bar.tick_params(colors="#37474f", labelsize=11)
    for spine in ax_bar.spines.values():
        spine.set_color("#cfd8dc")
    ax_bar.grid(axis="y", color="#eceff1", lw=0.8)
    ax_bar.text(0.995, 0.97, THRESHOLD_TEXT, transform=ax_bar.transAxes,
                ha="right", va="top", fontsize=9, color="#78909c")

    path = os.path.join(BASE_DIR, "margin_chart.png")
    fig.savefig(path, facecolor="white")
    plt.close(fig)
    return path


def make_market_chart(mkt_df, notes="", window=None, sub_window=None, split_date=None):
    """A股 总市值 / 成交额 / 成交额占比 —— 三条线同框、刻度为真实读数。

    刻度方案（三条线量级差 4 个数量级，必须各自独立刻度才读得出）：
      左轴      = A股总市值(万亿)        —— 红
      右轴      = A股成交额(万亿)        —— 蓝
      右外轴    = 成交额/总市值(%)       —— 橙（刻度区间仅覆盖该指标自身范围，
                                            因此不会被万亿量级压成直线）

    三条线画在同一 ax 里（同一时间轴、同框相交），三个刻度带各自标色、互不干扰。
    X 轴唯一并由 set_xlim 锁死 -> 左右严格对齐。

    与 v1「三Y轴」的区别：v1 三个轴都铺满全幅、占比与万亿共用同一纵向比例，
    导致占比被压成贴底边直线；此版给占比独立刻度区间后，它能在全幅内正常波动。
    """
    plt = _setup_light_style()
    import pandas as pd
    from matplotlib.lines import Line2D

    d = mkt_df.copy()
    for c in ("成交额(万亿)", "总市值(万亿)", "流通市值(万亿)"):
        if c in d.columns:
            d[c] = pd.to_numeric(d[c], errors="coerce")
    if "比值(%)" not in d.columns:
        d["比值(%)"] = (d["成交额(万亿)"] / d["总市值(万亿)"] * 100).round(4)
    if "日期" in d.columns:
        d["日期"] = d["日期"].astype(str)
    d = d[d["总市值(万亿)"].notna()].reset_index(drop=True)
    if window:
        d = d.tail(window).reset_index(drop=True)
    if not len(d):
        return None, None

    last = d.iloc[-1]
    days = [str(s)[2:] for s in d["日期"]]
    x = list(range(len(d)))
    n = len(d)

    mv = d["总市值(万亿)"]
    am = d["成交额(万亿)"]
    rt = d["比值(%)"]
    COL_MV, COL_AM, COL_RT = "#c0392b", "#1e6fd9", "#e67e22"

    fig = plt.figure(figsize=(15.6, 7.8), dpi=115, facecolor="white")
    fig.suptitle("A股 总市值 / 成交额 / 成交额占比 监控", color="#263238", fontsize=15,
                 fontweight="bold", x=0.055, ha="left", va="top", y=0.995)
    amt_last = last.get("成交额(万亿)")
    r_last = last.get("比值(%)")
    fmv_last = last.get("流通市值(万亿)")
    ax_kpi = fig.add_axes([0.055, 0.865, 0.90, 0.075]); ax_kpi.axis("off")
    ax_kpi.text(0.0, 0.92, f"数据日期 {last['日期']}", fontsize=11, fontweight="bold",
                color="#263238", transform=ax_kpi.transAxes)
    ax_kpi.text(0.28, 0.92, f"总市值 {last['总市值(万亿)']:.2f} 万亿", fontsize=11.5,
                color=COL_MV, transform=ax_kpi.transAxes)
    ax_kpi.text(0.52, 0.92,
                f"成交额 {amt_last:.2f} 万亿" if amt_last == amt_last and amt_last is not None else "成交额 —",
                fontsize=11.5, color=COL_AM, transform=ax_kpi.transAxes)
    ax_kpi.text(0.75, 0.92,
                f"成交额占比 {r_last:.3f}%" if r_last == r_last and r_last is not None else "成交额占比 —",
                fontsize=11.5, color=COL_RT, transform=ax_kpi.transAxes)
    ax_kpi.text(0.0, 0.12,
                f"流通市值 {fmv_last:.2f} 万亿" if fmv_last == fmv_last and fmv_last is not None else "流通市值 —",
                fontsize=10.5, color="#78909c", transform=ax_kpi.transAxes)
    ax_kpi.text(0.28, 0.12,
                f"区间 {str(d['日期'].iloc[0])} ~ {str(d['日期'].iloc[-1])}（{n} 个交易日）",
                fontsize=10, color="#90a4ae", transform=ax_kpi.transAxes)

    # 主图：左=总市值，右=成交额，右外=占比
    # 主图右边界收窄到 0.745，把 0.755~0.98 右侧带状区留给「均值/中位数」参考线标签，
    # 避免标签压在最新行情（曲线右端）上 —— 用户 2026-10-01 要求。
    ax = fig.add_axes([0.078, 0.095, 0.745, 0.755])

    # 占比轴：右外，独立刻度区间
    axr = ax.twinx()
    axr.spines["right"].set_position(("axes", 1.085))
    axr.spines["right"].set_color(COL_RT)
    axr.spines["top"].set_visible(False)
    axr.spines["left"].set_visible(False)
    axr.spines["bottom"].set_visible(False)

    # ---- 每条线用各自轴的量程，做到"同框相交、各自可读" ----
    def pad_range(s, pad_frac=0.08):
        v = pd.to_numeric(s, errors="coerce").dropna()
        lo, hi = float(v.min()), float(v.max())
        pad = (hi - lo) * pad_frac
        # 占比轴最小值不为 0，下界压到 0 更符合直觉且省空间
        lo2 = lo - pad
        return (0.0 if lo2 < 0 else lo2), hi + pad

    mv_lo, mv_hi = pad_range(mv)
    am_lo, am_hi = pad_range(am)
    rt_lo, rt_hi = pad_range(rt, pad_frac=0.10)

    ax.plot(x, mv, color=COL_MV, lw=1.7, zorder=5)
    ax.set_ylabel("A股总市值(万亿)", color=COL_MV, fontsize=10)
    ax.tick_params(axis="y", labelcolor=COL_MV, labelsize=9)
    ax.set_ylim(mv_lo, mv_hi)

    ax2 = ax.twinx()
    ax2.plot(x, am, color=COL_AM, lw=1.15, zorder=4, alpha=0.92)
    ax2.set_ylabel("A股成交额(万亿)", color=COL_AM, fontsize=10)
    ax2.tick_params(axis="y", labelcolor=COL_AM, labelsize=9)
    ax2.set_ylim(am_lo, am_hi)
    ax2.spines["right"].set_color(COL_AM)
    ax2.spines["top"].set_visible(False)

    axr.plot(x, rt, color=COL_RT, lw=1.5, zorder=6)
    axr.set_ylabel("成交额/总市值(%)", color=COL_RT, fontsize=10)
    axr.tick_params(axis="y", labelcolor=COL_RT, labelsize=9)
    axr.set_ylim(rt_lo, rt_hi)

    # ---- 成交额÷总市值的均值线 / 中位数线（参照基准）----
    # 两条参考线贯穿全图（读数值用），但**文字标签统一放到图右侧留白带**（x = n+0.6，
    # 主图 xlim 上限为 n），不再压在曲线右端；标注的横坐标随各自 y 值与线对齐。
    rt_med = rt_mean = None
    if rt.notna().any():
        rr = rt.dropna()
        rt_mean = float(rr.mean())
        rt_med = float(rr.median())
        x_lab = n + 0.6
        # 中位数：灰蓝点划线（更稳健的参照）
        axr.axhline(rt_med, color="#546e7a", lw=1.0, ls="-.", alpha=0.85, zorder=3)
        # 均值：橙色虚线
        axr.axhline(rt_mean, color=COL_RT, lw=1.0, ls="--", alpha=0.85, zorder=3)
        # 两条线只差约 0.19pp，标签会重叠；按 y 值上下排开（上=高值，下=低值）
        for yv, lb, lc in sorted(
                [(rt_mean, f"均值 {rt_mean:.3f}%", COL_RT),
                 (rt_med, f"中位数 {rt_med:.3f}%", "#37474f")],
                key=lambda t: -t[0]):
            axr.annotate(lb, xy=(x_lab, yv), fontsize=8, color=lc,
                         ha="left", va="center", zorder=7, annotation_clip=False,
                         bbox=dict(boxstyle="round,pad=0.18", fc="white", ec=lc,
                                   lw=0.6, alpha=0.92))
    am_mean = float(am.dropna().mean())
    ax2.axhline(am_mean, color=COL_AM, lw=0.8, ls="--", alpha=0.45, zorder=3)

    # ---- X 轴：唯一，左右严格对齐 ----
    nticks = min(11, n)
    idx = sorted(set(round(i * (n - 1) / (nticks - 1)) for i in range(nticks))) if n > 1 else [0]
    ax.set_xticks([x[i] for i in idx])
    ax.set_xticklabels([days[i] for i in idx], fontsize=9, color="#546e7a")
    ax.set_xlim(-1, n)
    ax.set_axisbelow(True)
    ax.grid(axis="y", color="#eceff1", lw=0.8)
    for sp in ax.spines.values():
        sp.set_color("#cfd8dc")

    # 图例：整体移到图右侧留白带（bbox_to_anchor x>1，轴外），
    # 同时避开左上角 2024-09 高值区与右侧最新行情 —— 用户 2026-10-01 要求。
    handles = [
        Line2D([], [], color=COL_MV, lw=2.0, label="A股总市值(万亿)\n　— 左轴"),
        Line2D([], [], color=COL_AM, lw=2.0, label="A股成交额(万亿)\n　— 右轴"),
        Line2D([], [], color=COL_RT, lw=2.0, label="成交额/总市值(%)\n　— 右外轴"),
    ]
    if rt_mean is not None:
        handles.append(Line2D([], [], color=COL_RT, lw=1.6, ls="--",
                              label=f"成交额÷总市值\n　均值 {rt_mean:.3f}%"))
    if rt_med is not None:
        handles.append(Line2D([], [], color="#546e7a", lw=1.6, ls="-.",
                              label=f"成交额÷总市值\n　中位数 {rt_med:.3f}%"))
    ax.legend(handles=handles, loc="upper left", bbox_to_anchor=(1.145, 1.0),
              fontsize=8.5, framealpha=0.92, ncol=1, borderpad=0.55,
              labelspacing=0.7, handlelength=1.8)

    # 右下角：三条线的区间相关性
    try:
        fig.text(0.078, 0.042,
                 f"区间相关性：市值↔成交额 {float(mv.corr(am)):+.2f}　"
                 f"市值↔占比 {float(mv.corr(rt)):+.2f}　"
                 f"成交额↔占比 {float(am.corr(rt)):+.2f}",
                 fontsize=9, color="#607d8b", ha="left", va="center")
    except Exception:  # noqa: BLE001
        pass

    if notes:
        fig.text(0.078, 0.014, f"备注：{notes}", fontsize=8.5, color="#90a4ae")

    # 自适应：若「均值/中位数」标签或图例超出画布右缘，按渲染结果回移锚点，
    # 保证任何量程下都不被裁切（正常情况不触发，标签始终在图外留白带内）。
    # 注：不使用 legend_.get_bbox_to_anchor()（其 transformed() 在本环境会触发
    #     ft2font 变换异常），改用「基准锚点 + 累计回移量」的方式计算。
    try:
        dx_ax = 0.0
        for _ in range(6):
            fig.canvas.draw()
            rend = fig.canvas.get_renderer()
            fw = fig.get_window_extent(rend).width
            objs = list(axr.texts) + ([ax.legend_] if ax.legend_ is not None else [])
            mx, need = 0.0, False
            for ob in objs:
                try:
                    bb = ob.get_window_extent(rend)
                except Exception:  # noqa: BLE001
                    continue
                mx = max(mx, bb.x1)
                need = need or (bb.x1 > fw - 1)
            if not need:
                break
            step = max((mx - (fw - 4)) / fw, 0.004) / 0.745  # 转成轴内坐标单位
            dx_ax += step
            for ob in axr.texts:
                ob.set_position((ob.get_position()[0] - step, ob.get_position()[1]))
            if ax.legend_ is not None:
                ax.legend_.set_bbox_to_anchor((1.145 - dx_ax, 1.0), transform=ax.transAxes)
    except Exception:  # noqa: BLE001
        pass

    path = MKT_CHART_PATH
    fig.savefig(path, facecolor="white")
    plt.close(fig)
    return path, None


# ---------------- 产物：HTML ----------------
def make_html(df, market, rzmr_ratio, boards, trade_date, chart_rel,
              mkt_df=None, mkt_chart_rel=None, mkt_notes="", mkt_chart_recent_rel=None):
    rows_recent = df.tail(10).iloc[::-1]

    def cls(v):
        if v != v:
            return ""
        return "up" if v >= 0 else "down"

    mkt_rows = "".join(
        f"<tr><td>{r['日期']}</td><td>{r['两融余额(亿元)']}</td>"
        f"<td class='{cls(r['两融余额较上日变化(亿元)'])}'>{r['两融余额较上日变化(亿元)']}</td>"
        f"<td>{r['融资余额(亿元)']}</td><td>{r['融券余额(亿元)']}</td>"
        f"<td>{r['融资买入额(亿元)']}</td></tr>"
        for _, r in rows_recent.iterrows())
    b_rows = "".join(
        f"<tr><td>{b['out_name']}</td><td>{b['fin_buy'] if b['fin_buy'] is not None else '数据缺失'}</td>"
        f"<td>{b['turnover'] if b['turnover'] is not None else '数据缺失'}</td>"
        f"<td>{b['ratio'] if b['ratio'] is not None else '数据缺失'}</td>"
        f"<td class='st-{b['status']}'>{b['status']}</td></tr>"
        for b in boards)

    fin_ratio = pct(market["rzye"], market["rzrqye"])
    mkt_section = ""
    if mkt_df is not None and len(mkt_df):
        last = mkt_df.iloc[-1]
        mr = last.get("比值(%)")
        amt_last = last.get("成交额(万亿)")
        mkt_rows = "".join(
            f"<tr><td>{r['日期']}</td><td>{r['总市值(万亿)']:.2f}</td><td>{r['流通市值(万亿)']:.2f}</td>"
            f"<td>{('%.2f' % r['成交额(万亿)']) if r['成交额(万亿)'] == r['成交额(万亿)'] else '—'}</td>"
            f"<td>{('%.3f' % r['比值(%)']) if r['比值(%)'] == r['比值(%)'] else '—'}</td></tr>"
            for _, r in mkt_df.tail(12).iloc[::-1].iterrows())
        mkt_section = f"""
<h2>A股成交额 / 总市值 监控{f"（{mkt_notes}）" if mkt_notes else ""}</h2>
<div class="sub">最新（{last['日期']}）：总市值 {last['总市值(万亿)']:.2f} 万亿，流通市值 {last['流通市值(万亿)']:.2f} 万亿，
成交额 {('%.2f 万亿' % amt_last) if amt_last == amt_last and amt_last is not None else '—'}，
成交额/总市值 {('%.3f%%' % mr) if mr == mr and mr is not None else '—'}</div>
<img class="chart" src="{mkt_chart_rel}" alt="成交额市值监控">
{f'<img class="chart" style="margin-top:14px" src="{mkt_chart_recent_rel}" alt="成交额市值监控-近期放大">' if mkt_chart_recent_rel else ''}
<table style="margin-top:14px"><tr><th>日期</th><th>总市值(万亿)</th><th>流通市值(万亿)</th><th>成交额(万亿)</th><th>成交额/总市值(%)</th></tr>{mkt_rows}</table>
<div class="sub">数据来源：沪深交易所官方每日汇总（深市 stock_szse_summary「股票」类、沪市 stock_sse_deal_daily「股票」行）；
口径为沪深两市全部股票（含B股，权重&lt;0.1%），与上证指数/深证综指一致。</div>"""

    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>A股两融数据可视化 {trade_date}</title>
<style>
body{{font-family:"Microsoft YaHei",sans-serif;background:#f5f7fa;color:#2c3e50;margin:0;padding:24px}}
h1{{font-size:22px}} .sub{{color:#7f8c8d;font-size:13px;margin-bottom:18px}}
.kpis{{display:flex;gap:14px;flex-wrap:wrap;margin-bottom:20px}}
.kpi{{background:#fff;border-radius:10px;padding:14px 20px;box-shadow:0 1px 4px rgba(0,0,0,.08);min-width:140px}}
.kpi .v{{font-size:20px;font-weight:700}} .kpi .l{{font-size:12px;color:#7f8c8d}}
.up{{color:#c0392b}} .down{{color:#27ae60}}
table{{border-collapse:collapse;background:#fff;box-shadow:0 1px 4px rgba(0,0,0,.08);margin-bottom:22px}}
th,td{{padding:8px 14px;border-bottom:1px solid #ecf0f1;font-size:13px;text-align:right}}
th{{background:#f0f3f7}} td:first-child,th:first-child{{text-align:left}}
.st-过热{{color:#c0392b;font-weight:700}} .st-活跃{{color:#e67e22;font-weight:700}}
.st-升温{{color:#f39c12}} .st-正常{{color:#27ae60}} .st-数据缺失{{color:#95a5a6}}
img.chart{{max-width:100%;border-radius:10px;box-shadow:0 1px 4px rgba(0,0,0,.12)}}
h2{{font-size:16px;margin:18px 0 10px}} .std{{font-size:12px;color:#7f8c8d}}
</style></head><body>
<h1>A股两融数据可视化</h1>
<div class="sub">两融数据日期：{trade_date} ｜ 数据来源：东方财富数据中心 / 同花顺 / 腾讯行情
（生成时间 {datetime.now().strftime('%Y-%m-%d %H:%M')}）</div>
<div class="kpis">
<div class="kpi"><div class="l">两融余额(亿)</div><div class="v">{market['rzrqye']}</div></div>
<div class="kpi"><div class="l">较上日(亿)</div><div class="v {'up' if (df['两融余额较上日变化(亿元)'].iloc[-1] if len(df) else 0) >= 0 else 'down'}">{round(market['rzrqye'] - (df['两融余额(亿元)'].iloc[-2] if len(df) >= 2 else market['rzrqye']), 2):+}</div></div>
<div class="kpi"><div class="l">融资余额占两融比(%)</div><div class="v">{fin_ratio}</div></div>
<div class="kpi"><div class="l">融券余额(亿)</div><div class="v">{market['rqye']}</div></div>
<div class="kpi"><div class="l">融资余额(亿)</div><div class="v">{market['rzye']}</div></div>
<div class="kpi"><div class="l">融资买入额(亿)</div><div class="v">{market['rzmre']}</div></div>
<div class="kpi"><div class="l">融资买入额占A股成交额比(%)</div><div class="v">{rzmr_ratio if rzmr_ratio is not None else '—'}</div></div>
</div>
<div class="std">{THRESHOLD_TEXT}</div>
<h2>板块两融监控（两融数据日期 {trade_date}）</h2>
<table><tr><th>板块</th><th>融资买入(亿)</th><th>成交额(亿)</th><th>占比(%)</th><th>状态</th></tr>{b_rows}</table>
<h2>市场两融余额（近10个交易日）</h2>
<table><tr><th>日期</th><th>两融余额(亿)</th><th>较上日(亿)</th><th>融资余额(亿)</th><th>融券余额(亿)</th><th>融资买入额(亿)</th></tr>{mkt_rows}</table>
<h2>播报图</h2><img class="chart" src="{chart_rel}" alt="两融播报图">
{mkt_section}
</body></html>"""
    path = os.path.join(BASE_DIR, "A股两融数据可视化.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)
    return path


# ---------------- 飞书推送（自建应用：图文合并一条） ----------------
def build_post_blocks(market, chg_yi, chg_pct, rzmr_ratio, boards, trade_date,
                      chart_key=None, mkt_key=None, mkt_snap=None, mkt_recent_key=None):
    """构建图文混排 post 内容：文字摘要 + 图片 + 板块明细，全部在一条消息内。"""
    blocks = []
    chg_str = f"{chg_yi:+}亿（{chg_pct:+}%）" if chg_pct is not None else f"{chg_yi:+}亿"
    fin_ratio = pct(market["rzye"], market["rzrqye"])
    blocks.append([{"tag": "text", "text": f"📅 两融数据日期：{trade_date}\n"}])
    blocks.append([{"tag": "text", "text": f"两融余额：{market['rzrqye']} 亿元　较上日 {chg_str}\n"}])
    blocks.append([{"tag": "text", "text": f"融资余额：{market['rzye']} 亿元（占两融余额 {fin_ratio}%）\n"}])
    blocks.append([{"tag": "text", "text": f"融券余额：{market['rqye']} 亿元\n"}])
    rz_line = f"融资买入额：{market['rzmre']} 亿元"
    if rzmr_ratio is not None:
        rz_line += f"（占A股成交额 {rzmr_ratio}%）"
    blocks.append([{"tag": "text", "text": rz_line + "\n"}])

    blocks.append([{"tag": "text", "text": "\n📌 板块两融监控\n"}])
    for b in boards:
        if b["ratio"] is None:
            txt = f"• {b['out_name']}：融资买入 {b['fin_buy']}亿（成交额暂缺）\n" \
                if b["fin_buy"] is not None else f"• {b['out_name']}：数据缺失\n"
        else:
            turnover = b["turnover"] if b["turnover"] is not None else "缺失"
            txt = (f"• {b['out_name']}：融资买入 {b['fin_buy']}亿 / 成交额 {turnover}亿，"
                   f"占比 {b['ratio']}%（{b['status']}）\n")
        blocks.append([{"tag": "text", "text": txt}])
    hot = [b["out_name"] for b in boards if b["status"] == "过热"]
    blocks.append([{"tag": "text", "text": f"🔥 过热预警：{'、'.join(hot)}（占比≥10%）\n" if hot
                    else "今日无占比≥10%的过热板块\n"}])
    blocks.append([{"tag": "text", "text": f"判断标准：{THRESHOLD_TEXT.split('：', 1)[-1]}\n"}])

    if chart_key:
        blocks.append([{"tag": "text", "text": "\n📊 A股两融数据汇总\n"}])
        blocks.append([{"tag": "img", "image_key": chart_key}])
    if mkt_key:
        if mkt_snap:
            blocks.append([{"tag": "text", "text": (
                f"\n📈 A股成交额/总市值：总市值 {mkt_snap.get('total_mv', '—')} 万亿，"
                f"成交额 {mkt_snap.get('turnover') if mkt_snap.get('turnover') is not None else '—'} 万亿，"
                f"成交额/总市值 {mkt_snap.get('ratio_pct') if mkt_snap.get('ratio_pct') is not None else '—'}%\n")}])
        blocks.append([{"tag": "text", "text": "A股成交额/总市值监控（四层分解：总市值 / 成交额 / 占比 / 券资比）\n"}])
        blocks.append([{"tag": "img", "image_key": mkt_key}])
    if mkt_recent_key:
        blocks.append([{"tag": "text", "text": "A股成交额/总市值监控（近期放大：总市值 + 成交额占比）\n"}])
        blocks.append([{"tag": "img", "image_key": mkt_recent_key}])
    return blocks


def feishu_app_push(chart, mkt_chart, market, chg_yi, chg_pct, rzmr_ratio, boards,
                    trade_date, mkt_snap, mkt_chart_recent=None):
    """自建应用通道：上传图片 + 发一条图文合并消息。

    返回 (ok, message)。未配置凭据或发送失败时返回 (False, 原因)，由调用方决定是否回退 webhook。
    """
    try:
        import feishu_app
    except ImportError as exc:
        return False, f"feishu_app 模块不可用: {exc!r}"

    conf = feishu_app.load_config()
    if not conf or not conf.get("chat_id"):
        return False, "未配置飞书自建应用凭据（feishu_app.json 或缺 chat_id）"

    try:
        chart_key = feishu_app.upload_image(conf, chart) if chart else None
        mkt_key = feishu_app.upload_image(conf, mkt_chart) if mkt_chart else None
        mkt_recent_key = feishu_app.upload_image(conf, mkt_chart_recent) if mkt_chart_recent else None
        blocks = build_post_blocks(market, chg_yi, chg_pct, rzmr_ratio, boards,
                                   trade_date, chart_key, mkt_key, mkt_snap, mkt_recent_key)
        feishu_app.send_post(conf, conf["chat_id"],
                             f"A股两融数据播报 {trade_date}", blocks)
        return True, "图文消息已发送"
    except Exception as exc:  # noqa: BLE001
        return False, f"图文推送失败: {exc!r}"


# ---------------- 飞书推送 ----------------
def feishu_send(payload):
    last = None
    if not FEISHU_WEBHOOK:
        return False, "未配置 FEISHU_WEBHOOK_URL，webhook 兜底通道未启用"
    for use_proxy in (True, False):
        for _ in range(MAX_RETRY):
            try:
                session = requests.Session()
                session.trust_env = use_proxy
                r = session.post(FEISHU_WEBHOOK, json=payload, timeout=15, verify=False)
                j = r.json()
                if j.get("code") in (0, None) and j.get("StatusCode") in (0, None, "success"):
                    return True, j
                last = j
                time.sleep(1.5)
            except Exception as exc:  # noqa: BLE001
                last = repr(exc)
                time.sleep(1.5)
    return False, last


def build_card(market, chg_yi, chg_pct, rzmr_ratio, boards, trade_date, mkt_snap=None):
    """构建飞书卡片（webhook 通道，文字）。"""
    chg_str = f"{chg_yi:+}亿（{chg_pct:+}%）" if chg_pct is not None else f"{chg_yi:+}亿"
    fin_ratio = pct(market["rzye"], market["rzrqye"])
    lines = [
        f"**📅 两融数据日期：{trade_date}**",
        f"**两融余额：{market['rzrqye']} 亿元**，较上日 **{chg_str}**",
        f"融资余额：{market['rzye']} 亿元（占两融余额 {fin_ratio}%）",
        f"融券余额：{market['rqye']} 亿元",
        f"融资买入额：{market['rzmre']} 亿元"
        + (f"（占A股成交额 {rzmr_ratio}%）" if rzmr_ratio is not None else ""),
        "",
        "**📌 板块两融监控**",
    ]
    for b in boards:
        if b["ratio"] is None:
            if b["fin_buy"] is not None:
                lines.append(f"• {b['out_name']}：融资买入 {b['fin_buy']}亿（成交额暂缺）")
            else:
                lines.append(f"• {b['out_name']}：数据缺失")
        else:
            lines.append(f"• {b['out_name']}：融资买入 {b['fin_buy']}亿 / 成交额 "
                         f"{b['turnover'] if b['turnover'] is not None else '缺失'}亿"
                         f"，占比 **{b['ratio']}%**（{b['status']}）")
    hot = [b["out_name"] for b in boards if b["status"] == "过热"]
    if hot:
        lines.append(f"🔥 **过热预警：{'、'.join(hot)}（占比≥10%）**")
    else:
        lines.append("今日无占比≥10%的过热板块")
    lines.append("")
    lines.append(f"_{THRESHOLD_TEXT}_")
    if mkt_snap is not None:
        lines.append("")
        lines.append(f"**📈 A股成交额/总市值**：总市值 {mkt_snap.get('total_mv', '—')} 万亿，"
                     f"成交额 {mkt_snap.get('turnover') if mkt_snap.get('turnover') is not None else '—'} 万亿，"
                     f"成交额/总市值 {mkt_snap.get('ratio_pct') if mkt_snap.get('ratio_pct') is not None else '—'}%")
    md = "\n".join(lines)
    return {"msg_type": "interactive",
            "card": {"config": {"wide_screen_mode": True},
                     "header": {"template": "blue",
                                "title": {"tag": "plain_text",
                                          "content": f"📊 A股两融数据播报 {trade_date}"}},
                     "elements": [{"tag": "markdown", "content": md}]}}


# ---------------- 主流程 ----------------
def main():
    dry_run = "--dry-run" in sys.argv
    force = "--force" in sys.argv
    # --rebuild：只重建产物、不推送飞书（云端启动自愈/容器重建后补产物用）。
    rebuild_only = "--rebuild" in sys.argv or os.environ.get("MARGIN_REBUILD_ONLY") == "1"
    result = {"ok": False, "status": "", "latest_date": "", "message": "",
              "files": [], "feishu_ok": None, "txt_content": "", "boards": []}

    try:
        import pandas as pd

        market, prev, df_all = fetch_market()
        trade_date = market["date"]

        if os.path.exists(CSV_PATH):
            stored = pd.read_csv(CSV_PATH, encoding="utf-8-sig")
            last_stored = str(stored["日期"].max()) if len(stored) else ""
        else:
            last_stored = ""
        # 云端自愈：数据已入库但产物缺失/过期时，必须强制重建产物（否则容器重建后
        # 产物永远无法恢复，因为 no_new_data 分支会早退）。
        missing_artifacts = [f for f in (
            os.path.join(BASE_DIR, "margin_chart.png"),
            os.path.join(BASE_DIR, "A股两融数据可视化.html"),
            os.path.join(BASE_DIR, "A股成交额市值监控.png"),
            os.path.join(BASE_DIR, "两融历史数据.csv"),
        ) if not os.path.exists(f)]
        # 注：该自愈仅适用于"产物目录持久存在"的常驻服务。GitHub Actions 每次
        # 都是干净检出，图表产物按设计不入库，若不禁用会导致周末/节假日无条件
        # 强制重播上一交易日数据。设 MARGIN_DISABLE_HEAL=1 关闭（工作流已设）。
        if missing_artifacts and not force and os.environ.get("MARGIN_DISABLE_HEAL") != "1":
            force = True
            print(f"[heal] 产物缺失 {len(missing_artifacts)} 个，强制重建全量产物", file=sys.stderr)
        if trade_date <= last_stored and not force:
            weekend = datetime.now().weekday() >= 5
            if weekend:
                notice = "今日非交易日，两融数据未更新。"
            else:
                notice = (f"今日两融数据无新增（最新交易日 {trade_date} 已入库；"
                          "若数据尚未发布将自动顺延到下次更新）。")
            result.update(ok=True, status="no_new_data", latest_date=trade_date,
                          message=notice)
            payload = {"msg_type": "text", "content": {"text": notice}}
            if dry_run:
                result["message"] += " [dry-run，未推送]"
            elif rebuild_only:
                result["message"] += " [rebuild-only，未推送]"
            else:
                ok, resp = feishu_send(payload)
                result["feishu_ok"] = ok
            print(json.dumps(result, ensure_ascii=False))
            return 0

        chg_yi = round(market["rzrqye"] - prev["rzrqye"], 2)
        chg_pct = round((market["rzrqye"] / prev["rzrqye"] - 1) * 100, 2) if prev["rzrqye"] else None

        # 板块融资买入额
        board_margin_date, margin_map = fetch_board_margin()

        # 板块成交额：优先同花顺行业指数日K（与两融数据同日期，盘前亦可用），
        # 失败时回退实时汇总接口，再回退本地缓存
        saved_env = clear_proxy_env()
        try:
            try:
                hist_map = fetch_ths_board_amounts([s for s, _ in WATCH_BOARDS], board_margin_date)
            except Exception:  # noqa: BLE001
                hist_map = {}
            try:
                ths_map = fetch_ths_turnover()
            except Exception:  # noqa: BLE001
                ths_map = {}
        finally:
            restore_proxy_env(saved_env)

        boards = []
        for src_name, out_name in WATCH_BOARDS:
            fin_buy = margin_map.get(src_name)
            turnover = hist_map.get(src_name)
            if not turnover and ths_map:
                turnover = match_turnover(src_name, ths_map)
            ratio = pct(fin_buy, turnover)
            boards.append({"src_name": src_name, "out_name": out_name,
                           "fin_buy": fin_buy, "turnover": turnover,
                           "ratio": ratio, "status": board_status(ratio)})

        # 成交额缓存兜底：盘前/盘中同花顺返回 0 时，回退到最近一次成功快照
        # （快照为对应日期收盘后的全天成交额，可与板块两融数据日期对齐）
        try:
            with open(CACHE_PATH, encoding="utf-8") as f:
                cache = json.load(f)
        except (OSError, json.JSONDecodeError):
            cache = {}
        today_key = datetime.now().strftime("%Y-%m-%d")
        cache_hit = False
        if any(not b["turnover"] for b in boards):
            for key in sorted(cache.keys(), reverse=True):
                if key <= today_key:
                    for b in boards:
                        if not b["turnover"]:
                            b["turnover"] = cache[key].get(b["src_name"])
                            b["ratio"] = pct(b["fin_buy"], b["turnover"])
                            b["status"] = board_status(b["ratio"])
                    cache_hit = True
                    break
        # 更新缓存：同花顺日K值优先，实时汇总接口补缺（收盘后运行为当日全天）
        fresh = dict(hist_map)
        if ths_map:
            for src_name, _ in WATCH_BOARDS:
                if not fresh.get(src_name):
                    v = match_turnover(src_name, ths_map)
                    if v:
                        fresh[src_name] = v
        if fresh:
            cache[today_key] = fresh
            keep = sorted(cache.keys())[-7:]
            cache = {k: cache[k] for k in keep}
            try:
                with open(CACHE_PATH, "w", encoding="utf-8") as f:
                    json.dump(cache, f, ensure_ascii=False, indent=1)
            except OSError:
                pass
        if cache_hit:
            result_note_cache = "（板块成交额采用最近收盘缓存快照）"
        else:
            result_note_cache = ""
        missing = [b["out_name"] for b in boards if b["ratio"] is None]

        # A股总成交额
        a_turnover = fetch_a_turnover_tencent()
        rzmr_ratio = pct(market["rzmre"] * 1e8, a_turnover * 1e8) if a_turnover else None

        # A股成交额/总市值监控（失败不阻断主流程）
        # 注：历史回填是独立慢任务（单日 ~8s），由服务端后台线程负责，
        #     绝不放进这里，否则播报会被拖到几十分钟。
        mkt_df, mkt_notes, mkt_chart, mkt_snap = None, "", None, None
        mkt_chart_recent = None
        try:
            mkt_df, mkt_notes, mkt_snap = fetch_market_monitor(board_margin_date)
            mkt_chart, mkt_chart_recent = make_market_chart(mkt_df, mkt_notes, window=None)
        except Exception as exc:  # noqa: BLE001
            mkt_notes = f"成交额市值监控生成失败: {exc!r}"

        # 产物
        df = append_csv(market, chg_yi, rzmr_ratio)
        ltsz_ratio = None
        if df_all["流通市值(亿元)"].iloc[-1]:
            ltsz_ratio = round(df_all["两融余额(亿元)"].iloc[-1] / df_all["流通市值(亿元)"].iloc[-1] * 100, 2)
        xlsx = save_excel(market, chg_yi, chg_pct, rzmr_ratio, boards, board_margin_date,
                          mkt_df, ltsz_ratio=ltsz_ratio)
        chart = make_chart(df_all, market, chg_yi, chg_pct, boards, board_margin_date)
        html = make_html(df, market, rzmr_ratio, boards, board_margin_date,
                         os.path.basename(chart), mkt_df,
                         os.path.basename(mkt_chart) if mkt_chart else None, mkt_notes,
                         os.path.basename(mkt_chart_recent) if mkt_chart_recent else None)
        txt_path, txt_content = save_txt(boards, board_margin_date)

        files = [chart, txt_path, xlsx]
        if mkt_chart:
            files.append(mkt_chart)
        if mkt_chart_recent:
            files.append(mkt_chart_recent)
        files.append(html)

        result.update(ok=True, status="ok", latest_date=board_margin_date,
                      files=files, txt_content=txt_content,
                      boards=[{k: b[k] for k in ("out_name", "fin_buy", "turnover", "ratio", "status")}
                              for b in boards])
        notes = []
        if missing:
            notes.append(f"注意：{('、'.join(missing))} 板块数据缺失")
        if result_note_cache:
            notes.append(result_note_cache)
        result["message"] = " | ".join(notes)
        if mkt_notes:
            result["message"] = (result["message"] + " | " + mkt_notes).strip(" |")

        # 飞书推送：优先自建应用（图文合并一条）；未配置或无图时回退 webhook 卡片
        card = build_card(market, chg_yi, chg_pct, rzmr_ratio, boards, board_margin_date, mkt_snap)
        if dry_run or rebuild_only:
            result["feishu_ok"] = None
            tag = "dry-run，未推送" if dry_run else "rebuild-only（自愈重建产物），未推送"
            result["message"] = (result["message"] + f" [{tag}]").strip()
            result["feishu_payload"] = card
        else:
            app_ok, app_msg = feishu_app_push(chart, mkt_chart, market, chg_yi, chg_pct,
                                              rzmr_ratio, boards, board_margin_date, mkt_snap,
                                              mkt_chart_recent)
            if app_ok:
                result["feishu_ok"] = True
                result["feishu_channel"] = "app(post图文)"
            else:
                result["feishu_app_error"] = app_msg
                ok, resp = feishu_send(card)
                result["feishu_ok"] = ok
                result["feishu_channel"] = "webhook(卡片)"
                if not ok:
                    result["message"] = (result["message"] + " | 飞书推送失败: " + str(resp)).strip()
                else:
                    result["message"] = (result["message"] + f" | 应用通道未启用({app_msg})，已用 webhook 发文字卡片").strip(" |")
        print(json.dumps(result, ensure_ascii=False))
        return 0

    except Exception as exc:  # noqa: BLE001
        result.update(status="error", message=f"{exc!r}")
        result["traceback"] = traceback.format_exc()
        if not dry_run:
            try:
                feishu_send({"msg_type": "text", "content": {
                    "text": f"⚠️ 两融数据任务告警：{exc!r}\n产物目录：{BASE_DIR}\n时间：{datetime.now():%Y-%m-%d %H:%M}"}})
                result["feishu_ok"] = True
            except Exception:  # noqa: BLE001
                result["feishu_ok"] = False
        print(json.dumps(result, ensure_ascii=False))
        return 1


def run_backfill_cli():
    """独立回填入口：`python margin_daily.py --backfill [批次数]`。

    每次补一批（默认 150 个交易日）；可反复调用直到补满。
    作为独立进程运行，不影响播报主流程。
    """
    batches = 1
    for a in sys.argv[1:]:
        if a.isdigit():
            batches = int(a)
            break
    total = 0
    for i in range(batches):
        added, note = backfill_exchange_history()
        total += added
        print(json.dumps({"round": i + 1, "added": added, "note": note},
                         ensure_ascii=False))
        if not added:
            break
    print(json.dumps({"ok": True, "total_added": total}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    if "--backfill" in sys.argv:
        sys.exit(run_backfill_cli())
    sys.exit(main())
