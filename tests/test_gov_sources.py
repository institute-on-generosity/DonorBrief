from datetime import datetime, timezone
from urllib.parse import parse_qs

import httpx

from donorbrief import sources

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
RealClient = httpx.Client

IRS_PAGE = """
<div class="field--item"><div class="field_pup_media_document_teaser"><h2>
  <a href="/newsroom/irs-reminder-charitable-deduction" rel="bookmark"><span>IRS reminder: Permanent charitable contribution deduction begins</span></a>
</h2></div><div class="field field--name-field-pup-description-abstract field__item">IR-2026-135, Nov. 30, 2026 &mdash; Taxpayers who don't itemize can deduct cash gifts to charity.</div></div>
<div class="field--item"><div class="field_pup_media_document_teaser"><h2>
  <a href="/newsroom/interest-rates-increase" rel="bookmark"><span>Interest rates increase for the first quarter of 2027</span></a>
</h2></div><div class="field field--name-field-pup-description-abstract field__item">IR-2026-144, Sept. 24, 2026 — Rates go up.</div></div>
"""


def test_parse_irs_news_reads_title_link_date_and_number():
    out = sources.parse_irs_news(IRS_PAGE)
    assert out[0][0] == "https://www.irs.gov/newsroom/irs-reminder-charitable-deduction"
    assert out[0][1].startswith("IRS reminder: Permanent charitable")
    assert out[0][2] == datetime(2026, 11, 30, tzinfo=timezone.utc)
    assert out[0][3].startswith("IR-2026-135: Taxpayers who don't itemize")
    assert out[1][2] == datetime(2026, 9, 24, tzinfo=timezone.utc)   # "Sept." abbreviation


def gov_client(seen):
    def handler(req):
        seen.append(req.url)
        if "federalregister.gov" in req.url.host:
            return httpx.Response(200, json={"results": [
                {"title": "Federal Scholarship Tax Credit; Hearing", "html_url": "https://fr.example/1", "publication_date": "2026-11-28",
                 "abstract": "Contributions to scholarship granting organizations.", "type": "Proposed Rule"},
                {"title": "Agency Information Collection Activities; Comment Request on Gift and Estate Tax", "html_url": "https://fr.example/2",
                 "publication_date": "2026-11-28", "abstract": "Paperwork burden for estate tax forms.", "type": "Notice"},
                {"title": "Income Taxes", "html_url": "https://fr.example/3", "publication_date": "2026-11-28", "abstract": "Depreciation.", "type": "Rule"},
            ]})
        if req.url.path.endswith("current-month"):
            return httpx.Response(200, text=IRS_PAGE)
        return httpx.Response(404, text="not yet")   # last month's page doesn't exist until the month is over
    return RealClient(transport=httpx.MockTransport(handler))


def test_government_sources_keep_charity_items_and_drop_paperwork(monkeypatch):
    seen = []
    monkeypatch.setattr(sources.httpx, "Client", lambda **kw: gov_client(seen))
    cfg = {"window_days": 7, "fetch_articles": False, "sources": [
        {"id": "federal_register_irs", "name": "Federal Register (IRS)", "type": "federal_register", "agency": "internal-revenue-service",
         "keywords": ["charit", "scholarship granting", "estate tax"], "exclude": ["Agency Information Collection Activities"]},
        {"id": "irs_news", "name": "IRS", "type": "irs_news", "keywords": ["charit"]},
    ]}
    items, results = sources.collect(cfg, NOW)
    assert all(r.ok for r in results), results
    assert sorted(i.title for i in items) == [
        "IRS reminder: Permanent charitable contribution deduction begins",
        "Proposed Rule: Federal Scholarship Tax Credit; Hearing",
    ]
    fr = next(u for u in seen if "federalregister.gov" in u.host)
    assert "conditions[term]" not in parse_qs(fr.query.decode())   # no full-text term unless one is configured
    assert any(u.path.endswith("news-releases-for-november-2026") for u in seen)


def test_irs_page_without_releases_is_reported_as_a_failure(monkeypatch):
    monkeypatch.setattr(sources.httpx, "Client", lambda **kw: RealClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text="<html>redesigned</html>"))))
    _, results = sources.collect({"fetch_articles": False, "sources": [{"id": "irs_news", "name": "IRS", "type": "irs_news"}]}, NOW)
    assert not results[0].ok and "layout" in results[0].error


def test_strip_byline_cuts_glued_author_names_only():
    assert sources.strip_byline("The Case for Pooled Funds in a Time of DisruptionOtha Cole Co-Director, Nonprofit Sustainability "
                                "Initiative") == "The Case for Pooled Funds in a Time of Disruption"
    assert sources.strip_byline("Does the Nonprofit Sector Actually Have a ‘Narrative Problem?’Phil Buchanan President, CEP") \
        == "Does the Nonprofit Sector Actually Have a ‘Narrative Problem?’"
    assert sources.strip_byline("Is Yours a Learning Philanthropy?") == "Is Yours a Learning Philanthropy?"
