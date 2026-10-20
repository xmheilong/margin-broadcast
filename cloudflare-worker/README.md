# margin-broadcast-trigger（Cloudflare Worker）

每个交易日 **16:45（北京时间）**的 cron 触发器：查询 GitHub Actions 今日是否
已启动过播报工作流，没有则调 GitHub API `workflow_dispatch` 启动
`broadcast.yml`（真正干活的是 GitHub Runner 上的 Python 流水线）。

## 为什么 Worker 只做触发器

Cloudflare Workers 免费版单次调用 CPU 上限 10ms，Python 运行时不支持
matplotlib/openpyxl 等 C 扩展包 —— 完整流水线（取数 + 绘图 + 表格）跑不了。
详见仓库根目录 README 的「架构」一节。

## 部署步骤

需要 Node.js 环境（本机已有 Node 22，或用 Cloudflare  dashboard 纯网页部署）。

### 方式 A：wrangler CLI

```bash
cd cloudflare-worker

# 1. 安装 wrangler（本机已装 Node 22；不要全局装，用 npx 或本地依赖）
npm install wrangler        # 或: npx wrangler@latest <命令>

# 2. 登录 Cloudflare（会打开浏览器授权）
npx wrangler login

# 3. 配置必填 secret：GitHub token
#    fine-grained token：本仓库 Actions: write + Contents: read
#    （或经典 token 勾 repo scope）
npx wrangler secret put GH_PAT

# 4. 发布（cron 触发器随 wrangler.jsonc 自动生效）
npx wrangler deploy
```

### 方式 B：Cloudflare dashboard（不装 CLI）

1. 登录 Cloudflare → Workers & Pages → Create → Worker → 起名
   `margin-broadcast-trigger` → Deploy 一个占位脚本。
2. 编辑代码：把 `src/index.js` 全文粘贴进去（HTTP  handlers + `scheduled`）。
3. Settings → Variables 添加 **Variables**（非机密）：
   `GH_OWNER` / `GH_REPO` / `GH_WORKFLOW` / `GH_REF`。
4. Settings → Variables → **Secrets** 添加 `GH_PAT`（GitHub token）。
5. Settings → Trigger Events → Add Cron Trigger：
   选 `Custom`，填 `45 8 * * *`（UTC，即北京时间 16:45）。

## 可选配置

| 名称 | 类型 | 说明 |
|---|---|---|
| `TRIGGER_TOKEN` | Secret | 配置后可用 `GET /trigger?token=xxx` 手动触发一次（验收/补跑） |
| `SANDBOX_URL` + `SANDBOX_KEY` | Secret | 迁移期兜底：dispatch 失败时 ping 旧沙箱 `/api/refresh`；退役沙箱后可删 |

## 验证

```bash
curl https://<worker 域名>/healthz
# → {"ok":true,"service":"margin-broadcast-trigger",...}

curl "https://<worker 域名>/trigger?token=<TRIGGER_TOKEN>"   # 手动触发一次
# → {"at":"...","skipped":false,"gh":{"status":204,"ok":true},...}
```

GitHub 侧随后可在 Actions 页面看到 `两融每日播报` 的一次运行。

## 本地开发/试跑（不部署）

```bash
npx wrangler dev --test-scheduled   # 本地起服务，可用 curl 触发
curl "http://localhost:8787/__scheduled?cron=45+8+*+*+*"   # 模拟 cron 触发
```
