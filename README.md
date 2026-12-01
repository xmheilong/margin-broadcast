# A股两融每日播报（margin-broadcast）

每个交易日 **16:45（北京时间）**自动执行：抓取全市场两融余额、5 个板块两融/成交额、
A股成交额与总市值 → 生成图表与 HTML/xlsx/txt 产物 → 推送飞书群（自建应用图文消息，
webhook 文字卡片兜底）。

## 架构

```
                     ┌──────────────────────────────────────────┐
                     │   每个交易日 16:45（北京时间 = UTC 08:45） │
                     └───────────────┬──────────────────────────┘
                                     │ 唯一触发源
                                     ▼
                     ┌──────────────────────────────────────────┐
                     │ Cloudflare Worker cron "45 8 * * *"      │
                     │ 今日已启动过则跳过（margin.olymshop.xyz） │
                     │ 每次执行写留痕：KV + probe.yml 心跳       │
                     └───────────────┬──────────────────────────┘
                                     │ workflow_dispatch (force / dry)
                                     ▼
                     ┌──────────────────────────────────────────┐
                     │ GitHub Actions broadcast.yml             │
                     │ （GitHub 自带 cron 已停用：触发时间不准） │
                     └───────────────┬──────────────────────────┘
                                     │
                                     ▼
                     ┌──────────────────────────────────────────┐
                     │ ubuntu-latest Runner                     │
                     │  pip install -r requirements.txt         │
                     │  python runner.py   ← 任务池入口          │
                     │    ├─ task_margin_daily（两融播报）       │
                     │    │    ├─ 东财 datacenter（两融）        │
                     │    │    ├─ 同花顺（板块成交额）           │
                     │    │    ├─ 沪深交易所（成交额/总市值）    │
                     │    │    ├─ 腾讯（A股成交额）              │
                     │    │    ├─ matplotlib 图表               │
                     │    │    └─ 飞书图文推送                   │
                     │    └─ task_download_queue（清单调度）    │
                     │         ├─ netdisk_tasks.json 清单驱动   │
                     │         └─ fixed / github_release        │
                     │            百度 cloud_dl + 迅雷 URL 离线 │
                     │            （不经 Runner 下载/上传）      │
                     └───────────────┬──────────────────────────┘
                                     ▼
                    累积数据自动 commit 回本仓库（版本化历史）
```

**2026-11-28 架构调整**：GitHub 自带 cron 实测触发时间不准（晚到数小时），已停用。
现在 **Cloudflare Worker 是唯一定时触发源**；本机兜底 `nightly.py` 仍可 dispatch
同一工作流（判据幂等）。所有触发统一走 `workflow_dispatch`。

`broadcast.yml` 调 `runner.py` 而非直接调 `margin_daily.py`：Runner 是**任务池**，
按 `TASKS` 注册顺序串行执行；新增任务只要写一个函数 + 加一个装饰器，
不改触发链路。`concurrency` 保证同时触发时只串行不并发，
第二个跑起来时数据已入库，走 `no_new_data` 分支（不会重复推送完整播报）。
Worker 侧还有「今日已启动过就跳过」的判断（查 `broadcast.yml` 最近一次 run，
预检 `per_page=1`——免费层 CPU 10ms，解析大 JSON 会把后续留痕掐断）。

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
├── runner.py                # 任务池入口：TASKS 注册表 + 串行执行（Actions 由此启动）
├── queues.py                # 通用双队列工具（download → upload 阶段依赖；下载任务已不用）
├── margin_daily.py          # 任务实现：取数 + 图表 + 产物 + 飞书推送（被 runner 调用）
├── download_queue.py        # 下载队列任务：读 netdisk_tasks.json 清单，按任务调度展开作业
├── netdisk_tasks.json       # 网盘任务唯一真相源：chrome fixed + github_release 任务
├── baidu_offline.py         # 百度离线下载通用库（鉴权/ETag/版本目录/下单/轮询/sync_job）
├── chrome_upload.py         # [兼容层] 转调 download_queue，保留旧调用方式
├── feishu_app.py            # 飞书自建应用通道（图文消息）
├── nightly.py               # 本机备用触发器（Windows 计划任务 22:30 调用）
├── deploy_local_task.ps1    # 注册上面那个计划任务的脚本（需手动执行一次）
├── baidu_upload.py          # 百度网盘 PCS 分片上传（独立工具，与播报主链路无关）
├── lib/
│   ├── astock.py            # astock shim（东财/腾讯数据层）
│   └── _astock_impl.py      # astock 真身（自包含，无外部路径依赖）
├── requirements.txt         # 依赖（akshare 固定 1.18.97）
├── 两融历史数据.csv          # 累积数据：全市场两融（勿手删；行数以文件为准）
├── exchange_mv_history.csv  # 累积数据：交易所成交额/总市值 1100+ 交易日（勿手删；行数以文件为准）
├── board_turnover_cache.json# 板块成交额滚动缓存（7 天）
├── .github/workflows/
│   ├── broadcast.yml        # 任务池工作流（由 Worker dispatch；cron 已停用）
│   ├── probe.yml            # Worker 心跳探针（每次 scheduled 留痕，不推飞书）
│   └── baidu-upload-test.yml# 百度网盘上传链路测试（手动触发，独立）
└── cloudflare-worker/       # Cloudflare Worker 触发器（已部署 margin-broadcast-trigger，
                             #   自定义域 margin.olymshop.xyz，详见其 README）
```

## 新增下载任务（清单驱动）

所有网盘任务集中在 **`netdisk_tasks.json`**（唯一真相源）。`download_queue.py` 只读清单执行：
读清单 → 按任务 `schedule.weekdays` 过滤 → 展开作业 → 同步。新增任务只改这一个文件。

### 两种任务类型

**`fixed`（静态作业）**——chrome 六条作业原样迁入：

```json
{
  "key": "chrome",
  "type": "fixed",
  "schedule": { "weekdays": [6] },
  "jobs": [
    {
      "key": "chrome_win64",
      "name": "Chrome Win64 MSI [百度]",
      "url": "${CHROME_WIN_URL:-https://...msi}",
      "filename": "googlechromestandaloneenterprise64.msi",
      "remote_dir": "${CHROME_REMOTE_BASE:-/apps/文件上传/chrome}/win64",
      "driver": "baidu"
    }
  ]
}
```

**`github_release`（自动发现）**——说「添加 `<repo URL>`」时只需加一条：

```json
{
  "key": "OpenBrowser",
  "type": "github_release",
  "repo": "sheying2013/OpenBrowser",
  "remote_dir": "/apps/文件上传/OpenBrowser",
  "schedule": { "weekdays": [6] },
  "exclude": []
}
```

运行时查 `GET /repos/{repo}/releases/latest` 取最新 tag + assets，**每个 asset 都展开**
成「文件 × 网盘」作业（默认 `baidu` + `xunlei`），不依赖平台映射——release 里有什么
就传什么（GitHub 自动生成的源码包不在 `assets` 里，天然排除）。子目录名从文件名派生
（去扩展名，如 `OpenBrowser-Linux-x86_64-with-kernel.tar.gz` → `OpenBrowser-Linux-x86_64-with-kernel`）。
关键：`url` 会把 `browser_download_url` 的 302 跳转解析成最终直链再传给网盘（百度/迅雷
离线服务端抓不到 GitHub 的跳转）；新版本 tag、asset、签名每次都变，全程自动无需手工解析。
要排除某个文件，写进 `exclude`（文件名或子目录名）即可。

### 同版本不更新

版本目录 = `{remote_dir}/{子目录}/{版本}/`（`github_release` 的子目录从文件名派生，`fixed` 用清单里的平台名）：
- `fixed` 作业版本 = 源 URL 的 ETag（chrome 现状不变）；
- `github_release` 作业版本 = release tag（如 `v1.0.31`，一眼可读）。

目录里已有同名文件即 `up_to_date` 跳过；某网盘/某平台失败只补缺失那份。
`exclude: ["macos-x86_64"]` 可随时停推某平台，无需改代码。

### 调度与运行

每个任务独立 `schedule.weekdays`（Python weekday，周日=6）。Cloudflare 仍每天 dispatch
一次，具体哪个任务今天跑由清单决定。`--force` / `--only download_queue` **只绕过调度门禁**，
同名去重预检始终保留（手动触发与定时触发走同一条处理链）；只有显式 `--redownload`
才跳过去重强制重下。`--dry-run` 只展开并打印作业（不下单、不消耗网盘额度）。

- **只登记、不立即推送**：加完清单条目由下次周日定时跑；真要即时验证用现有 `--force`
  （已存在的同名文件仍会 `up_to_date` 跳过，不会重复下单）。
- 新增/卸载任务只改 `netdisk_tasks.json`，`runner.py` / Worker 都不动。
- `GITHUB_TOKEN`（GitHub 自带，Actions 里可用）用于查 releases；匿名也可，限 60 次/小时。
- 设计文档见 [`docs/plans/2026-11-28-download-queue-design.md`](docs/plans/2026-11-28-download-queue-design.md)。

### 迅雷离线传（与百度并行）

`netdisk_tasks.json` 里的作业支持 `driver` 字段：不填默认走百度 `cloud_dl`，
填 `"xunlei"` 则走 `xunlei_offline.py` 的 URL 离线传
（`POST api-pan.xunlei.com/drive/v1/files` + `UPLOAD_TYPE_URL`）：
让迅雷服务器直连源 URL 拉取，不经 Runner 下载/上传。骨架与百度完全一致：
HEAD ETag → 版本目录隔离 → 增量预检 → 下单 → 轮询 `phase`。

**迅雷云添加并行**：队列把所有 `driver=xunlei` 作业聚合成一次 `sync_jobs`——
共享一个会话先全部预检+下单（只受账号每日额度限制），再用一轮 `tasks` 查询统一轮询，
所以 4 个云添加会一起进行，而不是逐个等下载完再提交下一个。百度作业仍逐条等待。

**Chrome 三平台双网盘并行**：百度云盘、迅雷云盘是两个独立网盘，各自维护同一路径结构
`/apps/文件上传/chrome/{win64,mac,linux64}/{etag}/`。清单里每个平台有两条作业
（`chrome_win64` / `chrome_win64_xunlei` 等），互不覆盖，单作业失败不阻断其他。
2026-11-29 已实测三平台全部落盘并幂等复查 `up_to_date`。

`fixed` 任务要加迅雷作业，就在清单里照现有条目加一条 dict 并写 `"driver": "xunlei"`：

```json
{
  "key": "xxx",
  "name": "xxx",
  "url": "https://.../file.zip",
  "filename": "file.zip",
  "remote_dir": "/apps/文件上传/xxx",
  "driver": "xunlei"
}
```

`github_release` 任务用 `drivers` 字段控制（默认 `["baidu", "xunlei"]` 两盘都推）。

单作业独立冒烟（无需改队列）：

```bash
python xunlei_offline.py --url https://dl.google.com/dl/chrome/install/googlechromestandaloneenterprise64.msi \
  --filename googlechromestandaloneenterprise64.msi --remote-dir /apps/文件上传/chrome/win64 --key smoke
# --force 强制重拉；--dry-run 只算版本目录（不下单）
```

清理测试目录（移入回收站，可恢复）：

```python
import xunlei_offline as X
sess = X._session()
X.trash_remote_dir("/apps/文件上传/chrome/xunlei", sess)
```

凭据从 `.env.local` 或 GitHub Secrets 读取（见上表）。采用 **Android 客户端体系**
（实测网页版 captcha 签名是服务端动态下发的混淆算法，无法本地复现；Android 那套
10 轮 MD5 可稳定自动申请 captcha）。`XUNLEI_CAPTCHA_TOKEN` **无需配置**，代码自动申请。

长期无人值守的关键在 `XUNLEI_REFRESH_TOKEN`（链头）：
- refresh_token 是轮换式的：刷新一次后旧链头即被服务端标记，只有数分钟宽限窗口。
- 代码在刷新成功后**立即把新链头原子回写 `.env.local`**并同步进程环境变量。
- **GitHub Actions 自接力**：`broadcast.yml` 运行前预建空 `.env.local`，运行后新增一步读取
  里面的新链头，用 `gh secret set` 写回 Secret `XUNLEI_REFRESH_TOKEN`（需要 `GH_SECRETS_PAT`），
  下次 run 自动用新链头——链头全程在 GitHub 内轮换，**不依赖本机**。
- **本机只做开发，不能和 CI 共用链头**：链头轮换式，本机任何一次 `X._session()` 刷新都会
  让 CI Secret 里的链头作废。本机开发请用独立的 `XUNLEI_ACCESS_TOKEN`（不参与轮换），
  或只跑 `--dry-run`；CI 独占 `XUNLEI_REFRESH_TOKEN`。若本机误用了同一链头，
  用 workflow 的 `xunlei_refresh_token` 输入重新引导一次即可。
- `xunlei-offline.yml` 手动 workflow 同样具备回写能力，可作为一次性引导/恢复入口；
  也支持 `refresh_token` 输入临时覆盖，运行后新链头仍会写回 Secret。
- 链头仅在改密 / 服务端吊销 / 长期未使用后失效；此时报清晰中文错误，
  开发机上用 `xunlei_token_extract.py` 做一次性引导取新链头，
  通过 `refresh_token` 输入或在仓库 Settings 更新 Secret 即可。
- `user_id` 固定 `745398246`，`device_id` 默认 `c24ecadc44c643637d127fb847dbe36d`（Android 常量）。
- 离线任务配额：实测免费版 3 次/天，当前账号为会员 **500 次/天**。

## 任务池：新增任务

流程总览、任务清单、chrome 下载链路、添加/卸载步骤见 [`docs/FLOW.md`](docs/FLOW.md)（Mermaid 图）。

所有定时任务由 `runner.py` 的 `TASKS` 注册表串行执行。新增一个任务只需两步：

```python
# runner.py
@register("my_task")
def task_my_task(ctx):
    # ctx: {"dry_run": bool, "force": bool, "rebuild": bool, "redownload": bool}
    # 依赖在函数内部 import（顶层 import 会拖垮整个池子）
    ...
    return {"ok": True, "status": "ok", "message": "..."}
```

- 返回值 dict 会被收集进汇总 JSON 的 `tasks` 数组；抛异常会被捕获，**不阻断后续任务**。
- 本地验证：`python runner.py --list`（零依赖）、`python runner.py --only my_task --dry-run`。
- Worker 与 `broadcast.yml` 的通用开关：`force` / `dry` / `only` / `redownload`
  （`only` 用于单独跑某任务；`redownload` 仅覆盖坏文件时用，默认不去重不跳过）。
- 注意：需推送飞书的任务请复用 `feishu_app` / `baidu_upload` 等既有通道；
  `margin_daily` 的输出 JSON 契约（`status` / `feishu_ok`）会被汇总透传，
  供 `broadcast.yml` 校验步骤判读。

## 备用触发器（本机，可选）

GitHub 自带 `schedule` 因触发时间不准已停用（2026-11-28）；
Cloudflare Worker 现为唯一常规触发源。`nightly.py` 提供本机兜底，三级递进：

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
| `BAIDU_BDUSS` | 百度网页登录 cookie（`chrome_upload` 离线下载鉴权，必需） | 否（chrome 任务必填） |
| `BAIDU_STOKEN` | 百度 `STOKEN` cookie（离线下载鉴权，必需） | 否（chrome 任务必填） |
| `BAIDU_CVSRF` | 百度 `csrfToken`（即 `bdstoken`，离线下单必需） | 否（chrome 任务必填） |
| `BAIDU_ACCESS_TOKEN` | 百度 OAuth token（仅 `baidu-upload-test.yml` 用；chrome 任务不需要） | 否 |
| `XUNLEI_REFRESH_TOKEN` | 迅雷链头 refresh_token（`a1.` 开头，从 Windows 迅雷进程内存 `python xunlei_token_extract.py --json` 提取；轮换式，刷新后代码自动回写 `.env.local`，GitHub Secret 需手动同步） | 否（xunlei 作业二选一） |
| `XUNLEI_ACCESS_TOKEN` | 迅雷 `Bearer` token（有 refresh_token 时可不填；过期代码用 refresh 自动续） | 否（xunlei 作业二选一） |
| `XUNLEI_USER_ID` | 迅雷账号 user_id（Android 体系 captcha 签名需要） | 否（xunlei 作业必填） |
| `XUNLEI_DEVICE_ID` | Android 设备 ID，默认 `c24ecadc44c643637d127fb847dbe36d` | 否（有默认） |
| `XUNLEI_CAPTCHA_TOKEN` | 无需配置——代码用 Android 10 轮 MD5 自动申请 | 否 |
| `GH_SECRETS_PAT` | 能写本仓库 Secrets 的 PAT（fine-grained 勾 Administration: read&write，或 classic 勾 `repo`）；CI 用它把轮换后的迅雷新链头写回 `XUNLEI_REFRESH_TOKEN` | 是（迅雷作业必填） |

> **网盘任务改为清单驱动 + 版本目录隔离**（2026-11-28 百度 / 2026-11-29 迅雷 / 2026-11-30 清单化）：
> 所有任务在 `netdisk_tasks.json`。chrome 不再由 Runner 下载 625MB 再分片上传：
> `HEAD` 取三平台 ETag（OpenBrowser 用 release tag）→ 检查各自网盘版本目录是否已有安装包
> → 只拉缺失平台，分别调百度 `cloud_dl` 与迅雷 `UPLOAD_TYPE_URL` 让网盘服务器直连源 URL，
> **全程不经 Runner**。百度与迅雷是两个独立网盘，各自写自己网盘的同一路径结构。
> 每个版本一个独立目录，**永不产生 `(1)` 重复副本**；下次运行预检命中即跳过。
> 可选环境变量：`CHROME_WIN_URL` / `CHROME_MAC_URL` / `CHROME_LINUX_URL`（覆盖下载源）、
> `CHROME_REMOTE_BASE`（默认 `/apps/文件上传/chrome`）。
> BDUSS/STOKEN 从浏览器登录 pan.baidu.com 后 F12 取，是长期登录凭据，请妥善保管。
> 详见 [`docs/FLOW.md`](docs/FLOW.md)。

> Worker 侧另有 Cloudflare secrets：`GH_PAT`（GitHub fine-grained token，Actions RW，
> 用于查 run + dispatch）与 `TRIGGER_TOKEN`（手动验收口令），
> 配置见 `cloudflare-worker/README.md`；与上表 GitHub secrets 互不相干。

## 本地运行

```bash
pip install -r requirements.txt
cp .env.example .env   # 填入四个飞书变量后 source/export

python runner.py --list            # 列出任务池里的任务（零依赖）
python runner.py --dry-run         # 任务池入口：跑全部任务但不推送
python runner.py --force           # 任务池入口：强制完整播报（下载任务只绕过调度）
python runner.py --redownload      # 下载任务：跳过同名去重强制重下（慎用）
python runner.py --only download_queue --dry-run # 单独冒烟队列（绕过调度门禁，去重保留）
python download_queue.py --dry-run  # 清单驱动冒烟：展开所有作业（零凭据、不下单）
python chrome_upload.py --dry-run   # [兼容层] 同上

# 直接调单任务（绕过任务池，调试用）
python margin_daily.py --dry-run   # 生成全部产物但不推送（验证取数）
python margin_daily.py             # 正常运行
python margin_daily.py --force     # 强制完整播报
python margin_daily.py --rebuild   # 只重建产物、不推送
python margin_daily.py --backfill  # 独立回填交易所历史（慢任务，单独跑）
```

## Cloudflare Worker 部署（已完成，2026-11-27）

- 线上：`https://margin.olymshop.xyz`（`/healthz`、`/trigger?token=<TRIGGER_TOKEN>&dry=1`）
- 自定义域用 `wrangler.jsonc` 的 `custom_domain: true` 绑定——**绕开 `dns_records:write` 权限**，
  `wrangler deploy` 自动建 proxied DNS 记录
- 凭据：wrangler OAuth 登录态；Worker secrets `GH_PAT` + `TRIGGER_TOKEN`
- 日常验收一条命令：`curl https://margin.olymshop.xyz/healthz`
- 详细部署与 5 个关键坑见 [`cloudflare-worker/README.md`](cloudflare-worker/README.md)。
  2026-11-28 起 GitHub 自带 cron 已停用（触发时间不准），Worker 是**唯一常规触发源**；
  它 dispatch `broadcast.yml` → `runner.py` 任务池，同时以 KV + probe 心跳留痕。

## 数据与产物说明

- **累积数据三个文件**（`两融历史数据.csv` / `exchange_mv_history.csv` /
  `board_turnover_cache.json`）由每次运行自动追加，Actions 会 commit 回仓库，
  形成版本化历史。**不要手动删除或改写**，删了图就只剩最近一段。
- **运行时产物**（`margin_chart.png`、`A股成交额市值监控*.png`、
  `A股两融数据可视化.html`、`两融快照_*.xlsx`、`两融板块监控_*.txt`）不入库，
  每次运行重建；Actions 会作为 artifact 保留 30 天。
- 两融数据为交易所 **T+1 发布**，16:45 跑的是前一交易日数据（设计如此）。
- 周末/节假日 cron 照跑，脚本走 `no_new_data` 分支，只发一条提示。

## 经验教训（2026-11-29 迅雷离线传接入）

**流程**：
1. **本地测试通过后才能提交推送到 GitHub 测试**。本地与 GitHub 是两个环境，分开判断、分开汇报，不混为一谈。
2. 遇到账号/套餐/配额这类外部事实（如迅雷 `task_create_count_limit`），**直接问，不要猜、不要反复试**——本次实测：免费 3 次/天，会员 500 次/天。
3. 接入现成代码前，先与「已验证可用的版本」逐项 diff。本次靠对比早期离线脚本才发现原库缺「刷新后立即回写链头」这个必挂缺陷。

**技术**：
- 轮换式凭据（`refresh_token`）刷新后必须立即落盘，否则下次运行必失败；CI 通过 `GH_SECRETS_PAT` 把新链头写回 GitHub Secret，实现跨 run 自接力（无需本机常驻）。
- workflow 里手动输入的优先级要显式控制，避免被旧 Secret 覆盖；测试时不要把凭据打印到日志。
- GitHub runner 网络会抖动（首次 HTTPS 握手超时、重试成功），单次网络失败不等于代码问题。
- 凭据文件（`.env.local` / `credentials.env`）只留在本地、不入库，CI 一律走 Secret，见 `.gitignore` 的 `.env.*` 规则。

## 常见问题

- **想立刻手动跑一次**：三选一——
  ① GitHub → Actions → 两融每日播报 → Run workflow（可勾 `force` / `dry` / `redownload`；
     `force` 只绕过调度窗口，同名文件仍会跳过；确需覆盖才勾 `redownload`）；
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
