# 定时任务流程与任务池管理

> 架构：**Cloudflare Worker（唯一触发源）→ GitHub Actions `broadcast.yml` → `runner.py` 任务池**。
> GitHub 自带 cron 已于 2026-11-28 停用（触发时间不准）。Worker 源码无需为每个任务改动。
> 播报类任务改 `runner.py` 的 `TASKS` 注册表；**网盘下载任务改 `netdisk_tasks.json` 清单**。

## 1. 总览流程

```mermaid
flowchart TD
    A["Cloudflare Worker cron<br/>45 8 * * *（北京 16:45）"] --> B{"今日已启动过？<br/>查 broadcast.yml 最近 run"}
    B -->|是| Z["skipped<br/>KV + probe 心跳留痕"]
    B -->|否| C["workflow_dispatch<br/>broadcast.yml（force / dry）"]
    C --> D["concurrency 排队<br/>ubuntu-latest Runner"]
    D --> E["python runner.py"]
    E --> F["读取 TASKS 注册表<br/>按调度规则筛出今日任务"]
    F --> G1["task_margin_daily<br/>工作日"]
    F --> G2["task_download_queue<br/>读 netdisk_tasks.json · 按 weekdays 调度"]
    G1 --> H1["取数 → 图表/HTML/xlsx → 飞书播报"]
    G2 --> H2["展开作业：fixed 静态 / github_release 查最新 release"]
    H2 --> H2a{"版本目录 {平台}/{版本}/<br/>已有安装包？"}
    H2a -->|全有| H2b["up_to_date<br/>整段跳过"]
    H2a -->|缺平台| H2c["百度 cloud_dl / 迅雷 UPLOAD_TYPE_URL<br/>各自写 {平台}/{tag或etag}/ 不经 Runner"]
    H2c --> H2d["落盘到版本目录<br/>与旧版本物理隔离，无 (1) 副本"]
    H1 --> I["执行汇总 JSON<br/>status / feishu_ok"]
    H2 --> I
    I --> J{"校验通过？"}
    J -->|否| K["Actions 标红 + 飞书告警"]
    J -->|是| L["累积数据 commit 回仓库"]
```

本机兜底（独立于 Worker，只在 Worker 故障时生效）：

```mermaid
flowchart LR
    N["Windows 计划任务<br/>22:30 · MarginBroadcastBackup"] --> N1["nightly.py --check<br/>仓库 CSV 日期 vs 交易所最新日"]
    N1 -->|已播报| N2["静默退出"]
    N1 -->|未播报| N3["gh workflow run broadcast.yml"]
    N3 -->|确认新 run| N4["飞书 webhook 提醒"]
    N3 -->|未生效| N5["本机跑 margin_daily.py<br/>经 API 回传三份累积数据"]
```

## 2. 当前任务清单

| 任务名 | 调度 | 实现状态 | 代码位置 |
|---|---|---|---|
| `margin_daily` | 工作日（周末走 `no_new_data` 分支，只发提示） | **已实现并注册** | `runner.py` → `margin_daily.py` |
| `download_queue` | 按清单各任务 `weekdays`（默认周日） | **已实现并注册** | `runner.py` → `download_queue.py` → `netdisk_tasks.json` → `baidu_offline.py` / `xunlei_offline.py` |
| `chrome_upload` | （兼容别名） | **已实现并注册** | 转调 `download_queue` |

### download_queue 实现说明（清单驱动的下载队列）

唯一真相源是 `netdisk_tasks.json`。`download_queue.py` 读清单 → 按每个任务的
`schedule.weekdays` 过滤 → 展开作业 → 同步；单作业失败不阻断其他。

两种任务类型：
- `fixed`：静态作业写在清单 `jobs` 里（chrome 三平台 × 两网盘共 6 条原样迁入）。
- `github_release`：运行时查 `GET /repos/{repo}/releases/latest` 取最新 tag + assets，
  每个 asset 都展开成「文件 × 网盘」作业（不依赖平台映射，子目录名从文件名派生），
  `browser_download_url` 的 302 会解析成最终直链再传给网盘，版本目录用 tag。
  当前有 `sheying2013/OpenBrowser`（4 个 asset），`exclude` 可按文件名停推某个。

版本目录：`fixed` 作业用源 URL 的 ETag，`github_release` 用 release tag（如 `v1.0.31`）。
百度云盘与迅雷云盘是**两个独立网盘**，各自维护同一路径结构，互不覆盖。
通用能力在 `baidu_offline.py` / `xunlei_offline.py`（同签名 `sync_job()`，支持预置 `version`）。
2026-11-29 已实测迅雷三平台真实落盘并幂等复查 `up_to_date`。

### chrome 三平台作业说明（稳定版）

| 平台 | 下载源（官方，URL 始终指向最新稳定版） | 网盘目录 |
|---|---|---|
| `win64` | `dl.google.com/dl/chrome/install/googlechromestandaloneenterprise64.msi`（MSI，~175MB） | `/apps/文件上传/chrome/win64/` |
| `mac` | `dl.google.com/chrome/mac/stable/GGRO/googlechrome.dmg` → 302 到 Universal dmg（~297MB，Intel + Apple Silicon） | `/apps/文件上传/chrome/mac/` |
| `linux64` | `dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb`（~152MB） | `/apps/文件上传/chrome/linux64/` |

- **零 Runner 中转**（2026-11-28 改造）：旧方案在 Runner 下载 625MB 再分片上传，
  慢且频繁 write timeout。现在改为百度 `cloud_dl` 离线下载——百度服务器直接
  从 Google URL 拉取，常命中秒传（`rapid_download=1`），全程不经 Runner。
- **版本目录隔离**：`HEAD` 三平台 URL 取 ETag → xpan list 查
  `/apps/文件上传/chrome/{平台}/{etag}/` 里是否已有安装包。缺哪个平台就只拉哪个，
  全有则 `up_to_date` 整段跳过。`save_path` 传版本目录，百度在里面创建原名文件——
  **每个版本一个独立目录，永不产生 `(1)` 副本**。
- **为什么不用 state 标记**：早期方案把 ETag 编码进标记文件名，但删旧文件触发
  百度风控（`filemanager delete` errno=132）；版本目录隔离无需任何删除/重命名，
  从源头规避，也省掉 `BAIDU_ACCESS_TOKEN` 依赖。
- **鉴权**：`cloud_dl` 是网页端接口，用 `BAIDU_BDUSS` / `BAIDU_STOKEN` /
  `BAIDU_CVSRF`（GitHub Secrets，从浏览器 Cookie 取），**不是** OAuth token。
- **失败降级**：HEAD / list / 下单任一异常都不误判"已最新"，照常重新拉取。
- **下载源覆盖**：`CHROME_WIN_URL` / `CHROME_MAC_URL` / `CHROME_LINUX_URL` 各自可覆盖。
- **调度**：每个任务在 `netdisk_tasks.json` 里写 `schedule.weekdays`（周日=6），
  非窗口返回 `skipped`；`--force` 或 `--only download_queue` **只绕过调度窗口**，
  同名去重预检始终保留（手动触发与定时触发同一条链）；只有显式 `--redownload`
  才跳过去重强制重下（旧名 `chrome_upload` 为兼容别名）。
- **每天触发**：Worker 每天 08:45 UTC 都会 dispatch，任务池内按清单 weekdays 过滤，
  无需 Worker 改 cron。
- **未做**：拉取成功后暂不飞书通知（如需可复用 `feishu_app.send_text`）。

## 3. Chrome 离线下载链路（百度 cloud_dl / 迅雷 URL 离线）

队列逐个作业按 `driver` 调 `baidu_offline.sync_job()` 或 `xunlei_offline.sync_job()`，
不再用 `queues.StageQueues` 下载上传：

```mermaid
flowchart TD
    S["task_download_queue(ctx)"] --> M["读 netdisk_tasks.json<br/>按 weekdays 筛任务"]
    M --> H["fixed 作业 HEAD ETag<br/>github_release 查 latest release 取 tag"]
    H --> Q{"逐作业列版本目录 {平台}/{版本}/<br/>有包？"}
    Q -->|有| SKIP["up_to_date<br/>跳过该作业"]
    Q -->|缺| A1{"driver？"}
    A1 -->|baidu| B1["cloud_dl add_task<br/>save_path = {平台}/{版本}/"]
    A1 -->|xunlei| X1["POST /files UPLOAD_TYPE_URL<br/>parent_id = {平台}/{版本}/ 目录 ID"]
    B1 --> B2["百度服务器拉取<br/>rapid_download 秒传优先"]
    X1 --> X2["迅雷服务器拉取<br/>URL 直连离线"]
    B2 --> W["轮询各自任务状态<br/>百度 list_task / 迅雷 tasks?type=offline"]
    X2 --> W
    W --> CK{"全部成功？"}
    CK -->|否| ERR["返回 error<br/>下次预检仍缺，自动重拉"]
    CK -->|是| M["落盘完成<br/>版本目录即状态，无额外标记"]
    SKIP --> R["汇总 {ok, status, stages}"]
    ERR --> R
    M --> R
```

要点：
- **不经 Runner**：625MB 由网盘服务器从 Google 直拉，Runner 只发 API 请求（几 KB）。
- **版本目录即状态**：`fixed` 作业用源 URL 的 ETag（chrome 官方 URL 固定、ETag 随版本变），
  `github_release` 作业用 release tag（如 `v1.0.31`，一眼可读）。两个驱动都在
  `{平台}/{版本}/` 里创建原名文件。旧版本目录保留，新版本另建，物理隔离——
  **彻底无 `(1)` 副本，也无需删除/重命名操作**。
- **双网盘并列**：同一平台各有百度、迅雷一条作业；一个失败不影响另一个，也互不覆盖。
  迅雷作业由 `sync_jobs` 聚合处理：共享一个会话先全部预检+下单，再一轮查询统一轮询，
  多个云添加并行（下载在迅雷服务器侧，Runner 不下行）；百度作业仍逐条等待。
  轮换式 refresh_token 只能开一个会话，故并行是「一起下单、一起等」，不是多线程各自鉴权。
- **逐作业增量**：只拉缺失的作业，已存在的跳过（如只有 mac 更新就只拉两条 mac 作业）。
- **失败降级**：HEAD / list / 下单异常一律按"未命中"处理，照常重试，不漏文件。
- **dry-run**：`--dry-run` 会展开清单（含查 GitHub release）并打印各作业版本目录，
  但**不下单、不消耗网盘额度**。
- **迅雷链头**：refresh_token 轮换式，刷新后由代码原子回写 `.env.local`；
  CI 再把新链头写回 GitHub Secret（需 `GH_SECRETS_PAT`），下次 run 自动接力。
  当前账号会员 500 次/天。
- `queues.py` 仍保留在仓库（通用双队列工具），但 chrome 任务已不再使用它。

## 4. 任务注册机制

```mermaid
classDiagram
    class runner {
        +TASKS: list~tuple~
        +register(name) decorator
        +main(argv) int
    }
    class TaskContext {
        +dry_run: bool
        +force: bool
        +rebuild: bool
    }
    class task_margin_daily {
        +call(ctx) dict
    }
    class task_download_queue {
        +call(ctx) dict
    }
    class task_chrome_upload {
        +call(ctx) dict
    }
    runner "1" o-- "*" TASKS
    TASKS --> task_margin_daily : 已注册
    TASKS --> task_download_queue : 已注册
    TASKS --> task_chrome_upload : 兼容别名
    TaskContext --> task_margin_daily : ctx
    TaskContext --> task_download_queue : ctx
```

约定：
- 装饰器 `@register("名字")` 把函数按注册顺序追加进 `TASKS`。
- 任务函数签名 `fn(ctx) -> dict`；返回值进汇总 JSON 的 `tasks` 数组。
- 抛异常被捕获，**不阻断后续任务**；顶层 `status` 为 `error` 时 Actions 标红。
- 依赖**在函数内部 import**：`margin_daily` 顶层 import astock→numpy/pandas，
  顶层加载会让 `--list` 和其他任务因缺依赖一起挂掉。

## 5. 添加任务

**网盘下载任务不改本节代码**，只改 `netdisk_tasks.json`：
- `fixed`：在 `tasks` 加一条带 `jobs` 的 dict；
- `github_release`：加一条带 `repo` 的 dict（说「添加 `<URL>`」即走这种，
  运行时自动发现最新 release + 全部 asset，302 自动解析成直链，同 tag 不重拉）。

下面说的是**播报类任务**（写函数 + 注册）的流程：

```mermaid
flowchart LR
    A["写任务函数<br/>fn(ctx) -> dict"] --> B["加装饰器<br/>@register('name')"]
    B --> C["函数内声明调度规则<br/>如 weekday()==6"]
    C --> D["python runner.py --list<br/>确认已注册"]
    D --> E["python runner.py --only name --dry-run<br/>单任务冒烟"]
    E --> F["提交代码<br/>触发链路无需改动"]
```

模板：

```python
@register("my_task")
def task_my_task(ctx):
    if not ctx.get("force") and datetime.datetime.now().weekday() != 0:
        return {"ok": True, "status": "skipped", "message": "非周一，跳过"}
    from my_module import do_work    # 依赖延迟 import，别拖垮整个池子
    return do_work(ctx)
```

注意：Worker 和 `broadcast.yml` 透传 `force` / `dry` / `only` / `redownload` 四个通用开关
（`force` 只绕过调度窗口，`redownload` 才跳过同名去重），任务特有参数走 `ctx` 的扩展字段
或环境变量（GitHub Secrets）。

## 6. 卸载 / 停用任务

```mermaid
flowchart LR
    A["删除 @register 注册行<br/>或整段函数"] --> B["清理专属 workflow / secrets<br/>（如有）"]
    B --> C["python runner.py --list<br/>确认已不在池中"]
    C --> D["提交代码"]
```

- **临时停用**：保留函数、注释掉 `@register` 一行即可，随时恢复。
- **彻底卸载**：删函数 + 删专属 workflow + 清理 `README.md` 的 Secrets/结构条目。
- 卸载后 Worker 无需改动：它只 dispatch 工作流，不关心池里有几个任务。

## 7. 验证入口

```bash
python runner.py --list                          # 零依赖列出任务
python queues.py                                 # 双队列自检（通用工具，chrome 已不用）
python download_queue.py --dry-run              # 清单冒烟：展开所有作业版本目录（零凭据、不下单）
python chrome_upload.py --dry-run                # [兼容层] 同上
python xunlei_offline.py --url <源URL> --filename <文件名> \
  --remote-dir /apps/文件上传/chrome/win64 --key smoke --dry-run  # 迅雷单作业冒烟
python runner.py --only margin_daily --dry-run   # 单任务（需业务依赖）
python runner.py --only download_queue --dry-run # 强制绕过周日门禁 + dry-run
curl "https://margin.olymshop.xyz/trigger?token=<TRIGGER_TOKEN>&dry=1&force=1"

# Actions 里单独真实跑 chrome（验证 BDUSS 等 Secrets）：
#   broadcast.yml → Run workflow → only=download_queue, force=true
# 注意 force 只绕过调度窗口，同名文件仍会 up_to_date 跳过（不会刷重复副本）；
# 确需覆盖坏文件时才勾 redownload=true。
# 日志应见 3 条 "cloud_dl add_task → .../{etag}/"，迅雷作业刷新后新链头会自动
# 写回 Secret；2026-11-29 已实测三平台双网盘真实落盘 + 重复触发幂等。
```
