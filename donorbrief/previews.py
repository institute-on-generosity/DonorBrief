"""Save DonorBrief drafts from Mailchimp as previews on the archive site (read-only in Mailchimp).

    python -m donorbrief.previews                 # the newest DonorBrief draft of each week not saved yet
    python -m donorbrief.previews <campaign_id>   # one draft, by Mailchimp campaign id

Each draft goes to previews/<YYYY-MM-DD>/ (email.html without Mailchimp's per-subscriber lines, and
meta.json), dated by the brief's own date in its campaign title. The archive site lists previews as
drafts that were not sent, and drops one once its campaign is sent and archived.
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import date, datetime
from pathlib import Path

import httpx

from .mailchimp import api
from .sent import public_copy

ROOT = Path(__file__).resolve().parent.parent
PREVIEWS = ROOT / "previews"
FIELDS = ("campaigns.id,campaigns.status,campaigns.create_time,campaigns.settings.title,"
          "campaigns.settings.subject_line,campaigns.settings.preview_text")


def brief_date(c: dict) -> date:
    """'DonorBrief: November 9, 2026' -> 2026-11-09; else the day the campaign was created."""
    m = re.search(r"([A-Z][a-z]+ \d{1,2}, \d{4})", c["settings"].get("title", ""))
    return datetime.strptime(m.group(1), "%B %d, %Y").date() if m else date.fromisoformat(c["create_time"][:10])


def save(c: dict, call, previews: Path = PREVIEWS) -> Path:
    folder = previews / brief_date(c).isoformat()
    folder.mkdir(parents=True, exist_ok=True)
    html = call("GET", f"/campaigns/{c['id']}/content").get("html", "")
    (folder / "email.html").write_text(public_copy(html))
    s = c["settings"]
    meta = {"campaign_id": c["id"], "subject": s.get("subject_line", ""), "preview_text": s.get("preview_text", ""),
            "created_at": c["create_time"]}
    (folder / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    return folder


def main() -> int:
    key = os.environ["MAILCHIMP_API_KEY"].strip()
    with httpx.Client() as client:
        call = api(client, key)
        found = call("GET", f"/campaigns?status=save&count=100&sort_field=create_time&sort_dir=DESC&fields={FIELDS}")
        drafts = [c for c in found.get("campaigns", [])
                  if c["settings"].get("title", "").startswith("DonorBrief:") and "TEST" not in c["settings"]["title"]]
        if len(sys.argv) > 1:
            drafts = [c for c in drafts if c["id"] in sys.argv[1:]]
        newest: dict[date, dict] = {}
        for c in drafts:  # newest first, so the first per date wins
            newest.setdefault(brief_date(c), c)
        for d, c in sorted(newest.items()):
            meta = PREVIEWS / d.isoformat() / "meta.json"
            if len(sys.argv) == 1 and meta.exists() and json.loads(meta.read_text())["campaign_id"] == c["id"]:
                continue
            print(f"Saved {save(c, call)}: {c['settings']['subject_line']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
