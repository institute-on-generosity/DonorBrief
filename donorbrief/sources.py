"""Fetch items from each configured source and normalize them."""
from __future__ import annotations

import calendar
import hashlib
import html
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

import feedparser
import httpx

from .articles import enrich, is_sponsored

log = logging.getLogger(__name__)

USER_AGENT = "DonorBrief/0.1 (Institute on Generosity; +https://github.com/institute-on-generosity/DonorBrief)"
TIMEOUT = httpx.Timeout(30.0)
SUMMARY_CHARS = 1200
MAX_CONGRESS_PAGES = 20  # 250 bills per page; a busy week is ~1,500 updated bills


@dataclass
class Item:
    source_id: str
    source_name: str
    title: str
    url: str
    published: Optional[datetime]
    summary: str = ""
    id: str = field(init=False)

    def __post_init__(self) -> None:
        self.id = item_id(self.url)


def item_id(url: str) -> str:
    """A story's id: stable for the same article, whatever tracking parameters the link carries."""
    return hashlib.sha1(normalize_url(url).encode()).hexdigest()[:10]


@dataclass
class SourceResult:
    source_id: str
    ok: bool
    count: int = 0
    error: str = ""


def normalize_url(url: str) -> str:
    url = re.sub(r"[?#].*$", "", url.strip())
    return url.rstrip("/").lower().replace("http://", "https://")


def clean_text(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()[:SUMMARY_CHARS]


BYLINE = re.compile(r"(?<=[a-z?!’'\")\]])(?=[A-Z][a-zà-ÿ]+[ ,])")


def strip_byline(title: str) -> str:
    """Some feeds (CEP's) glue the authors onto the title with no space: "...OrganizationsAmy Celep CEO, ...".
    Cut at the first place a lowercase letter or closing punctuation runs straight into a capitalized name.
    Only for sources marked `strip_bylines`, since real titles can contain words like "GivingTuesday"."""
    m = BYLINE.search(title)
    return title[:m.start()].strip() if m else title


def matches_keywords(item: Item, keywords: list[str]) -> bool:
    haystack = f"{item.title} {item.summary}".lower()
    return any(k.lower() in haystack for k in keywords)


def fetch_rss(src: dict, client: httpx.Client) -> list[Item]:
    resp = client.get(src["url"])
    resp.raise_for_status()
    feed = feedparser.parse(resp.content)
    if not feed.version:
        # Usually means we got an HTML page (bot block, login wall) instead of a feed.
        raise ValueError("not a valid feed (got a web page instead; possibly blocked)")
    items = []
    for e in feed.entries:
        t = e.get("published_parsed") or e.get("updated_parsed")
        published = datetime.fromtimestamp(calendar.timegm(t), tz=timezone.utc) if t else None
        summary = e.get("summary") or (e.get("content") or [{}])[0].get("value", "")
        # Aggregators (Google News) name the original publisher per item.
        publisher = (e.get("source") or {}).get("title") or src["name"]
        title = clean_text(e.get("title", ""))
        if publisher != src["name"] and title.endswith(f" - {publisher}"):
            title = title[: -len(f" - {publisher}")]
        items.append(Item(src["id"], publisher, title, e.get("link", ""), published, clean_text(summary)))
    return items


def fetch_federal_register(src: dict, client: httpx.Client, since: datetime) -> list[Item]:
    params = {
        "conditions[agencies][]": src["agency"],
        "conditions[publication_date][gte]": since.date().isoformat(),
        "order": "newest",
        "per_page": 100,
        "fields[]": ["title", "html_url", "publication_date", "abstract", "type"],
    }
    if src.get("term"):   # full-text search; usually better left out in favor of `keywords` (see sources.yaml)
        params["conditions[term]"] = src["term"]
    resp = client.get("https://www.federalregister.gov/api/v1/documents.json", params=params)
    resp.raise_for_status()
    items = []
    for r in resp.json().get("results", []):
        published = datetime.fromisoformat(r["publication_date"]).replace(tzinfo=timezone.utc)
        title = f"{r['type']}: {r['title']}"
        items.append(Item(src["id"], src["name"], title, r["html_url"], published, clean_text(r.get("abstract") or "")))
    return items


IRS_NEWS = "https://www.irs.gov/newsroom/news-releases-for-{}"
IRS_RELEASE = re.compile(
    r'<h2>\s*<a href="(?P<href>[^"]+)"[^>]*>\s*<span>(?P<title>.*?)</span>.*?field__item">(?P<abstract>.*?)</div>', re.S)
IRS_DATE = re.compile(r"(IR-\d{4}-\d+),\s*([A-Z][a-z]+)\.?\s+(\d{1,2}),\s*(\d{4})\s*[—–-]*\s*")


def parse_irs_news(page: str) -> list[tuple[str, str, Optional[datetime], str]]:
    """(url, title, date, summary) for each release on an IRS "News releases for <month>" page."""
    out = []
    for m in IRS_RELEASE.finditer(page):
        abstract = clean_text(m.group("abstract"))
        published = None
        d = IRS_DATE.match(abstract)
        if d:
            month = list(calendar.month_abbr).index(d.group(2)[:3]) if d.group(2)[:3] in calendar.month_abbr else 0
            if month:
                published = datetime(int(d.group(4)), month, int(d.group(3)), tzinfo=timezone.utc)
            abstract = f"{d.group(1)}: {abstract[d.end():]}"
        url = m.group("href") if m.group("href").startswith("http") else "https://www.irs.gov" + m.group("href")
        out.append((url, clean_text(m.group("title")), published, abstract))
    return out


def fetch_irs_news(src: dict, client: httpx.Client, now: datetime) -> list[Item]:
    """IRS news releases, read from the IRS newsroom pages (the IRS no longer publishes a feed). Reads
    this month's page and last month's (which only exists once the month is over), so the first days
    of a month still see last week."""
    last_month = (now.replace(day=1) - timedelta(days=1))
    pages = [IRS_NEWS.format("current-month"), IRS_NEWS.format(last_month.strftime("%B-%Y").lower())]
    items: dict[str, Item] = {}
    for i, url in enumerate(pages):
        resp = client.get(url)
        if resp.status_code == 404 and i > 0:
            continue
        resp.raise_for_status()
        releases = parse_irs_news(resp.text)
        if i == 0 and not releases:
            raise ValueError("no releases found on the IRS newsroom page; its layout may have changed")
        for link, title, published, summary in releases:
            items.setdefault(link, Item(src["id"], src["name"], title, link, published, summary))
    return list(items.values())


def fetch_congress(src: dict, client: httpx.Client, since: datetime) -> list[Item]:
    key = os.environ.get("CONGRESS_API_KEY")
    if not key:
        raise ValueError("CONGRESS_API_KEY not set (free key: https://api.congress.gov/sign-up/)")
    items: list[Item] = []
    params = {
        "format": "json",
        "limit": 250,
        "sort": "updateDate desc",
        "fromDateTime": since.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "api_key": key,
    }
    for page in range(MAX_CONGRESS_PAGES):
        resp = client.get("https://api.congress.gov/v3/bill", params={**params, "offset": page * 250})
        resp.raise_for_status()
        data = resp.json()
        if not data.get("bills"):
            break
        for b in data.get("bills", []):
            latest = b.get("latestAction") or {}
            summary = f"Latest action ({latest.get('actionDate', '?')}): {latest.get('text', '')}"
            bill_url = f"https://www.congress.gov/bill/{b['congress']}th-congress/{_bill_path(b['type'])}/{b['number']}"
            updated = datetime.fromisoformat(b["updateDate"][:10]).replace(tzinfo=timezone.utc)
            items.append(Item(src["id"], src["name"], f"{b['type']} {b['number']}: {b['title']}", bill_url, updated, clean_text(summary)))
        if len(data["bills"]) < params["limit"]:
            break
    return items


def _bill_path(bill_type: str) -> str:
    return {
        "HR": "house-bill", "S": "senate-bill", "HRES": "house-resolution", "SRES": "senate-resolution",
        "HJRES": "house-joint-resolution", "SJRES": "senate-joint-resolution",
        "HCONRES": "house-concurrent-resolution", "SCONRES": "senate-concurrent-resolution",
    }.get(bill_type.upper(), bill_type.lower())


def collect(config: dict, now: Optional[datetime] = None) -> tuple[list[Item], list[SourceResult]]:
    """Fetch every source; one broken source never stops the run."""
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=config.get("window_days", 7))
    all_items: list[Item] = []
    results: list[SourceResult] = []
    with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT, follow_redirects=True) as client:
        for src in config["sources"]:
            if src.get("enabled") is False:
                continue
            try:
                kind = src["type"]
                if kind == "rss":
                    items = fetch_rss(src, client)
                elif kind == "federal_register":
                    items = fetch_federal_register(src, client, since)
                elif kind == "congress":
                    items = fetch_congress(src, client, since)
                elif kind == "irs_news":
                    items = fetch_irs_news(src, client, now)
                else:
                    raise ValueError(f"unknown source type {kind!r}")
                items = [i for i in items if i.title and i.url and (i.published is None or i.published >= since)]
                if src.get("keywords"):
                    items = [i for i in items if matches_keywords(i, src["keywords"])]
                if src.get("strip_bylines"):
                    for i in items:
                        i.title = strip_byline(i.title)
                if src.get("exclude"):   # titles containing any of these are dropped (e.g. routine paperwork notices)
                    items = [i for i in items if not any(x.lower() in i.title.lower() for x in src["exclude"])]
                all_items.extend(items)
                results.append(SourceResult(src["id"], True, len(items)))
                log.info("%-22s %3d items", src["id"], len(items))
            except Exception as e:  # noqa: BLE001 - report and keep going
                error = redact(str(e).splitlines()[0] if str(e) else type(e).__name__)[:200]
                results.append(SourceResult(src["id"], False, error=error))
                log.warning("%-22s FAILED: %s", src["id"], error)
        all_items = dedupe(all_items)
        sponsored = [i for i in all_items if is_sponsored(i)]
        if sponsored:
            log.info("Dropped %d sponsored items: %s", len(sponsored), "; ".join(i.title[:60] for i in sponsored))
            all_items = [i for i in all_items if not is_sponsored(i)]
        if config.get("fetch_articles", True):
            enrich(all_items, client)
    return all_items, results


def redact(text: str) -> str:
    """Strip API keys from error text; errors are shown on public run pages."""
    text = re.sub(r"(api_key=)[^&\s'\"]+", r"\1REDACTED", text)
    key = os.environ.get("CONGRESS_API_KEY")
    return text.replace(key, "REDACTED") if key else text


def dedupe(items: list[Item]) -> list[Item]:
    seen_ids, seen_titles, out = set(), set(), []
    for i in items:
        title_key = re.sub(r"\W+", "", i.title.lower())
        if i.id in seen_ids or title_key in seen_titles:
            continue
        seen_ids.add(i.id)
        seen_titles.add(title_key)
        out.append(i)
    return out
