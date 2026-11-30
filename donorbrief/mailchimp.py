"""Hand a finished brief to Mailchimp.

    python -m donorbrief.mailchimp drafts/2026-10-12

The weekly run calls this after writing the draft. It creates a regular campaign addressed
to the configured audience, sets its HTML, and emails a preview copy to the reviewers.

By default it stops there: a person reviews the draft in Mailchimp and presses Send. With
`mailchimp.auto_send: true` it also sends the campaign (or schedules it for `send_at`), but
only to a tagged group, and only once Mailchimp's own send checklist passes. If anything is
not right, the draft is left for a person and the result says why.

Needs MAILCHIMP_API_KEY (Mailchimp: Profile -> Extras -> API keys) and the `mailchimp`
settings in config/sources.yaml. Without them it does nothing.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import yaml
from jinja2 import Environment, FileSystemLoader

ROOT = Path(__file__).resolve().parent.parent
log = logging.getLogger("donorbrief.mailchimp")


class MailchimpError(Exception):
    pass


def server_prefix(key: str) -> str:
    """Mailchimp keys end in their data center, e.g. 'abc123-us21' -> 'us21'."""
    m = re.fullmatch(r"[0-9a-f]+-([a-z]+\d+)", key.strip())
    if not m:
        raise MailchimpError("MAILCHIMP_API_KEY doesn't look like a Mailchimp key (expected '<key>-us<N>').")
    return m.group(1)


def render_email(rendered: dict, reviewed: bool = True) -> str:
    """The brief's email HTML, plus the unsubscribe and address lines Mailchimp requires.
    `reviewed` is False when the brief goes out without a person pressing Send; the footer says so."""
    env = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"), autoescape=True)
    return env.get_template("brief.html.j2").render(
        brief=rendered, sections=rendered["sections"], week_of=rendered.get("week_of", ""), mailchimp=True,
        reviewed=reviewed)


BRAND = re.compile(r"^\s*donor\s*brief\s*[:|\-–—]*\s*", re.I)


def email_subject(subject: str) -> str:
    """Every subject line starts with "DonorBrief:" so readers know who is emailing them."""
    return ("DonorBrief: " + BRAND.sub("", subject).strip())[:150]


def preview_text(intro: str, limit: int = 140) -> str:
    first = re.split(r"(?<=[.!?])\s", intro.strip(), maxsplit=1)[0]
    return first if len(first) <= limit else first[: limit - 1].rstrip() + "…"


def check_settings(cfg: dict) -> list[str]:
    missing = [k for k in ("audience_id", "from_name", "reply_to") if not str(cfg.get(k) or "").strip()]
    return [f"mailchimp.{k} is empty in config/sources.yaml" for k in missing]


def api(client: httpx.Client, key: str):
    """A small Mailchimp API caller: call(method, path, body=None) -> JSON, raising MailchimpError."""
    base = f"https://{server_prefix(key)}.api.mailchimp.com/3.0"
    auth = ("donorbrief", key)

    def call(method: str, path: str, body: dict | None = None) -> dict:
        try:
            r = client.request(method, base + path, json=body, auth=auth, timeout=30)
        except httpx.HTTPError as e:
            raise MailchimpError(f"{method} {path}: {type(e).__name__}") from None
        if r.status_code >= 400:
            try:
                err = r.json()
                detail = err.get("detail") or err.get("title") or r.text
                if err.get("errors"):
                    detail += " " + "; ".join(f"{x.get('field')}: {x.get('message')}" for x in err["errors"])
            except ValueError:
                detail = r.text[:200]
            raise MailchimpError(f"{method} {path} -> {r.status_code}: {detail}")
        return r.json() if r.content else {}

    return call


def recipients(cfg: dict, call) -> dict:
    """Who the campaign goes to. With `send_to_tag` set, only contacts carrying that tag; if the tag
    can't be found or has no one on it, stop rather than ever falling back to the whole audience."""
    tag = str(cfg.get("send_to_tag") or "").strip()
    out = {"list_id": cfg["audience_id"]}
    if not tag:
        return out
    found = call("GET", f"/lists/{cfg['audience_id']}/segments?type=static&count=1000&fields=segments.id,segments.name,segments.member_count")
    match = [s for s in found.get("segments", []) if s.get("name", "").strip().lower() == tag.lower()]
    if not match:
        raise MailchimpError(f"Mailchimp tag {tag!r} not found in the audience; not creating a draft "
                             "(it would otherwise go to the whole audience)")
    if not match[0].get("member_count"):
        raise MailchimpError(f"Mailchimp tag {tag!r} has no subscribed contacts; not creating a draft")
    out["segment_opts"] = {"saved_segment_id": match[0]["id"]}
    return out


SEND_TZ = ZoneInfo("America/New_York")
MIN_LEAD = timedelta(minutes=20)   # Mailchimp needs a schedule time in the future, on a quarter hour


def auto_send_enabled(cfg: dict) -> bool:
    return cfg.get("auto_send") is True


def send_time(send_at: str | None, now: datetime) -> datetime | None:
    """When to schedule the send: today's `send_at` (HH:MM, US Eastern), rounded up to a quarter
    hour, in UTC. None means send now: no time set, or that time is already (nearly) past."""
    if not send_at:
        return None
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(send_at).strip())
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise MailchimpError(f"mailchimp.send_at must look like 08:00, not {send_at!r}")
    local = now.astimezone(SEND_TZ).replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
    local += timedelta(minutes=(-local.minute) % 15)
    at = local.astimezone(timezone.utc)
    return at if at - now >= MIN_LEAD else None


def send_campaign(cid: str, cfg: dict, call, now: datetime) -> dict:
    """Send or schedule a draft that already exists. Never raises: returns what happened, and
    on any problem leaves the draft for a person to send."""
    if not str(cfg.get("send_to_tag") or "").strip():
        return {"status": "not_sent", "reason": "auto_send needs send_to_tag; it never sends to the whole audience"}
    try:
        checklist = call("GET", f"/campaigns/{cid}/send-checklist")
        if not checklist.get("is_ready"):
            problems = [i.get("heading") or i.get("details") for i in checklist.get("items", []) if i.get("type") == "error"]
            return {"status": "not_sent", "reason": "Mailchimp's send checklist failed: " + ("; ".join(p for p in problems if p) or "not ready")}
        at = send_time(cfg.get("send_at"), now)
        if at:
            try:
                call("POST", f"/campaigns/{cid}/actions/schedule", {"schedule_time": at.strftime("%Y-%m-%dT%H:%M:%SZ")})
                return {"status": "scheduled", "send_time": at.isoformat()}
            except MailchimpError as e:
                log.warning("Scheduling failed (%s); sending now instead", e)
                call("POST", f"/campaigns/{cid}/actions/send")
                return {"status": "sent", "note": f"scheduling failed, sent immediately: {e}"}
        call("POST", f"/campaigns/{cid}/actions/send")
        return {"status": "sent"}
    except MailchimpError as e:
        return {"status": "not_sent", "reason": str(e)}


def create_draft(rendered: dict, cfg: dict, key: str, client: httpx.Client) -> dict:
    """Create the draft campaign and send preview copies. Returns ids and the edit link."""
    dc = server_prefix(key)
    call = api(client, key)

    title = f"DonorBrief: {rendered.get('week_of') or rendered['subject']}"
    campaign = call("POST", "/campaigns", {
        "type": "regular",
        "recipients": recipients(cfg, call),
        "settings": {
            "subject_line": email_subject(rendered["subject"]),
            "preview_text": preview_text(rendered["intro"]),
            "title": title,
            "from_name": cfg["from_name"],
            "reply_to": cfg["reply_to"],
        },
    })
    cid, web_id = campaign["id"], campaign.get("web_id")
    call("PUT", f"/campaigns/{cid}/content", {"html": render_email(rendered, reviewed=not auto_send_enabled(cfg))})

    tests = [e for e in (cfg.get("test_emails") or []) if e]
    if tests:
        call("POST", f"/campaigns/{cid}/actions/test", {"test_emails": tests, "send_type": "html"})

    return {
        "status": "draft_created",
        "campaign_id": cid,
        "title": title,
        "edit_url": f"https://{dc}.admin.mailchimp.com/campaigns/edit?id={web_id}" if web_id else None,
        "preview_sent_to": len(tests),
    }


def deliver(out_dir: Path, config: dict, client: httpx.Client | None = None, allow_send: bool = True,
            now: datetime | None = None) -> dict:
    """Create the Mailchimp draft for one draft folder, and send it if auto_send is on; writes
    delivery.json there.

    Returns {"status": "skipped" | "draft_created" | "failed", ...}. With auto_send on, a
    created draft also carries "send": {"status": "sent" | "scheduled" | "not_sent", ...}.
    allow_send=False (sample runs) always stops at the draft. Skips quietly when Mailchimp
    isn't set up yet, so the weekly run works before IoG connects it.
    """
    cfg = config.get("mailchimp") or {}
    key = os.environ.get("MAILCHIMP_API_KEY", "").strip()
    if not cfg.get("enabled", True):
        result = {"status": "skipped", "reason": "mailchimp.enabled is false"}
    elif not key:
        result = {"status": "skipped", "reason": "MAILCHIMP_API_KEY is not set"}
    elif problems := check_settings(cfg):
        result = {"status": "failed", "error": "; ".join(problems)}
    else:
        rendered = json.loads((out_dir / "rendered.json").read_text())
        own = client is None
        client = client or httpx.Client()
        try:
            result = create_draft(rendered, cfg, key, client)
            if auto_send_enabled(cfg):
                if allow_send:
                    result["send"] = send_campaign(result["campaign_id"], cfg, api(client, key),
                                                   now or datetime.now(timezone.utc))
                else:
                    result["send"] = {"status": "not_sent", "reason": "sample run: never sent", "expected": True}
                if result["send"].get("reason"):
                    result["send"]["reason"] = result["send"]["reason"].replace(key, "REDACTED")
        except MailchimpError as e:
            result = {"status": "failed", "error": str(e).replace(key, "REDACTED")}
        finally:
            if own:
                client.close()
    (out_dir / "delivery.json").write_text(json.dumps(result, indent=2))
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("draft", type=Path, help="A draft folder containing rendered.json")
    parser.add_argument("--config", type=Path, default=ROOT / "config" / "sources.yaml")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    result = deliver(args.draft, yaml.safe_load(args.config.read_text()))
    print(json.dumps(result, indent=2))
    return 1 if result["status"] == "failed" else 0


if __name__ == "__main__":
    sys.exit(main())
