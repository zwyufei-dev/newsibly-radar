const API = "https://api.github.com";
const WORKFLOW_FILE = "newsibly-radar.yml";
const BRANCH = "main";
const SUCCESS_GRACE_HOURS = 7;
const RECENT_ATTEMPT_GRACE_MINUTES = 90;

async function gh(env, path, method = "GET", body) {
  const response = await fetch(API + path, {
    method,
    headers: {
      "Accept": "application/vnd.github+json",
      "Authorization": `Bearer ${env.GITHUB_TOKEN}`,
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "Newsibly-External-Watchdog"
    },
    body: body ? JSON.stringify(body) : undefined
  });
  const text = await response.text();
  if (!response.ok) throw new Error(`GitHub API ${response.status}: ${text.slice(0, 1000)}`);
  return text ? JSON.parse(text) : {};
}

async function checkAndRecover(env) {
  if (!env.GITHUB_TOKEN || !env.REPOSITORY) {
    throw new Error("Missing GITHUB_TOKEN or REPOSITORY Worker secret/variable.");
  }

  const encodedWorkflow = encodeURIComponent(WORKFLOW_FILE);
  const query = `?branch=${encodeURIComponent(BRANCH)}&per_page=50`;
  const data = await gh(env, `/repos/${env.REPOSITORY}/actions/workflows/${encodedWorkflow}/runs${query}`);
  const runs = data.workflow_runs || [];
  if (!runs.length) throw new Error("No collector run history found; refusing blind dispatch.");

  const now = Date.now();
  const active = runs.some(r => ["queued", "in_progress"].includes(r.status));
  if (active) return { action: "none", reason: "collector already queued or running" };

  const successes = runs.filter(r => r.status === "completed" && r.conclusion === "success");
  if (!successes.length) throw new Error("No successful collector heartbeat found; refusing blind dispatch.");

  const lastSuccess = Math.max(...successes.map(r => Date.parse(r.updated_at)));
  const successAgeMs = now - lastSuccess;
  if (successAgeMs < SUCCESS_GRACE_HOURS * 3600_000) {
    return { action: "none", reason: "successful heartbeat is fresh", successAgeMinutes: Math.round(successAgeMs / 60000) };
  }

  const latestAttempt = Math.max(...runs.map(r => Date.parse(r.created_at)));
  const attemptAgeMs = now - latestAttempt;
  if (attemptAgeMs < RECENT_ATTEMPT_GRACE_MINUTES * 60_000) {
    return { action: "none", reason: "recent attempt detected; waiting", attemptAgeMinutes: Math.round(attemptAgeMs / 60000) };
  }

  await gh(env, `/repos/${env.REPOSITORY}/actions/workflows/${encodedWorkflow}/dispatches`, "POST", { ref: BRANCH });
  return {
    action: "dispatched",
    reason: "collector heartbeat exceeded grace window",
    lastSuccessAt: new Date(lastSuccess).toISOString(),
    successAgeHours: Math.round(successAgeMs / 3600_000 * 10) / 10
  };
}

export default {
  async scheduled(controller, env, ctx) {
    ctx.waitUntil(checkAndRecover(env).then(result => console.log(JSON.stringify(result))).catch(error => {
      console.error("Newsibly watchdog failed:", error);
      throw error;
    }));
  },
  async fetch(request, env) {
    if (request.method !== "POST") return new Response("Use POST for a manual watchdog check.", { status: 405 });
    try {
      const result = await checkAndRecover(env);
      return Response.json(result);
    } catch (error) {
      return Response.json({ error: String(error) }, { status: 500 });
    }
  }
};
