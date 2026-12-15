import json

from donorbrief.archive import load_previews


def write(folder, meta):
    folder.mkdir(parents=True)
    (folder / "email.html").write_text("<html><body>hi</body></html>")
    (folder / "meta.json").write_text(json.dumps(meta))


def test_drafts_are_listed_until_their_campaign_is_sent(tmp_path):
    write(tmp_path / "2026-11-02", {"campaign_id": "a", "subject": "Old draft", "preview_text": "x"})
    write(tmp_path / "2026-11-20", {"campaign_id": "sent-one", "subject": "Later sent", "preview_text": "y"})
    drafts = load_previews(tmp_path, {"sent-one"})
    assert [d["slug"] for d in drafts] == ["2026-11-02"]
    assert drafts[0]["href"] == "preview/2026-11-02/" and drafts[0]["draft"]
    assert drafts[0]["week_of"] == "Week of November 2, 2026"


def test_index_lists_one_brief_per_week_preferring_the_sent_one(tmp_path, monkeypatch):
    from donorbrief import archive
    monkeypatch.setattr(archive, "ROOT", tmp_path)
    write(tmp_path / "previews" / "2026-11-30", {"campaign_id": "d1", "subject": "Monday draft", "preview_text": "x"})
    write(tmp_path / "previews" / "2026-12-02", {"campaign_id": "d2", "subject": "Wednesday redo", "preview_text": "x"})
    write(tmp_path / "previews" / "2026-12-07", {"campaign_id": "d3", "subject": "Next week draft", "preview_text": "x"})
    folder = tmp_path / "archive" / "2026-12-07"
    write(folder, {"campaign_id": "s1", "subject": "Next week sent", "preview_text": "y", "sent_at": "2026-12-07T13:00:00+00:00"})
    archive.build(tmp_path / "archive", tmp_path / "site")
    index = (tmp_path / "site" / "index.html").read_text()
    assert index.count("Week of") == 2 and "Week of December 7, 2026" in index and "Week of November 30, 2026" in index
    assert "Next week sent" in index and "Next week draft" not in index
    assert "Wednesday redo" in index and "Monday draft" not in index
    assert 'name="tags" value="838"' in index and "givewiki.vercel.app" in index
    assert (tmp_path / "site" / "preview" / "2026-11-30" / "index.html").exists()   # its page still works


def test_draft_pages_drop_the_reviewed_before_sending_line(tmp_path):
    from donorbrief import archive
    folder = tmp_path / "previews" / "2026-11-02"
    folder.mkdir(parents=True)
    (folder / "email.html").write_text("<html><head></head><body>AI-drafted from public sources and reviewed by "
                                       "Institute on Generosity staff before sending.</body></html>")
    archive.build_previews(tmp_path / "previews", tmp_path / "site")
    page = (tmp_path / "site" / "preview" / "2026-11-02" / "index.html").read_text()
    assert "reviewed by" not in page and "Written with AI" in page
