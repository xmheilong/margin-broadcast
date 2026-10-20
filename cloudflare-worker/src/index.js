/**
 * 两融每日播报 — Cloudflare Worker 定时触发器
 *
 * 每个交易日 16:45（北京时间 = UTC 08:45，中国无夏令时）触发：
 *   1. 查询 GitHub Actions：今日 16:00（北京时间）之后是否已有播报工作流被启动过
 *      —— 有则跳过（避免与 GitHub 自己的 cron 重复触发）
 *   2. 没有则调 GitHub API workflow_dispatch 启动 broadcast.yml，
 *      真正干活的是 GitHub Runner 上的 Python 流水线（取数 + 图表 + 飞书推送）
 *   3. dispatch 失败时（可选）回退 ping 旧沙箱 /api/refresh 保底
 *
 * 为什么 Worker 只做触发器、不跑完整流水线：
 *   Cloudflare Workers 免费版单次调用 CPU 上限 10ms，且 Python 运行时
 *   （Pyodide/WASM）不支持 matplotlib/openpyxl 等带 C 扩展的包，
 *   取数 + 绘图 + 表格的完整流水线无法在 Worker 内运行。
 *
 * Secrets（wrangler secret put <NAME>）：
 *   GH_PAT          必填。GitHub fine-grained token（Actions: write + Contents: read），
 *                   或经典 token（repo scope）。用于调 workflow_dispatch API。
 *   TRIGGER_TOKEN   选填。配置后 GET /trigger?token=xxx 可手动触发一次（验收用）。
 *   SANDBOX_URL     选填。旧沙箱地址（迁移期兜底），如 https://xxx.app.workbuddy.host
 *   SANDBOX_KEY     选填。旧沙箱 refresh 口令。两者都配置才启用兜底 ping。
 *
 * Vars（wrangler.jsonc，非机密）：
 *   GH_OWNER / GH_REPO / GH_WORKFLOW / GH_REF
 */

const GH_API = "https://api.github.com";

function ghHeaders(env) {
  return {
    "Authorization": `Bearer ${env.GH_PAT}`,
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "margin-broadcast-worker",
    "Content-Type": "application/json",
  };
}

/** 今日 16:00（北京时间）对应的 UTC 时刻。cron 在 UTC 08:45 触发，
 *  此时 UTC 日期与北京时间同日，故直接用当前 UTC 日期拼 08:00。 */
function todayWindowStartUtc(now = new Date()) {
  return Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate(), 8, 0, 0);
}

async function listRecentRuns(env) {
  const url = `${GH_API}/repos/${env.GH_OWNER}/${env.GH_REPO}/actions/workflows/${env.GH_WORKFLOW}/runs?per_page=10`;
  const resp = await fetch(url, { headers: ghHeaders(env) });
  if (!resp.ok) {
    throw new Error(`列出工作流运行失败 HTTP ${resp.status}: ${(await resp.text()).slice(0, 200)}`);
  }
  const j = await resp.json();
  return j.workflow_runs || [];
}

async function dispatchWorkflow(env) {
  const url = `${GH_API}/repos/${env.GH_OWNER}/${env.GH_REPO}/actions/workflows/${env.GH_WORKFLOW}/dispatches`;
  const resp = await fetch(url, {
    method: "POST",
    headers: ghHeaders(env),
    body: JSON.stringify({ ref: env.GH_REF || "main" }),
  });
  // 204 = 已接受； GitHub 对同一 ref 的重复 dispatch 也返回 204
  return { status: resp.status, ok: resp.status === 204, body: resp.ok ? "" : (await resp.text()).slice(0, 300) };
}

/** 执行一次触发逻辑（cron 与 /trigger 共用）。返回结构化结果。 */
async function doTrigger(env) {
  const out = { at: new Date().toISOString(), skipped: false, gh: null, sandbox: null };

  // 1) 今日是否已触发过（16:00 北京时间之后有运行记录就跳过，防重复）
  try {
    const windowStart = todayWindowStartUtc();
    const runs = await listRecentRuns(env);
    const already = runs.filter((r) => Date.parse(r.created_at) >= windowStart);
    if (already.length > 0) {
      out.skipped = true;
      out.gh = { ok: true, note: `今日已启动过 ${already.length} 个运行，跳过` };
      return out;
    }
  } catch (e) {
    // 查询失败不拦截，继续尝试 dispatch（宁可重复也别漏）
    out.gh = { ok: false, note: `查询运行记录失败: ${e}` };
  }

  // 2) dispatch GitHub Actions
  try {
    out.gh = await dispatchWorkflow(env);
  } catch (e) {
    out.gh = { ok: false, error: String(e) };
  }

  // 3) 可选兜底：dispatch 失败时 ping 旧沙箱 refresh（迁移期用）
  if (!(out.gh && out.gh.ok) && env.SANDBOX_URL && env.SANDBOX_KEY) {
    try {
      const u = `${env.SANDBOX_URL.replace(/\/+$/, "")}/api/refresh?key=${encodeURIComponent(env.SANDBOX_KEY)}&force=1`;
      const resp = await fetch(u, { headers: { "User-Agent": "margin-broadcast-worker" } });
      out.sandbox = { status: resp.status };
    } catch (e) {
      out.sandbox = { error: String(e) };
    }
  }
  return out;
}

export default {
  /** Cron Trigger：每个交易日 UTC 08:45 = 北京时间 16:45 */
  async scheduled(event, env, ctx) {
    const result = await doTrigger(env);
    console.log(JSON.stringify({ event: "scheduled", cron: event.cron, ...result }));
  },

  /** HTTP：健康检查 + 手动触发（需配置 TRIGGER_TOKEN） */
  async fetch(request, env) {
    const url = new URL(request.url);

    if (url.pathname === "/healthz") {
      return Response.json({
        ok: true,
        service: "margin-broadcast-trigger",
        time: new Date().toISOString(),
        schedule: "每个交易日 16:45（北京时间）",
        gh: { owner: env.GH_OWNER, repo: env.GH_REPO, workflow: env.GH_WORKFLOW },
      });
    }

    if (url.pathname === "/trigger") {
      if (!env.TRIGGER_TOKEN) {
        return Response.json({ ok: false, error: "未配置 TRIGGER_TOKEN，手动触发已禁用" }, { status: 403 });
      }
      if (url.searchParams.get("token") !== env.TRIGGER_TOKEN) {
        return Response.json({ ok: false, error: "token 不正确" }, { status: 403 });
      }
      const result = await doTrigger(env);
      return Response.json(result);
    }

    return new Response("margin-broadcast-trigger 运行中。GET /healthz 查看状态。", {
      status: 200,
      headers: { "content-type": "text/plain; charset=utf-8" },
    });
  },
};
