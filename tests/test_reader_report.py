from pathlib import Path

from donorbrief.reader_report import link_places

EMAIL = Path(__file__).resolve().parent.parent / "archive" / "2026-11-20" / "email.html"


def test_places_every_story_by_section_and_skips_mailchimp_links():
    places = link_places(EMAIL.read_text())
    bill = places["https://www.congress.gov/bill/119th-congress/senate-bill/5755"]
    assert bill["places"] == ["top (summary and trends)", "news: Policy & Regulation"]
    assert bill["headline"].startswith("A new Senate bill")
    assert not any("mailchimp" in u or "list-manage" in u for u in places)
    news = [p for p in places.values() if any(x.startswith("news:") for x in p["places"])]
    assert len(news) == 12   # the brief says "12 stories"
