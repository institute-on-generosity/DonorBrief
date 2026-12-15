// Vercel Cron calls this every Monday at 17:07 UTC (12:07pm Eastern in winter, 1:07pm in summer) to start
// the "Sync sent brief to archive" GitHub workflow, which copies that morning's sent brief onto
// donorbrief.vercel.app. GitHub's own schedule for it never started (December 14, 2026), the same
// unreliability that moved the weekly run's start to Vercel. GitHub's schedule stays on as a backup;
// the sync skips briefs already saved, so a second start does nothing.
//
// Uses the same two Production environment variables as start-weekly-brief.js: CRON_SECRET and
// GITHUB_DISPATCH_TOKEN (Actions: Read and write on institute-on-generosity/DonorBrief).
const WORKFLOW = "https://api.github.com/repos/institute-on-generosity/DonorBrief/actions/workflows/sync-archive.yml/dispatches";

export default async function handler(req, res) {
  const secret = process.env.CRON_SECRET;
  if (!secret || req.headers.authorization !== `Bearer ${secret}`) {
    return res.status(401).json({ ok: false, error: "not authorized" });
  }
  const token = process.env.GITHUB_DISPATCH_TOKEN;
  if (!token) {
    return res.status(500).json({ ok: false, error: "GITHUB_DISPATCH_TOKEN is not set on the Vercel project" });
  }
  const r = await fetch(WORKFLOW, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${token}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "donorbrief-cron",
    },
    body: JSON.stringify({ ref: "main" }),
  });
  if (r.status !== 204) {
    const detail = (await r.text()).slice(0, 300);
    console.error(`GitHub refused to start the archive sync: ${r.status} ${detail}`);
    return res.status(502).json({ ok: false, error: `GitHub answered ${r.status}`, detail });
  }
  return res.status(200).json({ ok: true, started: "archive sync" });
}
