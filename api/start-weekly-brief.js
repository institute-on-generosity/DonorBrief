// Vercel Cron calls this every Monday at 11:15 UTC (6:15am Eastern in winter, 7:15 in summer) to start
// the "Weekly brief" GitHub workflow. GitHub's own schedule has been starting the run 8-13 hours late,
// which made the brief miss its morning send time. GitHub's schedule stays on as a backup; the run
// builds at most one brief a week, so a second start does nothing.
//
// Needs two Production environment variables on the Vercel project:
//   CRON_SECRET            Vercel sends it with each cron call; other callers are turned away.
//   GITHUB_DISPATCH_TOKEN  a fine-grained GitHub token for institute-on-generosity/DonorBrief only,
//                          with "Actions: Read and write" and nothing else.
const WORKFLOW = "https://api.github.com/repos/institute-on-generosity/DonorBrief/actions/workflows/weekly-brief.yml/dispatches";

export default async function handler(req, res) {
  const secret = process.env.CRON_SECRET;
  if (!secret || req.headers.authorization !== `Bearer ${secret}`) {
    return res.status(401).json({ ok: false, error: "not authorized" });
  }
  const token = process.env.GITHUB_DISPATCH_TOKEN;
  if (!token) {
    return res.status(500).json({ ok: false, error: "GITHUB_DISPATCH_TOKEN is not set on the Vercel project" });
  }
  const dryRun = req.query?.dry_run === "1";   // for testing: fetch sources only, no AI, no email
  const r = await fetch(WORKFLOW, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${token}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "donorbrief-cron",
    },
    body: JSON.stringify({ ref: "main", inputs: dryRun ? { dry_run: true } : { scheduled: true } }),
  });
  if (r.status !== 204) {
    const detail = (await r.text()).slice(0, 300);
    console.error(`GitHub refused to start the workflow: ${r.status} ${detail}`);
    return res.status(502).json({ ok: false, error: `GitHub answered ${r.status}`, detail });
  }
  return res.status(200).json({ ok: true, started: dryRun ? "dry run" : "weekly brief" });
}
