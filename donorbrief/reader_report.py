"""What readers did with each sent DonorBrief: opens, clicks, and which stories and sections they clicked.

    set -a; source .env; set +a
    .venv/bin/python -m donorbrief.reader_report          # writes reports/readers-<date>.md

Read-only: it only asks Mailchimp for reports. It records counts, never anyone's address. Run it on
your own machine, not in GitHub Actions: this repo's run logs are public, and these numbers are
IoG's own. reports/ is gitignored for the same reason.
"""
from __future__ import annotations

import html as htmllib
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import httpx

from .mailchimp import MailchimpError, api

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "reports"

ANCHOR = re.compile(r'<a\s[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.S | re.I)
NEWS = re.compile(r"<!--\s*donorbrief:news\s*-->(.*?)<!--\s*/donorbrief:news\s*-->", re.S)
SECTION_LIST = re.compile(r">\s*((?:[^<>]+?\(\d+\)\s*(?:&middot;|·)?\s*)+)<")
SKIP = ("mailchimp.com", "list-manage.com", "*|", "mailto:", "instituteongenerosity.org", "donorbrief.vercel.app")


def _text(fragment: str) -> str:
    return re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", "", fragment))).strip()


def link_places(html: str) -> dict[str, dict]:
    """Every story link in a sent brief: its headline (from the news section when it's there) and
    where in the email it appears ("top": the summary and trends before the news; or a news section)."""
    m = NEWS.search(html)
    start, end = (m.start(1), m.end(1)) if m else (len(html), len(html))
    sections: list[str] = []
    if m:
        listed = SECTION_LIST.search(m.group(1))
        if listed:
            sections = [re.sub(r"\s*\(\d+\)\s*$", "", s).strip()
                        for s in re.split(r"&middot;|·", htmllib.unescape(listed.group(1).replace("&amp;", "&"))) if s.strip()]
    places: dict[str, dict] = {}
    for a in ANCHOR.finditer(html):
        url = htmllib.unescape(a.group(1)).strip()
        if any(s in url for s in SKIP) or not url.startswith("http"):
            continue
        p = places.setdefault(url, {"headline": None, "places": []})
        if start <= a.start() < end:
            # The section a story is in: the section title that appears last before it in the news.
            before = html[start:a.start()]
            found = [(before.rfind(htmllib.escape(s, quote=False)), s) for s in sections]
            pos, sec = max(found, default=(-1, "News"))
            place = f"news: {sec if pos >= 0 else 'News'}"
            if p["headline"] is None:
                p["headline"] = _text(a.group(2))
        elif a.start() < start:
            place = "top (summary and trends)"
        else:
            place = "after the news"
        if place not in p["places"]:
            p["places"].append(place)
    for url, p in places.items():
        if p["headline"] is None:
            p["headline"] = first_anchor_text(html, url)
    return places


def first_anchor_text(html: str, url: str) -> str:
    for a in ANCHOR.finditer(html):
        if htmllib.unescape(a.group(1)).strip() == url:
            return _text(a.group(2))
    return url


def brief_report(call, c: dict) -> list[str]:
    cid = c["id"]
    r = call("GET", f"/reports/{cid}?fields=emails_sent,opens,clicks,unsubscribed,forwards,bounces")
    clicks = call("GET", f"/reports/{cid}/click-details?count=1000&fields=urls_clicked.url,urls_clicked.total_clicks,urls_clicked.unique_clicks")
    html = call("GET", f"/campaigns/{cid}/content?fields=html").get("html", "")
    places = link_places(html)

    by_url: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for u in clicks.get("urls_clicked", []):
        url = u["url"].replace("&amp;", "&")
        by_url[url][0] += u.get("total_clicks", 0)
        by_url[url][1] += u.get("unique_clicks", 0)

    sent = r.get("emails_sent", 0)
    opens, cl = r.get("opens", {}), r.get("clicks", {})
    bounces = r.get("bounces", {})
    lines = [
        f"## {c['settings']['title']} (sent {c['send_time'][:10]})", "",
        f"Subject: {c['settings'].get('subject_line', '')}", "",
        "| Sent | Opened (unique) | Clicked (unique people) | Total clicks | Unsubscribed | Bounced |",
        "| --- | --- | --- | --- | --- | --- |",
        f"| {sent} | {opens.get('unique_opens', 0)} ({opens.get('open_rate', 0):.0%}) | "
        f"{cl.get('unique_subscriber_clicks', 0)} ({cl.get('click_rate', 0):.0%}) | {cl.get('clicks_total', 0)} | "
        f"{r.get('unsubscribed', 0)} | {bounces.get('hard_bounces', 0) + bounces.get('soft_bounces', 0)} |", "",
    ]

    rows = []
    for url, p in places.items():
        total, unique = by_url.pop(url, [0, 0])
        rows.append((total, unique, p["headline"] or first_anchor_text(html, url), ", ".join(p["places"]), url))
    for url, (total, unique) in by_url.items():   # clicked links the parser didn't place (e.g. footer)
        rows.append((total, unique, first_anchor_text(html, url), "elsewhere", url))
    rows.sort(key=lambda x: (-x[0], x[2]))
    lines += ["| Clicks | People | Story | Where it appeared |", "| --- | --- | --- | --- |"]
    for total, unique, head, where, url in rows:
        lines.append(f"| {total} | {unique} | [{head[:90].replace('|', '/')}]({url}) | {where} |")

    by_place: dict[str, int] = defaultdict(int)
    for total, _, _, where, _ in rows:
        for w in where.split(", "):
            by_place[w] += total
    lines += ["", "Clicks by where the link appeared (a link in two places counts in both): "
              + "; ".join(f"{k}: {v}" for k, v in sorted(by_place.items(), key=lambda kv: -kv[1])), ""]
    return lines


def main() -> int:
    key = os.environ.get("MAILCHIMP_API_KEY", "").strip()
    if not key:
        print("Need MAILCHIMP_API_KEY (set -a; source .env; set +a)")
        return 1
    with httpx.Client() as client:
        call = api(client, key)
        try:
            sent = call("GET", "/campaigns?status=sent&count=100&sort_field=send_time&sort_dir=DESC"
                               "&fields=campaigns.id,campaigns.send_time,campaigns.settings.title,campaigns.settings.subject_line")
            briefs = [c for c in sent.get("campaigns", []) if c["settings"].get("title", "").startswith("DonorBrief")]
            lines = ["# What readers did with DonorBrief", "",
                     f"Pulled {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC from Mailchimp reports. Counts only.", "",
                     "Opens are unreliable: Apple Mail and some security scanners open every email automatically. "
                     "Clicks are the better signal, but scanners can click links too, so a link clicked by every "
                     "recipient within a minute of sending is likely a scanner.", ""]
            if not briefs:
                lines.append("No sent DonorBrief campaigns found.")
            for c in briefs:
                lines += brief_report(call, c)
        except MailchimpError as e:
            print(str(e).replace(key, "REDACTED"))
            return 1
    OUT.mkdir(exist_ok=True)
    out = OUT / f"readers-{datetime.now(timezone.utc):%Y-%m-%d}.md"
    out.write_text("\n".join(lines) + "\n")
    print(f"{len(briefs)} sent brief(s). Report: {out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
