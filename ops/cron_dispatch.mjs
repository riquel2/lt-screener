// Cloudflare Worker：准点触发 GitHub Actions 的 workflow_dispatch。
//
// 为什么需要它：GitHub Actions 原生 schedule 实测延迟 7.5~10.5 小时（quant-model 观测），
// 周五 18:30 的 cron 常常漂到周六凌晨才跑，导致 A 股盘后数据被当成次日快照。
// 用 Worker 的 cron（准点，误差秒级）调 API，Actions 里的 workflow.yml 只负责干活。
//
// 部署：
//   wrangler secret put GITHUB_TOKEN   # 细粒度 PAT：仅 Actions: write / Contents: read
//   wrangler secret put GITHUB_REPO    # 形如 "your-name/lt-screener"
//   wrangler deploy
// 本地测试：wrangler dev --test-scheduled，然后 curl "http://localhost:8787/__scheduled?cron=40+10+*+*+5"

const WORKFLOW = "weekly.yml";

async function dispatch(env, inputs = {}) {
  const url = `https://api.github.com/repos/${env.GITHUB_REPO}/actions/workflows/${WORKFLOW}/dispatches`;
  const res = await fetch(url, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.GITHUB_TOKEN}`,
      Accept: "application/vnd.github+json",
      "Content-Type": "application/json",
      "User-Agent": "lt-screener-cron",
    },
    body: JSON.stringify({
      ref: env.GITHUB_REF || "main",
      inputs: {
        trade_date: inputs.trade_date || "",
        preview: String(inputs.preview ?? false),
        notify: String(inputs.notify ?? true),
      },
    }),
  });
  if (!res.ok) {
    console.error("workflow_dispatch failed", res.status, await res.text());
    return new Response("dispatch failed", { status: 502 });
  }
  return new Response("dispatched", { status: 202 });
}

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(dispatch(env, {}));
  },
  // 手动触发：GET /?preview=true&notify=false&trade_date=2026-12-04
  async fetch(request, env) {
    const u = new URL(request.url);
    return dispatch(env, {
      trade_date: u.searchParams.get("trade_date") || "",
      preview: u.searchParams.get("preview") === "true",
      notify: u.searchParams.get("notify") !== "false",
    });
  },
};
