import json

import httpx
import pytest

from donorbrief import mailchimp

KEY = "abc123-us21"  # fake; real keys are longer
CFG = {"mailchimp": {"enabled": True, "audience_id": "abc123", "from_name": "Institute on Generosity",
                     "reply_to": "info@example.org", "test_emails": ["reviewer@example.org"]}}
RENDERED = {
    "subject": "Billion-dollar gifts & the IRS's year ahead",
    "intro": "This week's giving news was dominated by size. Second sentence here.",
    "week_of": "October 12, 2026",
    "sections": [{"title": "Sector News", "entries": [
        {"headline": "A <b>big</b> gift", "body": "Details.", "url": "https://example.org/a", "source": "Chronicle"}]}],
}


@pytest.fixture
def draft(tmp_path):
    (tmp_path / "rendered.json").write_text(json.dumps(RENDERED))
    return tmp_path


def recording_client(calls, fail_on=None):
    def handler(req):
        calls.append((req.method, req.url.path, json.loads(req.content) if req.content else None, req.headers))
        assert req.url.host == "us21.api.mailchimp.com"
        if fail_on and fail_on in req.url.path:
            return httpx.Response(400, json={"title": "Invalid Resource", "detail": f"bad request for key {KEY}",
                                             "errors": [{"field": "recipients.list_id", "message": "not found"}]})
        if req.url.path.endswith("/campaigns"):
            return httpx.Response(200, json={"id": "c1", "web_id": 42})
        return httpx.Response(204)
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_server_prefix():
    assert mailchimp.server_prefix(KEY) == "us21"
    with pytest.raises(mailchimp.MailchimpError):
        mailchimp.server_prefix("not-a-key")


def test_creates_draft_sets_content_and_sends_preview_never_sends(draft, monkeypatch):
    monkeypatch.setenv("MAILCHIMP_API_KEY", KEY)
    calls = []
    result = mailchimp.deliver(draft, CFG, recording_client(calls))

    assert result["status"] == "draft_created"
    assert result["edit_url"] == "https://us21.admin.mailchimp.com/campaigns/edit?id=42"
    assert [(m, p) for m, p, _, _ in calls] == [
        ("POST", "/3.0/campaigns"),
        ("PUT", "/3.0/campaigns/c1/content"),
        ("POST", "/3.0/campaigns/c1/actions/test"),
    ]
    create = calls[0][2]
    assert create["recipients"]["list_id"] == "abc123"
    assert create["settings"]["subject_line"] == "DonorBrief: " + RENDERED["subject"]
    assert create["settings"]["preview_text"] == "This week's giving news was dominated by size."
    html = calls[1][2]["html"]
    assert "*|UNSUB|*" in html and "*|LIST:ADDRESSLINE|*" in html
    assert "A &lt;b&gt;big&lt;/b&gt; gift" in html  # model text stays escaped
    assert calls[2][2] == {"test_emails": ["reviewer@example.org"], "send_type": "html"}
    assert not any(p.endswith("/actions/send") for _, p, _, _ in calls)
    assert calls[0][3]["authorization"].startswith("Basic ")
    assert json.loads((draft / "delivery.json").read_text())["status"] == "draft_created"


def test_skips_without_key(draft, monkeypatch):
    monkeypatch.delenv("MAILCHIMP_API_KEY", raising=False)
    calls = []
    assert mailchimp.deliver(draft, CFG, recording_client(calls))["status"] == "skipped"
    assert calls == []


def test_missing_settings_fail_before_any_call(draft, monkeypatch):
    monkeypatch.setenv("MAILCHIMP_API_KEY", KEY)
    calls = []
    cfg = {"mailchimp": {**CFG["mailchimp"], "audience_id": ""}}
    result = mailchimp.deliver(draft, cfg, recording_client(calls))
    assert result["status"] == "failed" and "audience_id" in result["error"]
    assert calls == []


def test_api_errors_are_reported_without_the_key(draft, monkeypatch):
    monkeypatch.setenv("MAILCHIMP_API_KEY", KEY)
    result = mailchimp.deliver(draft, CFG, recording_client([], fail_on="/campaigns"))
    assert result["status"] == "failed"
    assert "recipients.list_id: not found" in result["error"]
    assert KEY not in result["error"] and "REDACTED" in result["error"]


def test_regular_email_has_no_mailchimp_tags():
    from jinja2 import Environment, FileSystemLoader
    env = Environment(loader=FileSystemLoader("donorbrief/templates"), autoescape=True)
    html = env.get_template("brief.html.j2").render(brief=RENDERED, sections=RENDERED["sections"], week_of="x")
    assert "*|UNSUB|*" not in html


def tag_client(calls, segments):
    def handler(req):
        calls.append((req.method, req.url.path, json.loads(req.content) if req.content else None))
        if "/segments" in req.url.path:
            assert req.url.params["type"] == "static"
            return httpx.Response(200, json={"segments": segments})
        if req.url.path.endswith("/campaigns"):
            return httpx.Response(200, json={"id": "c1", "web_id": 42})
        return httpx.Response(204)
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_tag_limits_recipients_to_tagged_contacts(draft, monkeypatch):
    monkeypatch.setenv("MAILCHIMP_API_KEY", KEY)
    cfg = {"mailchimp": {**CFG["mailchimp"], "send_to_tag": "donorbrief demo"}}
    calls = []
    result = mailchimp.deliver(draft, cfg, tag_client(calls, [{"id": 7, "name": "Board", "member_count": 9},
                                                               {"id": 88, "name": "DonorBrief demo", "member_count": 12}]))
    assert result["status"] == "draft_created"
    create = next(c for c in calls if c[0] == "POST" and c[1].endswith("/campaigns"))
    assert create[2]["recipients"] == {"list_id": "abc123", "segment_opts": {"saved_segment_id": 88}}


def test_several_tags_send_to_anyone_on_any_of_them(draft, monkeypatch):
    monkeypatch.setenv("MAILCHIMP_API_KEY", KEY)
    cfg = {"mailchimp": {**CFG["mailchimp"], "send_to_tag": ["DonorBrief demo", "DonorBrief signup"]}}
    calls = []
    result = mailchimp.deliver(draft, cfg, tag_client(calls, [{"id": 88, "name": "DonorBrief demo", "member_count": 11},
                                                               {"id": 99, "name": "DonorBrief signup", "member_count": 0}]))
    assert result["status"] == "draft_created"
    create = next(c for c in calls if c[0] == "POST" and c[1].endswith("/campaigns"))
    opts = create[2]["recipients"]["segment_opts"]
    assert opts["match"] == "any" and [c["value"] for c in opts["conditions"]] == [88, 99]


def test_one_missing_tag_of_several_stops_the_draft(draft, monkeypatch):
    monkeypatch.setenv("MAILCHIMP_API_KEY", KEY)
    cfg = {"mailchimp": {**CFG["mailchimp"], "send_to_tag": ["DonorBrief demo", "DonorBrief signup"]}}
    calls = []
    result = mailchimp.deliver(draft, cfg, tag_client(calls, [{"id": 88, "name": "DonorBrief demo", "member_count": 11}]))
    assert result["status"] == "failed" and "DonorBrief signup" in result["error"]
    assert not any(c[0] == "POST" for c in calls)


@pytest.mark.parametrize("segments", [[{"id": 7, "name": "Board", "member_count": 9}],
                                      [{"id": 88, "name": "DonorBrief demo", "member_count": 0}]])
def test_missing_or_empty_tag_never_falls_back_to_whole_audience(draft, monkeypatch, segments):
    monkeypatch.setenv("MAILCHIMP_API_KEY", KEY)
    cfg = {"mailchimp": {**CFG["mailchimp"], "send_to_tag": "DonorBrief demo"}}
    calls = []
    result = mailchimp.deliver(draft, cfg, tag_client(calls, segments))
    assert result["status"] == "failed" and "DonorBrief demo" in result["error"]
    assert not any(c[0] == "POST" for c in calls)   # no campaign was created at all


def test_subject_always_starts_with_donorbrief_once():
    assert mailchimp.email_subject("AI floods funders") == "DonorBrief: AI floods funders"
    for already in ("DonorBrief: AI floods funders", "Donor Brief | AI floods funders", "donorbrief - AI floods funders"):
        assert mailchimp.email_subject(already) == "DonorBrief: AI floods funders"


def test_campaign_subject_line_has_the_prefix(draft, monkeypatch):
    monkeypatch.setenv("MAILCHIMP_API_KEY", KEY)
    calls = []
    mailchimp.deliver(draft, CFG, recording_client(calls))
    create = next(c for c in calls if c[0] == "POST" and c[1].endswith("/campaigns"))
    assert create[2]["settings"]["subject_line"] == "DonorBrief: " + RENDERED["subject"]


def test_tag_contacts_reports_counts_and_never_echoes_addresses():
    from donorbrief import contacts
    calls = []

    def call(method, path, body=None):
        calls.append((method, path, body))
        if body and body.get("email_address") == "bad@example.org":
            raise mailchimp.MailchimpError("PUT x -> 400: bad@example.org looks fake")
        return {"status": "unsubscribed" if body and body.get("email_address") == "gone@example.org" else "subscribed"}

    rows = [{"Email Address": "A@Example.org", "First Name": "A", "Last Name": ""},
            {"Email Address": "gone@example.org"}, {"Email Address": "bad@example.org"}]
    r = contacts.tag_contacts(rows, "aud1", "DonorBrief demo", call)
    assert (r["total"], r["tagged"], r["not_subscribed"]) == (3, 2, 1)
    assert r["failed_rows"] and "bad@example.org" not in r["failed_rows"][0] and r["failed_rows"][0].startswith("row 3")
    put = calls[0]
    assert put[2] == {"email_address": "a@example.org", "status_if_new": "subscribed", "merge_fields": {"FNAME": "A"}}
    assert calls[1][2] == {"tags": [{"name": "DonorBrief demo", "status": "active"}]}


def test_tag_contacts_restores_archived_but_not_unsubscribed():
    from donorbrief import contacts
    calls = []

    def call(method, path, body=None):
        calls.append((method, body))
        if method == "PUT":
            return {"status": "archived" if body["email_address"].startswith("arch") else "unsubscribed"}
        return {"status": "subscribed"} if method == "PATCH" else {}

    r = contacts.tag_contacts([{"Email Address": "arch@example.org"}, {"Email Address": "unsub@example.org"}], "a", "T", call)
    assert [c for c in calls if c[0] == "PATCH"] == [("PATCH", {"status": "subscribed"})]
    assert (r["tagged"], r["not_subscribed"]) == (2, 1)


# ---------- auto_send ----------

from datetime import datetime, timezone

SEGMENTS = [{"id": 88, "name": "DonorBrief demo", "member_count": 12}]
MONDAY_6AM_ET = datetime(2026, 12, 7, 11, 17, tzinfo=timezone.utc)   # 6:17 a.m. Eastern (EST)
AUTO = {"mailchimp": {**CFG["mailchimp"], "send_to_tag": "DonorBrief demo", "auto_send": True, "send_at": ""}}


def send_client(calls, ready=True, schedule_ok=True):
    def handler(req):
        calls.append((req.method, req.url.path, json.loads(req.content) if req.content else None))
        if "/segments" in req.url.path:
            return httpx.Response(200, json={"segments": SEGMENTS})
        if req.url.path.endswith("/campaigns"):
            return httpx.Response(200, json={"id": "c1", "web_id": 42})
        if req.url.path.endswith("/send-checklist"):
            return httpx.Response(200, json={"is_ready": ready, "items": [] if ready else
                                             [{"type": "error", "heading": "Your From address is not verified"}]})
        if req.url.path.endswith("/actions/schedule") and not schedule_ok:
            return httpx.Response(400, json={"title": "Bad Request", "detail": "Scheduling is not available on this plan"})
        return httpx.Response(204)
    return httpx.Client(transport=httpx.MockTransport(handler))


def paths(calls):
    return [p.rsplit("/", 1)[-1] for _, p, _ in calls]


def test_auto_send_off_by_default_never_sends(draft, monkeypatch):
    monkeypatch.setenv("MAILCHIMP_API_KEY", KEY)
    cfg = {"mailchimp": {**AUTO["mailchimp"], "auto_send": False}}
    calls = []
    result = mailchimp.deliver(draft, cfg, send_client(calls), now=MONDAY_6AM_ET)
    assert "send" not in result
    assert not {"send", "schedule", "send-checklist"} & set(paths(calls))
    html = next(c[2]["html"] for c in calls if c[1].endswith("/content"))
    assert "reviewed by Institute on Generosity staff before sending" in html


def test_auto_send_sends_after_the_checklist_and_footer_drops_the_review_claim(draft, monkeypatch):
    monkeypatch.setenv("MAILCHIMP_API_KEY", KEY)
    calls = []
    result = mailchimp.deliver(draft, AUTO, send_client(calls), now=MONDAY_6AM_ET)
    assert result["status"] == "draft_created" and result["send"] == {"status": "sent"}
    assert paths(calls)[-2:] == ["send-checklist", "send"]
    html = next(c[2]["html"] for c in calls if c[1].endswith("/content"))
    assert "reviewed by" not in html and "Every story links to its source" in html
    assert json.loads((draft / "delivery.json").read_text())["send"]["status"] == "sent"


def test_auto_send_schedules_for_send_at_eastern(draft, monkeypatch):
    monkeypatch.setenv("MAILCHIMP_API_KEY", KEY)
    cfg = {"mailchimp": {**AUTO["mailchimp"], "send_at": "08:00"}}
    calls = []
    result = mailchimp.deliver(draft, cfg, send_client(calls), now=MONDAY_6AM_ET)
    assert result["send"]["status"] == "scheduled"
    schedule = next(c for c in calls if c[1].endswith("/actions/schedule"))
    assert schedule[2] == {"schedule_time": "2026-12-07T13:00:00Z"}   # 8:00 a.m. EST
    assert "send" not in paths(calls)


def test_send_time_rounds_up_and_falls_back_to_now_when_late():
    assert mailchimp.send_time("08:05", MONDAY_6AM_ET) == datetime(2026, 12, 7, 13, 15, tzinfo=timezone.utc)
    assert mailchimp.send_time("06:20", MONDAY_6AM_ET) is None        # too close: send now
    late = datetime(2026, 12, 7, 22, 40, tzinfo=timezone.utc)          # GitHub ran the job hours late
    assert mailchimp.send_time("08:00", late) is None
    assert mailchimp.send_time("", MONDAY_6AM_ET) is None
    with pytest.raises(mailchimp.MailchimpError):
        mailchimp.send_time("8am", MONDAY_6AM_ET)


def test_schedule_refused_sends_now(draft, monkeypatch):
    monkeypatch.setenv("MAILCHIMP_API_KEY", KEY)
    cfg = {"mailchimp": {**AUTO["mailchimp"], "send_at": "08:00"}}
    calls = []
    result = mailchimp.deliver(draft, cfg, send_client(calls, schedule_ok=False), now=MONDAY_6AM_ET)
    assert result["send"]["status"] == "sent" and "Scheduling is not available" in result["send"]["note"]
    assert paths(calls)[-2:] == ["schedule", "send"]


def test_failed_checklist_leaves_the_draft_unsent(draft, monkeypatch):
    monkeypatch.setenv("MAILCHIMP_API_KEY", KEY)
    calls = []
    result = mailchimp.deliver(draft, AUTO, send_client(calls, ready=False), now=MONDAY_6AM_ET)
    assert result["status"] == "draft_created"
    assert result["send"]["status"] == "not_sent" and "From address is not verified" in result["send"]["reason"]
    assert not {"send", "schedule"} & set(paths(calls))


def test_auto_send_never_goes_to_the_whole_audience(draft, monkeypatch):
    monkeypatch.setenv("MAILCHIMP_API_KEY", KEY)
    cfg = {"mailchimp": {**AUTO["mailchimp"], "send_to_tag": ""}}
    calls = []
    result = mailchimp.deliver(draft, cfg, send_client(calls), now=MONDAY_6AM_ET)
    assert result["send"]["status"] == "not_sent" and "send_to_tag" in result["send"]["reason"]
    assert not {"send", "schedule", "send-checklist"} & set(paths(calls))


def test_sample_runs_never_send(draft, monkeypatch):
    monkeypatch.setenv("MAILCHIMP_API_KEY", KEY)
    calls = []
    result = mailchimp.deliver(draft, AUTO, send_client(calls), allow_send=False, now=MONDAY_6AM_ET)
    assert result["send"] == {"status": "not_sent", "reason": "sample run: never sent", "expected": True}
    assert not {"send", "schedule", "send-checklist"} & set(paths(calls))


def test_auto_send_value_must_be_exactly_true(draft, monkeypatch):
    monkeypatch.setenv("MAILCHIMP_API_KEY", KEY)
    cfg = {"mailchimp": {**AUTO["mailchimp"], "auto_send": "false"}}   # a quoted string in YAML is not "on"
    calls = []
    assert "send" not in mailchimp.deliver(draft, cfg, send_client(calls), now=MONDAY_6AM_ET)


def check_client(calls, segments, domains, fail_ping=False):
    def handler(req):
        calls.append((req.method, req.url.path))
        if fail_ping and req.url.path.endswith("/ping"):
            return httpx.Response(401, json={"title": "API Key Invalid", "detail": f"Your API key {KEY} may be invalid"})
        if "/segments" in req.url.path:
            return httpx.Response(200, json={"segments": segments})
        if "/verified-domains" in req.url.path:
            return httpx.Response(200, json={"domains": domains})
        if "/lists/" in req.url.path:
            return httpx.Response(200, json={"name": "IoG"})
        return httpx.Response(200, json={"health_status": "Everything's Chimpy!"})
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_check_connection_is_read_only_and_reports_each_part(monkeypatch):
    monkeypatch.setenv("MAILCHIMP_API_KEY", KEY)
    cfg = {"mailchimp": {**CFG["mailchimp"], "send_to_tag": "DonorBrief demo"}}
    calls = []
    out = mailchimp.check_connection(cfg, check_client(calls, [{"id": 88, "name": "DonorBrief demo", "member_count": 3}],
                                                      [{"domain": "example.org", "verified": True}]))
    assert out["ok"], out
    assert [c["check"] for c in out["checks"]] == ["API key", "Audience", "Tag", "Reply-to domain"]
    assert "3 subscribed contacts" in out["checks"][2]["detail"]
    assert all(m == "GET" for m, _ in calls)   # never creates or sends anything


def test_check_connection_flags_bad_key_unverified_domain_and_missing_tag(monkeypatch):
    monkeypatch.setenv("MAILCHIMP_API_KEY", KEY)
    out = mailchimp.check_connection(CFG, check_client([], [], [], fail_ping=True))
    assert not out["ok"] and out["checks"][0]["check"] == "API key" and KEY not in out["checks"][0]["detail"]

    cfg = {"mailchimp": {**CFG["mailchimp"], "send_to_tag": "DonorBrief demo"}}
    out = mailchimp.check_connection(cfg, check_client([], [], [{"domain": "example.org", "verified": False}]))
    failed = {c["check"] for c in out["checks"] if not c["ok"]}
    assert failed == {"Tag", "Reply-to domain"}


def test_check_connection_without_key(monkeypatch):
    monkeypatch.delenv("MAILCHIMP_API_KEY", raising=False)
    assert mailchimp.check_connection(CFG)["ok"] is False
