# A股两融每日播报（margin-broadcast）

每个交易日 **16:45（北京时间）**自动执行：抓取全市场两融余额、5 个板块两融/成交额、
A股成交额与总市值 → 生成图表与 HTML/xlsx/txt 产物 → 推送飞书群（自建应用图文消息，
webhook 文字卡片兜底）。

## 架构

```
                     ┌──────────────────────────────────────────┐
                     │   每个交易日 16:45（北京时间 = UTC 08:45） │
                     └───────────────┬──────────────────────────┘
                                     │
              ┌──────────────────────┴───────────────────────┐
              ▼                                              ▼
┌──────────────────────────┐                    ┌───────────────────────────┐
│ Cloudflare Worker         │  准时/备用触发器    │ GitHub Actions cron        │
│ cron "45 8 * * *"         │ ─────────────────▶ │ cron "45 8 * * *"         │
│ 今日已启动过则跳过         │   workflow_dispatch │ 直接启动同一工作流          │
│ （margin.olymshop.xyz）   │                    │                           │
└─────────────┬────────────┘                    └─────────────┬─────────────┘
              │ 每次执行写留痕：                                ▼
              │ ① KV（margin-trigger-log）
              │ ② dispatch probe.yml 心跳
                                          ┌──────────────────────────────────┐
                                          │ ubuntu-latest Runner             │
                                          │  pip install -r requirements.txt │
                                          │  python margin_daily.py          │
                                          │    ├─ 东财 datacenter（两融）     │
                                          │    ├─ 同花顺（板块成交额）        │
                                          │    ├─ 沪深交易所（成交额/总市值） │
                                          │    ├─ 腾讯（A股成交额）           │
                                          │    ├─ matplotlib 图表            │
                                          │    └─ 飞书图文推送                │
                                          └───────────────┬──────────────────┘
                                                          ▼
                                    累积数据自动 commit 回本仓库（版本化历史）
```

两路触发都指向同一个工作流；`concurrency` 保证同时触发时只串行不并发，
第二个跑起来时数据已入库，走 `no_new_data` 分支（不会重复推送完整播报）。
Worker 侧还有「今日已启动过就跳过」的判断（查 `broadcast.yml` 最近一次 run，
预检 `per_page=1`——免费层 CPU 10ms，解析大 JSON 会把后续留痕掐断），
正常日子两路不会都发车。

**Worker 执行留痕**（绕开本机连不上 `workers.dev` / `wrangler tail` 的墙）：
每次 `scheduled` 无论成功/跳过/出错，都会 ① 写 KV `margin-trigger-log`
（key 形如 `hb-dispatched-ok-2026-11-27-03-50`，状态编码在 key 名里）；
② dispatch `probe.yml` 在 Actions 留一条心跳 run。
验收时看 Actions 里 `broadcast.yml` run 与 `probe.yml` 心跳是否成对即可，
绝不出现「两分钟无任何 run」的黑洞。

### 为什么不是「全部跑在 Cloudflare Workers 上」

Workers 免费版单次调用 **CPU 上限 10ms**，Python 运行时（Pyodide/WASM）
**不支持 matplotlib / openpyxl** 等带 C 扩展的包 —— 取数 + 绘图 + 表格的
完整流水线在 Worker 内跑不了。因此采用分工：

| 组件 | 职责 | 免费额度 |
|---|---|---|
| Cloudflare Worker | 准时的 cron 触发器（调 GitHub API） | 10 万次请求/天，3 个 cron |
| GitHub Actions | 真正的执行器（完整 Python 流水线） | 私有仓库 2000 分钟/月 |

本任务每次运行约 2~5 分钟，每月约 100 分钟，远在额度内。

## 仓库结构

```
├── margin_daily.py          # 主脚本：取数 + 图表 + 产物 + 飞书推送
├── feishu_app.py            # 飞书自建应用通道（图文消息）
├── nightly.py               # 本机备用触发器（Windows 计划任务 22:30 调用）
├── deploy_local_task.ps1    # 注册上面那个计划任务的脚本（需手动执行一次）
├── lib/
│   ├── astock.py            # astock shim（东财/腾讯数据层）
│   └── _astock_impl.py      # astock 真身（自包含，无外部路径依赖）
├── requirements.txt         # 依赖（akshare 固定 1.18.97）
├── 两融历史数据.csv          # 累积数据：全市场两融（勿手删；行数以文件为准）
├── exchange_mv_history.csv  # 累积数据：交易所成交额/总市值 1100+ 交易日（勿手删；行数以文件为准）
├── board_turnover_cache.json# 板块成交额滚动缓存（7 天）
├── .github/workflows/
│   ├── broadcast.yml        # GitHub Actions 定时工作流（真正的播报）
│   └── probe.yml            # Worker 心跳探针（每次 scheduled 留痕，不推飞书）
└── cloudflare-worker/       # Cloudflare Worker 触发器（已部署 margin-broadcast-trigger，
                             #   自定义域 margin.olymshop.xyz，详见其 README）
```

## 备用触发器（本机，可选）

GitHub 免费仓的 `schedule` 存在排队延迟（实测晚到 5 小时以上），甚至可能静默跳过。
`nightly.py` 提供本机兜底，三级递进：

1. **判「该播的播了没」**——直连东财取交易所最新两融交易日，与仓库
   `两融历史数据.csv` 最后一行日期比对。仓库没跟上 → 该播未播。
   注意判的是**结果**不是运行记录：`no_new_data` 空跑在 GitHub 眼里也是 success，
   按运行记录判断会把「数据未发布时的空转」误认成已播报。
2. **dispatch 到 GitHub Runner**，并轮询确认确实产生了新运行（防 API 返回成功
   但 Actions 未启动的假成功）；确认后发飞书 webhook 提醒。
3. **本机跑完整流水线**——dispatch 未生效时的最后兜底，跑完经 GitHub API
   回传累积数据（本机 git 传输被代理拦）。

部署：

```powershell
# 以当前用户执行，无需管理员权限
.\deploy_local_task.ps1
```

时间定在 **22:30**：交易所 T+1 两融数据通常傍晚至夜间发布，此时必有数据；
且与 GitHub 常延迟到 ~22:00 的运行形成互补而非撞车。判据幂等，一晚多次运行无害。

排查：

```bash
python nightly.py --check    # 只报告状态，不触发任何动作
python nightly.py --dry      # dispatch 时带 dry-run（不推飞书）
```

## Secrets 配置（GitHub → Settings → Secrets and variables → Actions → New repository secret）

| Secret | 说明 | 必填 |
|---|---|---|
| `FEISHU_APP_ID` | 飞书自建应用 App ID（`cli_` 开头） | 是 |
| `FEISHU_APP_SECRET` | 飞书自建应用 App Secret | 是 |
| `FEISHU_CHAT_ID` | 飞书群 chat_id（`oc_` 开头） | 是 |
| `FEISHU_WEBHOOK_URL` | 群自定义机器人 webhook 地址（兜底通道；不配则只用应用通道） | 否 |

> Worker 侧另有 Cloudflare secrets：`GH_PAT`（GitHub fine-grained token，Actions RW，
> 用于查 run + dispatch）与 `TRIGGER_TOKEN`（手动验收口令），
> 配置见 `cloudflare-worker/README.md`；与上表 GitHub secrets 互不相干。

## 本地运行

```bash
pip install -r requirements.txt
cp .env.example .env   # 填入四个飞书变量后 source/export

python margin_daily.py --dry-run   # 生成全部产物但不推送（验证取数）
python margin_daily.py             # 正常运行
python margin_daily.py --force     # 强制完整播报
python margin_daily.py --backfill  # 独立回填交易所历史（慢任务，单独跑）
```

## Cloudflare Worker 部署（已完成，2026-11-27）

- 线上：`https://margin.olymshop.xyz`（`/healthz`、`/trigger?token=<TRIGGER_TOKEN>&dry=1`）
- 自定义域用 `wrangler.jsonc` 的 `custom_domain: true` 绑定——**绕开 `dns_records:write` 权限**，
  `wrangler deploy` 自动建 proxied DNS 记录
- 凭据：wrangler OAuth 登录态；Worker secrets `GH_PAT` + `TRIGGER_TOKEN`
- 日常验收一条命令：`curl https://margin.olymshop.xyz/healthz`
- 详细部署与 5 个关键坑见 [`cloudflare-worker/README.md`](cloudflare-worker/README.md)。
  Worker 上线前 GitHub 自己的 cron 已能独立完成每日播报；Worker 是准时性备份 + 留痕探针。

## 数据与产物说明

- **累积数据三个文件**（`两融历史数据.csv` / `exchange_mv_history.csv` /
  `board_turnover_cache.json`）由每次运行自动追加，Actions 会 commit 回仓库，
  形成版本化历史。**不要手动删除或改写**，删了图就只剩最近一段。
- **运行时产物**（`margin_chart.png`、`A股成交额市值监控*.png`、
  `A股两融数据可视化.html`、`两融快照_*.xlsx`、`两融板块监控_*.txt`）不入库，
  每次运行重建；Actions 会作为 artifact 保留 30 天。
- 两融数据为交易所 **T+1 发布**，16:45 跑的是前一交易日数据（设计如此）。
- 周末/节假日 cron 照跑，脚本走 `no_new_data` 分支，只发一条提示。

## 常见问题

- **想立刻手动跑一次**：三选一——
  ① GitHub → Actions → 两融每日播报 → Run workflow（可勾 `force` / `dry`）；
  ② Worker 域名（不依赖 workers.dev，本机可达）：
  `curl "https://margin.olymshop.xyz/trigger?token=<TRIGGER_TOKEN>&dry=1[&force=1]"`；
  ③ `python nightly.py --ignore-today --dry`（本机强制 dispatch + dry，见备用触发器一节）。
- **某天没收到消息**：看 Actions 运行日志末尾的 `status` / `feishu_ok`；
  产物在 artifact 里。常见原因是飞书凭据过期或数据源临时不可用。
- **akshare 接口挂**：先试 `pip install akshare==<新版>` 本地 `--dry-run` 验证，
  再改 `requirements.txt` 固定版本（不要直接装最新不固定——同花顺/交易所
  接口签名会随版本静默变化）。
- **图表中文变方框**：Runner 已装 `fonts-noto-cjk`；若自定义环境缺中文字体，
  脚本会自动探测（微软雅黑 → Noto → 文泉驿 → 思源）。
