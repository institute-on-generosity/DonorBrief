"""Run the weekly pipeline: python -m donorbrief [--dry-run]"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import quote_plus

import yaml
from jinja2 import Environment, FileSystemLoader

from . import history, llm, mailchimp, sent
from .sources import collect

ROOT = Path(__file__).resolve().parent.parent
log = logging.getLogger("donorbrief")


def main() -> int:
    parser = argparse.ArgumentParser(description="Build this week's DonorBrief draft.")
    parser.add_argument("--config", default=ROOT / "config" / "sources.yaml", type=Path)
    parser.add_argument("--out", default=ROOT / "drafts", type=Path)
    parser.add_argument("--history", default=history.HISTORY, type=Path, help="Week-to-week memory (history/).")
    parser.add_argument("--dry-run", action="store_true", help="Fetch sources only; no LLM calls.")
    parser.add_argument("--no-send", action="store_true",
                        help="Stop at the Mailchimp draft even if mailchimp.auto_send is on (sample runs).")
    parser.add_argument("--once-per-week", action="store_true",
                        help="Do nothing if this week's brief was already built (used by scheduled runs, which "
                             "GitHub sometimes starts late or twice).")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    config = yaml.safe_load(args.config.read_text())
    now = datetime.now(timezone.utc)
    week_of = now.strftime("%B %-d, %Y")
    out_dir = args.out / now.strftime("%Y-%m-%d")
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.once_per_week and history.brief_built(args.history, history.week_label(now.date())):
        log.info("This week's brief was already built; nothing to do.")
        return 0

    # First, archive any brief staff sent since last time, so "already covered" matches what really went out.
    sent.sync_if_configured(history_dir=args.history)

    log.info("Fetching sources...")
    items, results = collect(config, now)
    failed = [r for r in results if not r.ok]
    log.info("%d items from %d/%d sources", len(items), len(results) - len(failed), len(results))
    (out_dir / "sources.json").write_text(json.dumps(
        {"sources": [asdict(r) for r in results],
         "items": [{**asdict(i), "published": i.published.isoformat() if i.published else None} for i in items]},
        indent=2))

    if args.dry_run:
        for i in items:
            log.info("  [%s] %s", i.source_id, i.title[:100])
        return 0
    if not items:
        log.error("No items fetched; nothing to write.")
        return 1

    cfg = config["llm"]
    sections = config["sections"]
    provider = llm.get_provider(cfg["provider"])

    log.info("Triage with %s...", cfg["triage_model"])
    topics = llm.load_topics(args.config.parent / "topics.yaml")
    assessments = llm.triage(provider, cfg["triage_model"], items, sections, topics)
    week = history.week_label(now.date())
    past_weeks = history.load_recent(args.history, before=week, weeks=cfg.get("trend_weeks", 8))
    # A story that already ran never comes back in the news; it may only reappear as trend evidence.
    covered = history.covered_ids(past_weeks)
    fresh = [a for a in assessments if a.id not in covered]
    if len(fresh) < len(assessments):
        log.info("Skipping %d stories already in an earlier brief", len(assessments) - len(fresh))
    picked = llm.pick_top(items, fresh, cfg["min_relevance"], cfg["max_items_in_brief"], topics,
                          research_sources=tuple(cfg.get("research_sources", ())),
                          research_slots=cfg.get("research_slots", 0))
    log.info("%d of %d items kept", len(picked), len(items))
    if not picked:
        log.error("No items passed triage.")
        return 1

    log.info("Writing brief with %s (%d earlier weeks for trends)...", cfg["editor_model"], len(past_weeks))
    # Trend evidence comes only from stories with a direct link to the source, never a Google News headline.
    trend_weeks = [{**w, "items": [i for i in w["items"] if "news.google.com" not in i.get("url", "")]} for w in past_weeks]
    brief = llm.compose(provider, cfg["editor_model"], picked, sections, week_of, trend_weeks)

    log.info("Editor returned %d takeaways, %d trends, %d sections with %d entries", len(brief.takeaways),
             len(brief.trends), len(brief.sections), sum(len(s.entries) for s in brief.sections))
    rendered = render(brief, sections, items, past_weeks, week, week_of)
    write_outputs(out_dir, brief, rendered, failed)
    in_brief = {e["id"] for s in rendered["sections"] for e in s["entries"]}
    log.info("Draft written to %s (%d takeaways, %d trends, %d stories)", out_dir, len(rendered["takeaways"]),
             len(rendered["trends"]), len(in_brief))
    # Never hand a thin or empty brief to Mailchimp: fail so GitHub emails the owner instead.
    if not rendered["takeaways"] or len(in_brief) < MIN_STORIES:
        log.error("Brief is too thin to send (%d takeaways, %d stories; need at least 1 and %d). "
                  "No Mailchimp draft was created.", len(rendered["takeaways"]), len(in_brief), MIN_STORIES)
        return 1
    history.record(args.history, week, items, assessments, in_brief)

    delivery = mailchimp.deliver(out_dir, config, allow_send=not args.no_send)
    if delivery["status"] == "draft_created":
        log.info("Mailchimp draft created: %s", delivery["edit_url"] or delivery["campaign_id"])
        send = delivery.get("send")
        if send and send["status"] == "sent":
            log.info("Brief sent%s", f" ({send['note']})" if send.get("note") else "")
        elif send and send["status"] == "scheduled":
            log.info("Brief scheduled to send at %s", send["send_time"])
        elif send and not send.get("expected"):
            # Still exit 0 so this week's history is saved (no second run builds or sends it again);
            # the workflow fails the job afterwards so GitHub emails the owner.
            log.error("Brief NOT sent; the draft is waiting in Mailchimp for a person to send: %s", send["reason"])
        elif send:
            log.info("Not sent: %s", send["reason"])
    elif delivery["status"] == "skipped":
        log.info("Mailchimp skipped: %s", delivery["reason"])
    else:
        log.error("Mailchimp draft failed: %s", delivery["error"])
        return 1  # fail the run so GitHub emails the owner; the draft is still saved
    return 0


THIN = re.compile(r"only (?:the |a )?headline|(?:details|amounts?|specifics) (?:are|were|is) not (?:yet )?(?:available|given|provided)|(?:item|items|listing|available text) (?:does|do) not (?:say|give|include)", re.I)
MIN_STORIES = 4        # a brief with fewer stories (or no takeaways) never reaches Mailchimp
MIN_TREND_STORIES = 3
MIN_TREND_WEEKS = 2


GIVEWIKI = "https://givewiki.vercel.app/?question="


def givewiki_lookups(e: llm.BriefEntry, source: str = "") -> list[dict]:
    """GiveWiki links for the nonprofits a story is about. Only names that appear word for word in the story
    are kept (never one the model made up), at most two, and never the story's own source."""
    text = f"{e.headline} {e.body}".lower()
    out, seen = [], set()
    for name in e.organizations:
        name = " ".join(name.split()).strip(" .,;:")
        if len(name) < 4 or name.lower() in seen or name.lower() not in text or name.lower() == source.lower():
            continue
        seen.add(name.lower())
        out.append({"name": name, "url": GIVEWIKI + quote_plus(name)})
        if len(out) == 2:
            break
    return out


def render(brief: llm.Brief, sections: list[dict], items, past_weeks: list[dict], week: str, week_of: str) -> dict:
    """Everything a reader sees, with links filled in from source data, never from the model.

    Entries citing unknown ids are dropped. Trends must be backed by enough real stories across
    enough weeks, and their counts are computed here rather than taken from the model.
    """
    titles = {s["id"]: s for s in sections}
    order = [s["id"] for s in sections]
    current = {i.id: i for i in items}
    covered = history.covered_ids(past_weeks)

    # The news: each story once, in section order, with links from source data.
    rendered_sections, placed = [], set()
    for sec in sorted(brief.sections, key=lambda s: order.index(s.section_id) if s.section_id in order else 99):
        entries = []
        for e in sec.entries:
            item = current.get(e.id)
            if item is None:
                log.warning("Dropping entry %r: unknown item id %s", e.headline, e.id)
                continue
            if e.id in placed:
                continue
            if e.id in covered:
                log.warning("Dropping entry %r: already in an earlier brief", e.headline)
                continue
            if "news.google.com" in item.url or THIN.search(e.body):
                # Never send readers through a redirect, or a story the writer admits it couldn't read.
                log.warning("Dropping entry %r: redirect link or written from a headline", e.headline)
                continue
            placed.add(e.id)
            entries.append({"id": e.id, "anchor": f"story-{len(placed)}", "headline": e.headline, "body": e.body,
                            "body_parts": link_source(e.body, item.source_name), "why_it_matters": e.why_it_matters.strip(),
                            "url": item.url, "source": item.source_name, "takeaways": [],
                            "lookups": givewiki_lookups(e, item.source_name)})
        if entries:
            meta = titles.get(sec.section_id, {})
            rendered_sections.append({"id": sec.section_id, "title": meta.get("title", sec.section_id),
                                      "description": meta.get("description", ""), "entries": entries})
    news = {e["id"]: e for sec in rendered_sections for e in sec["entries"]}

    # Takeaways must point at stories that are actually in the news below.
    takeaways = []
    for t in brief.takeaways:
        stories = [news[i] for i in dict.fromkeys(t.item_ids) if i in news]
        if not stories:
            log.warning("Dropping takeaway %r: none of its stories are in the brief", t.lead)
            continue
        n = len(takeaways) + 1
        for st in stories:
            st["takeaways"].append(n)
        takeaways.append({"n": n, "lead": t.lead, "detail": t.detail,
                          "stories": [{"anchor": st["anchor"], "headline": st["headline"], "url": st["url"],
                                       "source": st["source"]} for st in stories]})

    # Every story the editor could cite for a trend: this week plus earlier weeks.
    known = {i.id: {"title": i.title, "url": i.url, "source": i.source_name, "week": week} for i in items}
    for w in past_weeks:
        for i in w["items"]:
            known.setdefault(i["id"], {"title": i["title"], "url": i["url"], "source": i["source"], "week": w["week"]})
    trends = []
    for t in brief.trends:
        stories = [known[i] for i in dict.fromkeys(t.item_ids) if i in known]
        weeks = {s["week"] for s in stories}
        if len(stories) < MIN_TREND_STORIES or len(weeks) < MIN_TREND_WEEKS:
            log.warning("Dropping trend %r: %d stories over %d weeks", t.title, len(stories), len(weeks))
            continue
        stories.sort(key=lambda s: s["week"], reverse=True)
        trends.append({"title": t.title, "body": t.body, "stories": len(stories), "weeks": len(weeks),
                       "since": min(weeks), "evidence": stories[:4]})

    # `intro` (the takeaways as plain sentences) feeds the email preview text and the archive index.
    intro = " ".join(f"{t['lead'].rstrip('.')}." for t in takeaways)
    # The brand prefix is added to the subject line at send time; keep it out of the brief itself.
    subject = mailchimp.BRAND.sub("", brief.subject).strip() or brief.subject
    return {"subject": subject, "intro": intro, "week_of": week_of,
            "takeaways": takeaways, "trends": trends, "sections": rendered_sections}


def link_source(text: str, source: str) -> Optional[list[str]]:
    """Split text around the first mention of the source's name, so the link can sit on that phrase
    (NPR style) instead of a separate "Source" link. None if the text never names the source."""
    for name in dict.fromkeys([source, re.sub(r"^(the|www\.)\s*", "", source, flags=re.I)]):
        if len(name) < 3:
            continue
        m = re.search(re.escape(name), text, flags=re.I)
        if m:
            return [text[:m.start()], text[m.start():m.end()], text[m.end():]]
    return None


def write_outputs(out_dir: Path, brief: llm.Brief, rendered: dict, failed) -> None:
    env = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"), autoescape=True)
    (out_dir / "brief.html").write_text(env.get_template("brief.html.j2").render(
        brief=rendered, sections=rendered["sections"], week_of=rendered["week_of"]))
    (out_dir / "brief.md").write_text(to_markdown(rendered, failed))
    (out_dir / "brief.json").write_text(brief.model_dump_json(indent=2))
    # The input for Mailchimp, the archive, and the edit page.
    (out_dir / "rendered.json").write_text(json.dumps(rendered, indent=2))


def to_markdown(r: dict, failed=()) -> str:
    md = [f"# {r['subject']}", f"_Week of {r['week_of']}_", ""]
    if r["takeaways"]:
        md += ["## What to know this week", ""]
        for t in r["takeaways"]:
            refs = ", ".join(f"[{s['source']}]({s['url']})" for s in t["stories"])
            lead = t["lead"] if t["lead"][-1:] in ".?!" else t["lead"] + "."
            md += [f"{t['n']}. **{lead}** {t['detail']} ({refs})"]
        md += [""]
    if r["sections"]:
        md += ["---", "", "# The news", ""]
    for sec in r["sections"]:
        md += [f"## {sec['title']}", ""]
        for e in sec["entries"]:
            if e.get("body_parts"):
                pre, name, post = e["body_parts"]
                text = f"{pre}[{name}]({e['url']}){post}"
            else:
                text = f"{e['body']} _([{e['source']}]({e['url']}))_"
            why = f" _Why it matters:_ {e['why_it_matters']}" if e.get("why_it_matters") else ""
            look = (" Look up on GiveWiki: " + ", ".join(f"[{o['name']}]({o['url']})" for o in e["lookups"])
                    if e.get("lookups") else "")
            md += [f"- **{e['headline']}** {text}{why}{look}"]
        md += [""]
    if r["trends"]:
        md += ["---", "", "## Looking ahead: what's building", ""]
        for t in r["trends"]:
            md += [f"**{t['title']}** _({t['stories']} stories over {t['weeks']} weeks)_  ", t["body"], ""]
            md += [f"- [{s['title']}]({s['url']}) _({s['source']}, week of {s['week']})_" for s in t["evidence"]] + [""]
    if failed:
        md += ["---", "**Sources that failed this week (not shown to readers):**"]
        md += [f"- {f.source_id}: {f.error}" for f in failed]
    return "\n".join(md) + "\n"


if __name__ == "__main__":
    sys.exit(main())
