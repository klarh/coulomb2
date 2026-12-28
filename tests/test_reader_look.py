"""Reader preferences (layer 1 of C.H.2: this device, over everyone's hints) and presentation
records (layer 2: how a post shows on my pages) from the web app."""

import re

from .test_hosted import Server, _three


def test_reading_and_presenting_from_the_web(tmp_path):
    s = Server(tmp_path, apps=("social", "chat", "gallery"))
    try:
        bs, _ids = _three(s)
        a, b = bs["alice"], bs["bob"]
        acct = s.web.accounts["alice"]

        # reading: long posts whole for me; several pictures a tile each
        _, page = a.get("/app/settings/posts")
        assert "<option value='' selected>As each post says</option>" in page
        a.post("/app/reader-look", collapse="never", back="/app/settings/posts")
        a.post("/app/gallery/reader-look", stack="0", back="/app/settings/gallery")
        assert acct.run(lambda: acct.p.reader_look()) == {"microblog.collapse": "never", "gallery.stack": False}
        assert "<option value='never' selected>Whole</option>" in a.get("/app/settings/posts")[1]
        assert "<option value='0' selected>A tile for each</option>" in a.get("/app/settings/gallery")[1]
        a.post("/app/reader-look", collapse="", back="/app/settings/posts")
        assert acct.run(lambda: acct.p.reader_look()) == {"gallery.stack": False}  # (the other kept)

        # presenting: bob's post, collapsed on my pages; mine, featured
        b.post("/app/post", text="from bob", back="/app/")
        s.web.sync_all(wait=True)
        home = a.get("/app/")[1]
        pid = re.search(r"/app/post/([^'\"?#]+)['\"][^>]*>[^<]*</a>(?:(?!</article>).)*from bob", home, re.DOTALL)
        pid = pid.group(1) if pid else re.findall(r"id=\"p-([^\"]+)\"", home)[0]
        _, page = a.get("/app/post/" + pid)
        assert "<summary>Display on my site</summary>" in page and "Featured" not in page  # (not mine: no feature)
        a.post("/app/present", id=pid, collapse="always", back="/app/post/" + pid)
        assert acct.run(lambda: acct.p.presentation(pid)) == {"microblog.collapse": "always"}
        assert "<details class=present open>" in a.get("/app/post/" + pid)[1]
        a.post("/app/present", id=pid, collapse="", back="/app/post/" + pid)
        assert acct.run(lambda: acct.p.presentation(pid)) == {}  # (as written again: no record)

        a.post("/app/post", text="mine", back="/app/")
        mine = acct.run(lambda: acct.p.view(["home"])["cards"][0]["id"])
        _, page = a.get("/app/post/" + mine)
        assert "Featured" in page
        a.post("/app/present", id=mine, feature="1", back="/app/post/" + mine)
        assert acct.run(lambda: acct.p.presentation(mine)) == {"feature": True}
    finally:
        s.web.stop()
