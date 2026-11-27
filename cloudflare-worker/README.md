# margin-broadcast-trigger（Cloudflare Worker）

每个交易日 **16:45（北京时间）**的 cron 触发器：查询 GitHub Actions 今日是否
已启动过播报工作流，没有则调 GitHub API `workflow_dispatch` 启动
`broadcast.yml`（真正干活的是 GitHub Runner 上的 Python 流水线）。

## 为什么 Worker 只做触发器

Cloudflare Workers 免费版单次调用 CPU 上限 10ms，Python 运行时不支持
matplotlib/openpyxl 等 C 扩展包 —— 完整流水线（取数 + 绘图 + 表格）跑不了。
详见仓库根目录 README 的「架构」一节。

## 防重复设计

- Worker 触发前先查 GitHub：今日 16:00（北京时间）之后已有运行记录则跳过
- 即使两边同时触发（GH cron + Worker），concurrency 组让第二个排队，
  跑起来时数据已入库，走 `no_new_data` 分支 —— **永远不会双推飞书**

## 当前线上状态（2026-11-27 部署）

- Worker：`margin-broadcast-trigger`，线上 `https://margin-broadcast-trigger.forestcity.workers.dev`
- cron：`45 8 * * *`（UTC = 北京时间 16:45），由 `wrangler.jsonc` 随部署自动生效
- Secrets：`GH_PAT`（classic token，repo + workflow scope）、`TRIGGER_TOKEN`（手动验收用）
- 版本 ID：`dbe53670-61b2-4e2f-b62b-d63652cef653`
- 凭据用的是 wrangler OAuth 登录态（`workers:write` 等 scope）；环境变量里的 `CLOUDFLARE_API_TOKEN` 只有读权限，不能用于部署
- 注意：`observability` 在新版 wrangler（4.x）必须是对象 `{ "enabled": true }`，不能写 `true`

## 部署步骤

需要 Node.js ≥ 22（本机 `~/.nvm/versions/node/v24.22.3/bin`）。全程约 2 分钟。

### 方式 A：wrangler CLI（推荐）

```bash
cd cloudflare-worker

# 1. 登录 Cloudflare（会打开浏览器授权；wrangler 用 npx 免安装）
npx wrangler@latest login

# 2. 配置必填 secret：GitHub token
#    fine-grained token：仅本仓库 + Actions: Read and write
#    （创建地址：github.com/settings/personal-access-tokens/new）
npx wrangler@latest secret put GH_PAT

# 3. 发布（cron 触发器随 wrangler.jsonc 自动生效）
npx wrangler@latest deploy
```

### 方式 B：Cloudflare dashboard（不装 CLI）

1. 登录 Cloudflare → Workers & Pages → Create → Worker → 起名
   `margin-broadcast-trigger` → Deploy 一个占位脚本。
2. 编辑代码：把 `src/index.js` 全文粘贴进去（HTTP handlers + `scheduled`）。
3. Settings → Variables 添加 **Variables**（非机密）：
   `GH_OWNER` / `GH_REPO` / `GH_WORKFLOW` / `GH_REF`。
4. Settings → Variables → **Secrets** 添加 `GH_PAT`（GitHub token）。
5. Settings → Trigger Events → Add Cron Trigger：
   选 `Custom`，填 `45 8 * * *`（UTC，即北京时间 16:45）。

## 可选配置

| 名称 | 类型 | 说明 |
|---|---|---|
| `TRIGGER_TOKEN` | Secret | 配置后可用 `GET /trigger?token=xxx` 手动触发一次（验收/补跑） |

## 验证（部署后立刻可做，不用等明天）

```bash
# 1. 健康检查
curl https://<worker 域名>/healthz
# → {"ok":true,"service":"margin-broadcast-trigger",...}

# 2. 空跑验收：走完整链路（Worker → GitHub API → Runner 全流程），
#    但不推飞书、不改播报节奏。GitHub Actions 页面随之出现一次 dry-run 运行
curl "https://<worker 域名>/trigger?token=<TRIGGER_TOKEN>&dry=1"
# → {"at":"...","skipped":false,"gh":{"status":204,"ok":true},...}

# 3. （可选）补跑一次真实播报（会推飞书）：
curl "https://<worker 域名>/trigger?token=<TRIGGER_TOKEN>"
```

明天 16:45（北京时间）起，GH cron 与 Worker 双保险自动播报。
