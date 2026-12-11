"""Build the public archive of sent briefs as a static site.

    python -m donorbrief.archive [--archive archive] [--out site]

Each sent brief lives in archive/<YYYY-MM-DD>/: email.html and meta.json, saved by the weekly run
from Mailchimp once staff send it (see donorbrief/sent.py), so the archive shows exactly what went
out. Folders holding a rendered.json instead are rendered with the archive's own page template. The site is plain HTML (an index plus one page per brief), so it can be hosted
anywhere: Vercel, GitHub Pages, or IoG's own website.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date, timedelta
from pathlib import Path

from jinja2 import Environment, FileSystemLoader

ROOT = Path(__file__).resolve().parent.parent

# Mailchimp's hosted sign-up form for the IoG audience. The hidden `tags` field (838 = "DonorBrief signup")
# puts new readers on the list the weekly brief is sent to (config/sources.yaml: mailchimp.send_to_tag).
SIGNUP = {
    "action": "https://instituteongenerosity.us22.list-manage.com/subscribe/post?u=cc7736b8a45b35fe41b7ffccc&id=f0f2f5193b",
    "honeypot": "b_cc7736b8a45b35fe41b7ffccc_f0f2f5193b",
    "tag_id": 838,
}

# Other free tools from the Institute on Generosity, linked in the site footer.
IOG_TOOLS = [
    {"name": "Open Philanthropy Advisor", "url": "https://open-philanthropy-advisor.vercel.app",
     "about": "Talk through your giving and leave with a plan."},
    {"name": "PhilWiki", "url": "https://nombot.vercel.app/", "about": "Search US nonprofits and ask questions about them in plain language."},
    {"name": "Philanthropy Map", "url": "https://philanthromap.vercel.app/", "about": "See where foundation grants go, county by county."},
]


def monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def week_label(d: date) -> str:
    m = monday(d)
    return f"Week of {m:%B} {m.day}, {m.year}"


NAV = ('<div style="background:#000;padding:12px 16px;font-family:\'DM Sans\',Arial,sans-serif;font-size:13px;">'
       '<a href="../" style="color:#00BFFF;text-decoration:none;font-weight:700;">&larr; All DonorBrief issues</a>'
       '<a href="../#subscribe" style="float:right;color:#FFFFFF;text-decoration:none;font-weight:700;">Get it by email &rarr;</a></div>')


def load_briefs(archive: Path) -> list[dict]:
    briefs = []
    for folder in sorted((p for p in archive.iterdir() if p.is_dir()), reverse=True) if archive.exists() else []:
        slug = folder.name
        date.fromisoformat(slug[:10])  # folder names start with the date; fail loudly otherwise
        if (folder / "meta.json").exists() and (folder / "email.html").exists():
            meta = json.loads((folder / "meta.json").read_text())
            sent_on = date.fromisoformat(meta["sent_at"][:10])
            briefs.append({"slug": slug, "subject": meta["subject"], "intro": meta.get("preview_text", ""),
                           "week_of": week_label(sent_on), "week": monday(sent_on), "email": folder / "email.html",
                           "count": len(meta.get("stories", [])),
                           "campaign_id": meta.get("campaign_id")})
        elif (folder / "rendered.json").exists():
            data = json.loads((folder / "rendered.json").read_text())
            data["slug"] = slug
            data["week"] = monday(date.fromisoformat(slug[:10]))
            data["count"] = sum(len(s["entries"]) for s in data["sections"])
            briefs.append(data)
    return briefs


def one_per_week(items: list[dict]) -> list[dict]:
    """The index lists one brief per week (weeks start Monday), newest first: the sent one if there is
    one, otherwise the newest draft. Other copies keep their pages but drop off the index."""
    best: dict[date, dict] = {}
    for b in sorted(items, key=lambda b: (not b.get("draft"), b["slug"])):
        best[b["week"]] = b   # later wins: sent beats draft, then newer beats older
    return [best[w] for w in sorted(best, reverse=True)]


def with_nav(email_html: str) -> str:
    """The sent email as a web page, with a link back to the archive index."""
    m = re.search(r"<body[^>]*>", email_html)
    return email_html[:m.end()] + NAV + email_html[m.end():] if m else NAV + email_html


def build(archive: Path, out: Path) -> int:
    env = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"), autoescape=True)
    briefs = load_briefs(archive)
    drafts = load_previews(ROOT / "previews", {b.get("campaign_id") for b in briefs})
    listed = one_per_week(briefs + drafts)
    out.mkdir(parents=True, exist_ok=True)
    (out / "index.html").write_text(env.get_template("archive_index.html.j2").render(
        briefs=listed, signup=SIGNUP, tools=IOG_TOOLS))
    page = env.get_template("archive_brief.html.j2")
    for i, b in enumerate(briefs):
        (out / b["slug"]).mkdir(exist_ok=True)
        if "email" in b:
            html = with_nav(b["email"].read_text())
        else:
            newer = briefs[i - 1] if i > 0 else None
            older = briefs[i + 1] if i + 1 < len(briefs) else None
            html = page.render(brief=b, newer=newer, older=older)
        (out / b["slug"] / "index.html").write_text(html)
    build_previews(ROOT / "previews", out)
    return len(briefs)


PREVIEW_BANNER = (
    '<div style="max-width:600px;margin:0 auto;padding:14px 16px;font:14px/1.45 -apple-system,Segoe UI,Arial,sans-serif;'
    'color:#334155">This issue was posted here but not emailed. Every story links to its original source.</div>'
)


def load_previews(previews: Path, sent_ids: set) -> list[dict]:
    """Drafts with a meta.json, listed on the index as not sent; a draft whose campaign was later sent is left out
    (the sent copy is listed instead)."""
    drafts = []
    for meta_file in sorted(previews.glob("*/meta.json")) if previews.exists() else []:
        meta = json.loads(meta_file.read_text())
        if meta.get("campaign_id") in sent_ids:
            continue
        d = date.fromisoformat(meta_file.parent.name[:10])
        drafts.append({"slug": meta_file.parent.name, "href": f"preview/{meta_file.parent.name}/", "draft": True,
                       "subject": meta["subject"], "intro": meta.get("preview_text", ""),
                       "week_of": week_label(d), "week": monday(d)})
    return drafts


def build_previews(previews: Path, out: Path) -> int:
    """Drafts shared before sending: previews/<date>/email.html becomes /preview/<date>/, with a draft banner.
    Those with a meta.json are listed on the archive index as drafts; all ask search engines not to index them."""
    count = 0
    for folder in sorted(p for p in previews.iterdir() if p.is_dir()) if previews.exists() else []:
        date.fromisoformat(folder.name[:10])
        email = (folder / "email.html").read_text()
        email = re.sub(r"(<head[^>]*>)", r'\1<meta name="robots" content="noindex">', email, count=1)
        # Drafts were never sent, so their footer's review-before-sending line isn't true here.
        email = email.replace("AI-drafted from public sources and reviewed by Institute on Generosity staff before sending.",
                              "Written with AI from public news sources. Every story links to where it came from.")
        m = re.search(r"<body[^>]*>", email)
        top = NAV.replace('href="../"', 'href="../../"') + PREVIEW_BANNER
        email = email[:m.end()] + top + email[m.end():] if m else top + email
        dest = out / "preview" / folder.name
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "index.html").write_text(email)
        count += 1
    return count


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--archive", type=Path, default=ROOT / "archive")
    parser.add_argument("--out", type=Path, default=ROOT / "site")
    args = parser.parse_args()
    n = build(args.archive, args.out)
    print(f"Built {n} briefs into {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
