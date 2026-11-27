/**
 * 两融每日播报 — Cloudflare Worker 定时触发器
 *
 * 每个交易日 16:45（北京时间 = UTC 08:45，中国无夏令时）触发：
 *   1. 查询 GitHub Actions：今日 16:00（北京时间）之后是否已有播报工作流被启动过
 *      —— 有则跳过（避免与 GitHub 自己的 cron 重复触发）
 *   2. 没有则调 GitHub API workflow_dispatch 启动 broadcast.yml，
 *      真正干活的是 GitHub Runner 上的 Python 流水线（取数 + 图表 + 飞书推送）
 *
 * 为什么 Worker 只做触发器、不跑完整流水线：
 *   Cloudflare Workers 免费版单次调用 CPU 上限 10ms，且 Python 运行时
 *   （Pyodide/WASM）不支持 matplotlib/openpyxl 等带 C 扩展的包，
 *   取数 + 绘图 + 表格的完整流水线无法在 Worker 内运行。
 *
 * Secrets（wrangler secret put <NAME>）：
 *   GH_PAT          必填。GitHub fine-grained token（仅本仓库，Actions: Read and write）。
 *                   用于查询运行记录 + 调 workflow_dispatch API。
 *   TRIGGER_TOKEN   选填。配置后 GET /trigger?token=xxx[&dry=1][&force=1]
 *                   可手动触发一次（验收/补跑；dry=1 时不推飞书）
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
  // per_page=1：runs 按 created_at 倒序，只需最近一条即可判断「今日 16:00 后是否已跑过」。
  // 免费层 scheduled CPU 上限 10ms，解析 10 条 run 的完整 JSON（~60KB）会耗尽配额，
  // 导致 dispatch 之后的 KV/心跳留痕被掐断——必须把响应体缩到最小。
  const url = `${GH_API}/repos/${env.GH_OWNER}/${env.GH_REPO}/actions/workflows/${env.GH_WORKFLOW}/runs?per_page=1`;
  const resp = await fetch(url, { headers: ghHeaders(env) });
  if (!resp.ok) {
    throw new Error(`列出工作流运行失败 HTTP ${resp.status}: ${(await resp.text()).slice(0, 200)}`);
  }
  const j = await resp.json();
  return j.workflow_runs || [];
}

async function dispatchWorkflow(env, opts = {}) {
  const url = `${GH_API}/repos/${env.GH_OWNER}/${env.GH_REPO}/actions/workflows/${env.GH_WORKFLOW}/dispatches`;
  // boolean 类型 inputs 经 API 传字符串 "true"/"false"（与 gh CLI 行为一致，实测可用）
  const body = {
    ref: env.GH_REF || "main",
    inputs: {
      force: opts.force ? "true" : "false",
      dry: opts.dry ? "true" : "false",
    },
  };
  const resp = await fetch(url, {
    method: "POST",
    headers: ghHeaders(env),
    body: JSON.stringify(body),
  });
  // 204 = 已接受； GitHub 对同一 ref 的重复 dispatch 也返回 204
  return { status: resp.status, ok: resp.status === 204, body: resp.ok ? "" : (await resp.text()).slice(0, 300) };
}

/** 执行一次触发逻辑（cron 与 /trigger 共用）。返回结构化结果。
 *  opts.dry / opts.force 仅 /trigger 手动触发时可按需传入；cron 走默认（真实播报）。 */
async function doTrigger(env, opts = {}) {
  const out = { at: new Date().toISOString(), skipped: false, gh: null };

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
    out.gh = await dispatchWorkflow(env, opts);
  } catch (e) {
    out.gh = { ok: false, error: String(e) };
  }
  return out;
}

/** KV 执行记录：状态编码进 key 名（REST keys 接口可读，value 接口不可靠）。
 *  形如 hb-dispatched-ok-2026-11-27-08-45。无 LOG 绑定时静默跳过。 */
async function recordKv(env, status) {
  if (!env || !env.LOG) return;
  const stamp = new Date().toISOString().slice(0, 16).replace(/[:T]/g, "-");
  try {
    await env.LOG.put(`hb-${status}-${stamp}`, "1");
  } catch (e) {
    console.log("kv-err", String(e));
  }
}

/** probe.yml 心跳：Actions 侧留痕，绕开 tail / workers.dev 不可达。 */
async function sendHeartbeat(env, status, detail) {
  const url = `${GH_API}/repos/${env.GH_OWNER}/${env.GH_REPO}/actions/workflows/probe.yml/dispatches`;
  const body = {
    ref: env.GH_REF || "main",
    inputs: {
      status,
      detail: String(detail || "").slice(0, 480),
      at: new Date().toISOString(),
    },
  };
  try {
    const resp = await fetch(url, { method: "POST", headers: ghHeaders(env), body: JSON.stringify(body) });
    console.log("heartbeat", resp.status);
  } catch (e) {
    console.log("heartbeat-err", String(e));
  }
}

export default {
  /** Cron Trigger：每个交易日 UTC 08:45 = 北京时间 16:45 */
  async scheduled(event, env, ctx) {
    ctx.waitUntil((async () => {
      let status, detail;
      try {
        const result = await doTrigger(env);
        if (result.skipped) {
          status = "skipped";
          detail = (result.gh && result.gh.note) || "";
        } else if (result.gh && result.gh.ok) {
          status = "dispatched-ok";
          detail = `gh=${result.gh.status}`;
        } else {
          status = "dispatch-failed";
          detail = JSON.stringify(result.gh || {}).slice(0, 400);
        }
        console.log(JSON.stringify({ event: "scheduled", cron: event.cron, status, detail }));
      } catch (e) {
        status = "error";
        detail = String((e && (e.stack || e.message)) || e).slice(0, 400);
        console.error(JSON.stringify({ event: "scheduled", cron: event.cron, status, detail }));
      }
      await recordKv(env, status);
      await sendHeartbeat(env, status, detail);
    })());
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
      // dry=1：空跑（生成产物但不推飞书）；force=1：强制完整播报
      const dry = /^(1|true)$/i.test(url.searchParams.get("dry") || "");
      const force = /^(1|true)$/i.test(url.searchParams.get("force") || "");
      const result = await doTrigger(env, { dry, force });
      return Response.json(result);
    }

    return new Response("margin-broadcast-trigger 运行中。GET /healthz 查看状态。", {
      status: 200,
      headers: { "content-type": "text/plain; charset=utf-8" },
    });
  },
};
