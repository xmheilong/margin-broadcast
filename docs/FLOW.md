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
    G2 --> H2["HEAD 取 3 平台 ETag"]
    H2 --> H2a{"网盘已有 state 标记？"}
    H2a -->|是| H2b["up_to_date<br/>整段跳过"]
    H2a -->|否| H2c["百度 cloud_dl 离线拉取<br/>服务器直连 Google URL，不经 Runner"]
    H2c --> H2d["3 平台任务全成功<br/>写 state 标记（含 ETag）"]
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
| `chrome_upload` | 每周日（非周日自动跳过） | **已实现并注册** | `runner.py` → `chrome_upload.py` → 百度 `cloud_dl`（离线下载） |

### chrome_upload 实现说明（稳定版 · 三平台）

| 平台 | 下载源（官方，URL 始终指向最新稳定版） | 网盘目录 |
|---|---|---|
| `win64` | `dl.google.com/dl/chrome/install/googlechromestandaloneenterprise64.msi`（MSI，~175MB） | `/apps/文件上传/chrome/win64/` |
| `mac` | `dl.google.com/chrome/mac/stable/GGRO/googlechrome.dmg` → 302 到 Universal dmg（~297MB，Intel + Apple Silicon） | `/apps/文件上传/chrome/mac/` |
| `linux64` | `dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb`（~152MB） | `/apps/文件上传/chrome/linux64/` |

- **零 Runner 中转**（2026-11-28 改造）：旧方案在 Runner 下载 625MB 再分片上传，
  慢且频繁 write timeout。现在改为百度 `cloud_dl` 离线下载——百度服务器直接
  从 Google URL 拉取，常命中秒传（`rapid_download=1`），全程不经 Runner。
- **版本预检**：`HEAD` 三平台 URL 取 ETag → xpan list 查网盘根目录是否有
  `state_w{etag}_m{etag}_l{etag}.json` 标记。命中则 `up_to_date` 整段跳过。
  三平台 ETag 都来自官方稳定版入口（随版本更新自动变化）。
- **标记只在成功后写**：三个离线任务全部完成才写 state 标记，避免"标记已写但文件没拿到"。
  标记是个几百字节的小文件，复用 `baidu_upload.py` 上传（走 `BAIDU_ACCESS_TOKEN`），
  失败只告警不致命——下次会重拉，不会漏文件。
- **鉴权**：`cloud_dl` 是网页端接口，用 `BAIDU_BDUSS` / `BAIDU_STOKEN` /
  `BAIDU_CVSRF`（GitHub Secrets，从浏览器 Cookie 取），**不是** OAuth token
  ——后者只用于写标记文件和 `baidu-upload-test.yml`。
- **失败降级**：HEAD / list / 下单任一异常都不误判"已最新"，照常重新拉取。
- **下载源覆盖**：`CHROME_WIN_URL` / `CHROME_MAC_URL` / `CHROME_LINUX_URL` 各自可覆盖。
- **调度**：`task_chrome_upload` 检查 `weekday()==6`，非周日返回 `skipped`；
  `--force` 或 `--only chrome_upload` 可强制（测试/补跑）。
- **周日触发**：Worker 每天 08:45 UTC 都会 dispatch，任务池内按 weekday 过滤，
  无需 Worker 改 cron。
- **未做**：拉取成功后暂不飞书通知（如需可复用 `feishu_app.send_text`）。

## 3. Chrome 离线下载链路（cloud_dl）

`chrome_upload` 直接调百度离线下载接口，不再用 `queues.StageQueues` 下载上传：

```mermaid
flowchart TD
    S["task_chrome_upload(ctx)"] --> H["HEAD 三平台 URL<br/>取 ETag（随版本变化）"]
    H --> Q{"xpan list 网盘根目录<br/>有 state 标记？"}
    Q -->|是| SKIP["up_to_date<br/>整段跳过"]
    Q -->|否| A1["cloud_dl add_task ×3<br/>source_url = Google 官方 URL"]
    A1 --> A2["百度服务器拉取<br/>rapid_download 秒传优先"]
    A2 --> W["轮询 list_task<br/>等 3 个任务完成"]
    W --> CK{"全部成功？"}
    CK -->|否| ERR["返回 error<br/>不写标记（下次重拉）"]
    CK -->|是| M["写 state 标记<br/>文件名编码 3 个 ETag"]
    SKIP --> R["汇总 {ok, status, stages}"]
    ERR --> R
    M --> R
```

要点：
- **不经 Runner**：625MB 由百度服务器从 Google 直拉，Runner 只发 API 请求（几 KB）。
- **ETag 判版本**：官方稳定版 URL 固定，ETag 随版本变化；标记文件名编码三个 ETag，
  三者都匹配才跳过，任一平台更新就整批重拉。
- **先成功后写标记**：任一任务失败都不写标记，保证"标记存在 = 三平台都已到位"。
- **失败降级**：HEAD / list / 下单异常一律按"未命中"处理，照常重试，不漏文件。
- **dry-run**：`--dry-run` 只打印流转，不 HEAD、不下单、不写标记。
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

模板：

```python
@register("my_task")
def task_my_task(ctx):
    if not ctx.get("force") and datetime.datetime.now().weekday() != 0:
        return {"ok": True, "status": "skipped", "message": "非周一，跳过"}
    from my_module import do_work    # 依赖延迟 import，别拖垮整个池子
    return do_work(ctx)
```

注意：Worker 和 `broadcast.yml` 透传 `force` / `dry` / `only` 三个通用开关，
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
python queues.py                                 # 双队列自检（通用工具，chrome 已不用）
python chrome_upload.py --dry-run                # chrome 任务独立冒烟（零凭据）
python runner.py --only margin_daily --dry-run   # 单任务（需业务依赖）
python runner.py --only chrome_upload --dry-run  # 强制绕过周日门禁 + dry-run
curl "https://margin.olymshop.xyz/trigger?token=<TRIGGER_TOKEN>&dry=1&force=1"

# Actions 里单独真实跑 chrome（验证 BDUSS 等 Secrets）：
#   broadcast.yml → Run workflow → only=chrome_upload, force=true
# 日志应见 3 条 "cloud_dl add_task" + 1 条 "已写标记"，约 1 分钟完成。
```
