# Newsibly external schedule watchdog (Cloudflare Workers)

This is the independent scheduler layer. It runs outside GitHub Actions and checks the collector's actual workflow history. It does **not** change the collector's six-hour schedule.

## Deploy once

1. Create a Cloudflare account and open **Workers & Pages**.
2. Create a Worker named `newsibly-external-watchdog`.
3. Paste the contents of `worker.js` into the editor and deploy.
4. In Worker **Settings → Variables and Secrets**, add:
   - Secret `GITHUB_TOKEN`: a GitHub fine-grained personal access token restricted to `zwyufei-dev/newsibly-radar`, with **Actions: Read and write** permission. No repository contents permission is required.
   - Variable `REPOSITORY`: `zwyufei-dev/newsibly-radar`.
5. In Worker **Settings → Triggers → Cron Triggers**, add `*/15 * * * *` (every 15 minutes).
6. Save and deploy.

## Test

Use the Worker dashboard's **Test** function with a POST request, or send POST to the Worker URL. Expected response when healthy: `{"action":"none", ...}`. It only dispatches `newsibly-radar.yml` when there is no active collector, the last successful run is older than 7 hours, and no attempt was created within the last 90 minutes.

## Safety

- Existing collector cadence remains `7 */6 * * *` UTC.
- The existing GitHub Actions watchdog remains a secondary layer.
- The external Worker is the independent recovery layer if GitHub's own schedule event is missed.
- Keep the token in Cloudflare Secrets only. Never commit it or paste it into chat.
- A dispatch is not the same as a successful scrape; verify the resulting Actions run and the published Release heartbeat.
