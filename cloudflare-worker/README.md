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

## 当前线上状态（2026-11-27 部署 + 自定义域）

- Worker：`margin-broadcast-trigger`
- **自定义域（本机可直连验收）**：`https://margin.olymshop.xyz`
  - `GET /healthz` → `{"ok":true,...}`（2026-11-27 实测 http=200）
  - `GET /trigger?token=<TRIGGER_TOKEN>&dry=1[&force=1]` → `{"gh":{"status":204,"ok":true}}`（实测通过，dry 不推飞书）
  - 绑定方式：`wrangler.jsonc` 的 `routes: [{pattern:"margin.olymshop.xyz", zone_name:"olymshop.xyz", custom_domain:true}]`，`wrangler deploy` 自动建 proxied DNS 记录 —— **无需 `dns_records:write` 权限**（wrangler 走 Workers API；直接调 DNS/`workers/domains` REST 写接口会 403/405）
- cron：`45 8 * * *`（UTC = 北京时间 16:45），随 `wrangler deploy` 自动生效
- Secrets：`GH_PAT`（fine-grained token，Contents RW + Actions RW）、`TRIGGER_TOKEN`
- 观测面：每次 `scheduled` 执行会 ① 写 KV（`margin-trigger-log`，key 形如 `hb-dispatched-ok-2026-11-27-03-50`）② dispatch `probe.yml` 心跳留痕
- 凭据用 wrangler OAuth 登录态；`CLOUDFLARE_API_TOKEN` 环境变量那个只有读权限，不能部署

## 关键坑（务必保留）

1. **`observability` 必须是对象**：wrangler 4.x 不接受 `"observability": true`，要写 `{ "enabled": true }`。
2. **scheduled 的 10ms CPU 很紧**：预检 `listRecentRuns` 用 `per_page=10` 会解析 ~60KB JSON 耗尽 CPU，导致 dispatch 之后的 KV/心跳留痕被掐断（表现为"有 broadcast run 但没 heartbeat"）——**必须 `per_page=1`**（runs 按时间倒序，取最近一条即可判断今日是否已跑过）。
3. **改 crons 后一定要 `wrangler deploy`**：只改 `wrangler.jsonc` 不部署，线上 schedule 不变（调试时踩过：以为没触发，其实根本没生效）。
4. **CF cron 是"分钟级"但会抖动**：精确到分的 cron 测试要给足提前量（≥3 分钟部署完成），否则像"没触发"。
5. **本机连不上 `workers.dev` 与 `wrangler tail`**（域名污染 + WebSocket 被代理证书拦截）：用自定义域 + KV/probe 心跳两个观测面替代，不要依赖 tail。

## 验证（部署后立刻可做，不用等明天）

```bash
# 1. 健康检查
curl https://margin.olymshop.xyz/healthz
# → {"ok":true,"service":"margin-broadcast-trigger",...}

# 2. 空跑验收：走完整链路（Worker → GitHub API → Runner 全流程），不推飞书
curl "https://margin.olymshop.xyz/trigger?token=<TRIGGER_TOKEN>&dry=1"
# → {"at":"...","skipped":false,"gh":{"status":204,"ok":true},...}
# GitHub Actions 随即出现一条 broadcast run（dry）+ 一条 probe 心跳

# 3. 查 KV 留痕（keys 接口可读，value 接口不可靠——状态编码在 key 名里）
curl -H "Authorization: Bearer <CF_OAUTH_OR_API_TOKEN>" \
  "https://api.cloudflare.com/client/v4/accounts/<ACCT>/storage/kv/namespaces/b377949ec13e4547a36ab4e74f85d643/keys"
```
