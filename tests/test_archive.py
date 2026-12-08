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
    assert drafts[0]["week_of"] == "November 2, 2026"
