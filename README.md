# DonorBrief

Weekly AI-generated philanthropic intelligence briefing for the Institute on Generosity (IoG) and the field.

Every Monday a GitHub Action gathers the past week's items from public sources, has an LLM screen and summarize them, writes the brief, and sends it through Mailchimp at 11:15am Eastern (8:15 Pacific) to IoG staff and everyone who signed up on [donorbrief.vercel.app](https://donorbrief.vercel.app). No one needs to approve it. To go back to staff review before sending, set `mailchimp.auto_send: false` in `config/sources.yaml`.

## How it works

1. **Collect.** Fetch every source in [`config/sources.yaml`](config/sources.yaml): RSS feeds, the Federal Register API (IRS rules and notices), the IRS newsroom pages (news releases; the IRS has no feed), and the Congress.gov API (recently updated bills). Keep the last 7 days, remove duplicates, drop sponsored content, and for items with little text, add the article's opening paragraphs (Google News links can't be followed, so those stay headline-only). If one source fails, the run continues and reports which source failed.
2. **Triage.** A fast, low-cost model (Claude Haiku) scores each item 0–10 for relevance, assigns a section, and writes a short factual summary.
3. **Compose.** A stronger model (Claude Opus) writes the brief from the 12 top-scoring items (`max_items_in_brief`), with the last 8 weeks of history in view. The brief has two halves:
   - **First: what to know this week.** 3–5 numbered points, each a short claim plus one sentence on what it means for the conversations readers are likely to have this week, with links to the stories behind it (points that don't point to a real story in the brief are dropped). In the code and data these are still called `takeaways`; readers see "What to know this week" (renamed after the Nov 25, 2026 staff feedback session, where "takeaways" read like a wrap-up).
   - **Then: the news**, by section, each story once. Stories behind a point are lead stories, written NPR-style: a one-sentence headline, about 60–80 words of plain context, and a "Why it matters" line only when there's a real implication. The rest get one line. Links sit on the source's name in the text ("…the Chronicle of Philanthropy reports"). The editor follows NPR-derived writing rules: one idea per sentence, plain spoken words, at most two rounded numbers per story, and every figure or claim attributed. A story never runs twice: anything already in an earlier brief is skipped before the editor sees it and dropped if it slips in. It can come back only as supporting evidence inside a trend.
   - **Last: Looking ahead, what's building.** Up to 3 patterns across weeks, each resting on at least 3 real stories from at least 2 different weeks; the code checks this, computes the counts ("9 stories over 4 weeks"), and links the evidence.
4. **Render.** The run writes `drafts/<date>/` with `brief.html` (email-ready), `brief.md`, `brief.json`, and `sources.json` (everything fetched, plus each source's health).
5. **Hand off to Mailchimp.** The draft becomes a Mailchimp draft campaign addressed to the contacts tagged `send_to_tag`, and reviewers get a preview copy by email. By default staff edit and send it in Mailchimp, and DonorBrief never sends it.
   - **Automatic sending** (`mailchimp.auto_send: true` in `config/sources.yaml`, on since Dec 14, 2026): DonorBrief sends the campaign itself, or schedules it for `send_at` (US Eastern) when that time is still at least 20 minutes away. If Mailchimp refuses to schedule, it sends right away. It sends only to a tag, never the whole audience, and only once Mailchimp's send checklist passes. Sample runs never send. When it can't send, the draft waits in Mailchimp and the GitHub run fails, which emails the owner. The week's history is saved first, so the second Monday run can't build and send a duplicate. With auto-send on, the email footer no longer says staff reviewed it.

Links in the brief always come from the source data, never from the model: each entry cites an item id, and the code fills in that item's URL.

## What starts the Monday run

Vercel Cron calls `api/start-weekly-brief.js` on the `donorbrief` Vercel project every Monday at 11:15 UTC (6:15am Eastern; 7:15 in summer), which starts the **Weekly brief** workflow. GitHub's own Monday schedule stays on as a backup, but it has started runs 8–13 hours late, which is why Vercel starts it. A run builds at most one brief a week, so the second start does nothing. The function needs two Production environment variables on the Vercel project: `CRON_SECRET` (any long random string; Vercel sends it with each cron call) and `GITHUB_DISPATCH_TOKEN` (a fine-grained GitHub token for this repository only, with **Actions: Read and write**). When the token expires, create a new one and replace it in Vercel. The same way, Vercel Cron calls `api/start-sync-archive.js` every Monday at 17:07 UTC (12:07pm Eastern) to start **Sync sent brief to archive**, which puts that morning's sent issue on donorbrief.vercel.app. GitHub's schedule for that job did not start at all on December 14, 2026; it stays on as a backup.

## Running it

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env            # then fill in the keys
set -a; source .env; set +a
.venv/bin/python -m donorbrief --dry-run   # fetch sources only, no LLM calls
.venv/bin/python -m donorbrief             # full draft
```

In GitHub, add `ANTHROPIC_API_KEY` and `CONGRESS_API_KEY` under **Settings → Secrets and variables → Actions**. The workflow runs every Monday, or on demand from the **Actions** tab (**Weekly brief → Run workflow**). Each run shows the draft and source health on its summary page and attaches the files as a download.

## Mailchimp

Each Monday's draft is created in IoG's Mailchimp account as a draft campaign (**Campaigns → Drafts**). Reviewers listed in `test_emails` get a preview copy. A person checks it and presses **Send** in Mailchimp.

To connect it:
1. In Mailchimp, create an API key (**Profile → Extras → API keys**) and add it as the `MAILCHIMP_API_KEY` repository secret.
2. In [`config/sources.yaml`](config/sources.yaml), under `mailchimp:`, fill in `audience_id` (**Audience → Settings → Audience name and defaults**), `reply_to` (an address verified in Mailchimp) and `test_emails`.
3. `send_to_tag` lists the Mailchimp tags the brief goes to: now `DonorBrief demo` (IoG staff) and `DonorBrief signup` (people who sign up on the website; the form adds this tag). Anyone with either tag gets it. If a tag is missing, or no one has any of them, no draft is created rather than falling back to the whole audience.

Without the secret, this step is skipped and the draft stays on the run page as before. Once Mailchimp holds the draft, the public run page shows only a pointer to it, not the draft itself.

To push an existing draft by hand: `.venv/bin/python -m donorbrief.mailchimp drafts/<date>`.

## Week-to-week memory

Each run saves the week's screened items to `history/<Monday>.json` (source titles, links and scores, plus whether each made the brief; never the drafted wording, since the repo is public). The workflow commits it. The editor reads the last 8 weeks to find trends, and stories marked as already in a brief are kept out of the news.

Each saved story also carries 1–3 **topic tags** from [`config/topics.yaml`](config/topics.yaml) (a fixed list, so themes can be counted the same way month after month), plus an "emerging topic" name when nothing on the list fits. Impact investing and volunteering are tracked as secondary interests. The list includes themes IoG champions (generosity as common ground, strategic giving, democratizing giving, women in philanthropy, philanthropy education). After editing the list, run the workflow with **retag** checked to re-tag all history with it (scores are kept).

To score older weeks into history, put their `sources.json` files in `history/backfill/<YYYY-MM-DD>/` and run the **Weekly brief** workflow with **backfill** checked.

## Managing sources

Edit [`config/sources.yaml`](config/sources.yaml). Add a feed with `type: rss` and its URL. Pause a source with `enabled: false`. For broad sources, add `keywords:` so only matching items are kept. To add Google Alerts, set each alert's **Deliver to** to **RSS feed** and add its feed URL.

## Public archive

Staff may edit a draft in Mailchimp, cut stories, or not send it. So each weekly run starts by asking Mailchimp which DonorBrief campaigns were **sent** (it only reads; it never sends or changes anything there). For each new one it:

- saves exactly what went out to `archive/<send date>/` (`email.html`, minus Mailchimp's unsubscribe lines, and `meta.json`), committed by the workflow; and
- corrects that week's history so only stories that were really sent count as covered. A story staff cut can run another week.

To sync by hand: `.venv/bin/python -m donorbrief.sent` (needs `MAILCHIMP_API_KEY`). Build the public archive (an index page plus each sent issue) with:

```bash
.venv/bin/python -m donorbrief.archive   # writes site/
```

Weeks whose draft was never sent are listed too, marked "Draft · not sent": `.venv/bin/python -m donorbrief.previews` saves the newest DonorBrief draft of each week from Mailchimp (read-only) to `previews/<date>/`, served at `/preview/<date>/` with a draft banner and noindex. Once a week's campaign is sent, its sent copy replaces the draft on the index.

The index lists one issue per week (weeks start Monday): the sent issue if there is one, otherwise that week's newest draft. It has a sign-up form (Mailchimp's hosted form, tagged `DonorBrief signup`) and links to IoG's other free tools. A second workflow, **Sync sent brief to archive**, runs Mondays at 12:07pm Eastern so the sent issue shows on the site the same morning.

`site/` is plain HTML. It is live at **https://donorbrief.vercel.app**: the Vercel project `donorbrief` builds it with `vercel.json` and redeploys whenever `main` changes, including the weekly workflow's commits to `archive/`. `.vercelignore` uploads only `donorbrief/`, `archive/` and `vercel.json`, so keys, drafts and history never leave the repository.

## Checking quality

`eval/` holds a frozen week of items (`items-2026-10-12.json`) and hand labels for which ones belong in the brief (`labels-2026-10-12.yaml`). After changing prompts, models, or the relevance threshold, run:

```bash
.venv/bin/python -m donorbrief.evaluate
```

It runs the triage model on that week (well under a cent), saves the run in `eval/runs/`, and reports how many must-include items were kept, whether they landed in the right section, and how much noise got through. Re-score a saved run with `--replay eval/runs/<file>.json`. The labels are a first pass by Claude; IoG staff should review them.

## Design

The email, edit page, and archive follow IoG's brand: see [`docs/STYLE.md`](docs/STYLE.md) for colors, type, and spacing.

## Changing the LLM

Models are set in `config/sources.yaml` under `llm:`. Provider code lives in [`donorbrief/llm.py`](donorbrief/llm.py). To use another provider, add a class with the same `structured()` method and register it in `PROVIDERS`.

## Status

- [x] Source collection, triage, composition, HTML/Markdown draft
- [x] Weekly GitHub Action with source-health report
- [x] Mailchimp draft campaign with a preview copy to reviewers (waiting on IoG's Mailchimp key and audience)
- [x] Copy each sent brief into `archive/` for the public archive
- [x] Public archive pages, hosted at https://donorbrief.vercel.app
