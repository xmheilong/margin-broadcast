# 定时任务流程与任务池管理

> 架构：**Cloudflare Worker（唯一触发源）→ GitHub Actions `broadcast.yml` → `runner.py` 任务池**。
> GitHub 自带 cron 已于 2026-11-28 停用（触发时间不准）。Worker 源码无需为每个任务改动，
> 新增/卸载任务只动 `runner.py` 的 `TASKS` 注册表。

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
    F --> G2["task_chrome_upload<br/>每周日"]
    G1 --> H1["取数 → 图表/HTML/xlsx → 飞书播报"]
    G2 --> H2["双阶段队列<br/>download → upload"]
    H2 --> H2a["下载 3 平台稳定版<br/>win64 MSI / mac dmg / linux64 deb"]
    H2a -->|全部成功| H2b["上传百度网盘<br/>chrome/win64 · chrome/mac · chrome/linux64"]
    H2a -->|任一失败| H2c["上传阶段 3 个作业全跳过"]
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
| `chrome_upload` | 每周日（非周日自动跳过） | **已实现并注册** | `runner.py` → `chrome_upload.py` → `queues.py` + `baidu_upload.py` |

### chrome_upload 实现说明（稳定版 · 三平台）

| 平台 | 下载源（官方，URL 始终指向最新稳定版） | 网盘目录 |
|---|---|---|
| `win64` | `dl.google.com/dl/chrome/install/googlechromestandaloneenterprise64.msi`（MSI，~175MB） | `/apps/文件上传/chrome/win64/` |
| `mac` | `dl.google.com/chrome/mac/stable/GGRO/googlechrome.dmg` → 302 到 Universal dmg（~297MB，Intel + Apple Silicon） | `/apps/文件上传/chrome/mac/` |
| `linux64` | `dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb`（~152MB） | `/apps/文件上传/chrome/linux64/` |

- **三平台全下载成功才上传**：任一平台下载失败，上传阶段 3 个作业全部 `skipped`
  （由 `StageQueues` 阶段依赖保证）。
- **产物隔离**：每个下载作业的 artifacts 带平台前缀（`local_file_win64` /
  `local_file_mac` / `local_file_linux64`），上传作业各取各的，互不覆盖。
- **上传**：复用 `baidu_upload.py` 分片上传（precreate → superfile2 → create），
  凭据走 `BAIDU_ACCESS_TOKEN`；根目录 `CHROME_REMOTE_BASE` 可覆盖。
- **下载源覆盖**：`CHROME_WIN_URL` / `CHROME_MAC_URL` / `CHROME_LINUX_URL` 各自可覆盖。
- **临时文件**：默认系统临时目录（`CHROME_TMP_DIR` 可覆盖），三平台共 ~625MB；
  下载后不主动删除（便于失败重试/排查），需清理时手动删。
- **调度**：`task_chrome_upload` 检查 `weekday()==6`，非周日返回 `skipped`；
  `--force` 或 `--only chrome_upload` 可强制（测试/补跑）。
- **周日触发**：Worker 每天 08:45 UTC 都会 dispatch，任务池内按 weekday 过滤，
  无需 Worker 改 cron。
- **未做**：上传成功后暂不飞书通知（如需可复用 `feishu_app.send_text`）。

## 3. 双队列：下载 → 上传（阶段依赖）

`chrome_upload` 用 `queues.StageQueues` 保证「下载完成才能上传」：

```mermaid
flowchart TD
    S["task_chrome_upload(ctx)"] --> Q["StageQueues(dry_run=ctx.dry_run)"]
    Q --> DQ["DownloadQueue（FIFO · 3 个作业）"]
    DQ --> D1["win64: MSI"]
    DQ --> D2["mac: Universal dmg"]
    DQ --> D3["linux64: deb"]
    D1 --> DA["artifacts 带平台前缀<br/>local_file_win64 / _mac / _linux64"]
    D2 --> DA
    D3 --> DA
    DA --> CK{"3 平台下载<br/>全部 ok？"}
    CK -->|否| SKIP["upload 阶段 3 个作业全跳过<br/>标 status=skipped"]
    CK -->|是| UQ["UploadQueue（FIFO · 3 个作业）"]
    UQ --> U1["从 ctx.stage_artifacts 取各自文件"]
    U1 --> U2["分片上传 → chrome/win64/<br/>chrome/mac/ · chrome/linux64/"]
    SKIP --> R["汇总 {ok, status, stages}"]
    U2 --> R
```

要点：
- **硬依赖**：下载任一作业失败，上传阶段一个都不跑（不会传半截文件）。
- **产物透传**：下载作业返回 `artifacts={"local_file": ...}`，由 `StageQueues`
  注入 `ctx["stage_artifacts"]`，上传作业从那里取。
- **异常隔离**：单作业抛异常被记录为 `ok=False`，不炸队列。
- **dry-run**：`--dry-run` 下两阶段只打印流转，不真下载/上传。
- **不落盘**：Runner 每次干净检出，队列走内存，进程结束即清空。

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
    class task_chrome_upload {
        +call(ctx) dict
    }
    runner "1" o-- "*" TASKS
    TASKS --> task_margin_daily : 已注册
    TASKS --> task_chrome_upload : 已注册
    TaskContext --> task_margin_daily : ctx
    TaskContext --> task_chrome_upload : ctx
```

约定：
- 装饰器 `@register("名字")` 把函数按注册顺序追加进 `TASKS`。
- 任务函数签名 `fn(ctx) -> dict`；返回值进汇总 JSON 的 `tasks` 数组。
- 抛异常被捕获，**不阻断后续任务**；顶层 `status` 为 `error` 时 Actions 标红。
- 依赖**在函数内部 import**：`margin_daily` 顶层 import astock→numpy/pandas，
  顶层加载会让 `--list` 和其他任务因缺依赖一起挂掉。

## 5. 添加任务

```mermaid
flowchart LR
    A["写任务函数<br/>fn(ctx) -> dict"] --> B["加装饰器<br/>@register('name')"]
    B --> C["函数内声明调度规则<br/>如 weekday()==6"]
    C --> D["python runner.py --list<br/>确认已注册"]
    D --> E["python runner.py --only name --dry-run<br/>单任务冒烟"]
    E --> F["提交代码<br/>触发链路无需改动"]
```

模板（参考 `runner.py` 里的 `task_chrome_upload`）：

```python
@register("my_task")
def task_my_task(ctx):
    if not ctx.get("force") and datetime.datetime.now().weekday() != 0:
        return {"ok": True, "status": "skipped", "message": "非周一，跳过"}
    from queues import StageQueues    # 延迟 import；需要下载/上传时用双队列
    q = StageQueues(dry_run=ctx["dry_run"])
    q.download.add("拉取", download_fn, url=...)
    q.upload.add("上传", upload_fn)
    return q.run(ctx)
```

注意：Worker 和 `broadcast.yml` 只透传 `force` / `dry` 两个通用开关，
任务特有参数走 `ctx` 的扩展字段或环境变量（GitHub Secrets）。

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
python queues.py                                 # 双队列自检（阶段依赖 + dry-run）
python chrome_upload.py --dry-run                # chrome 任务独立冒烟
python runner.py --only margin_daily --dry-run   # 单任务（需业务依赖）
python runner.py --only chrome_upload --dry-run  # 强制绕过周日门禁 + dry-run
curl "https://margin.olymshop.xyz/trigger?token=<TRIGGER_TOKEN>&dry=1&force=1"
```
