"""The app's microblog screens (a part's): the site's views, a post card,
writing. Mixed into `app.CoulombApp`."""

from __future__ import annotations

import asyncio

import toga
from toga.style import Pack

from microblog import render

from . import theme
from .theme import M, Text, avatar, button, card, col, h2, muted, row, spacer, title
from .ui import FAILED, REACTIONS, WEB, ago


class MicroblogScreens:

    # --- the site's views: Home, your site, a post, tags --------------------------------
    #
    # The same views the static site is rendered from (`App.view`): your site
    # is index.html and its pages, a post is post/<id>.html with its thread,
    # tags are tags.html and tag/<t>.html; Home is the private timeline.

    def view_home(self):
        self.page_box = col()
        self.sync_detail = muted("" if not self.last_status or self.last_status["published"]
                                 else self.last_status["summary"], margin_bottom=4)
        self.route = ["home"]
        self.drafts_box = col()
        self.notes_button = button("Notifications", lambda w: self.open_route(["notifications"]), "quiet")
        asyncio.ensure_future(self._home_loaded())
        asyncio.ensure_future(self._drafts_loaded())
        return col(self.composer(), self.drafts_box, self.sync_detail,
                   row(h2("Timeline"), spacer(), self.notes_button,
                       button("Circles", lambda w: self.open_route(["circles"]), "quiet"),
                       button("Bookmarks", lambda w: self.open_route(["bookmarks"]), "quiet"),
                       button("Refresh", self.on_sync, "quiet"), align_items="center", margin_top=4, margin_bottom=4),
                   self.page_box)

    def view_site(self):
        self.page_box = col()
        self.route = ["feed"]
        asyncio.ensure_future(self.refresh_page())
        return self.page_box

    def open_route(self, route: list, push: bool = True):
        """A page of the site (a post, tags, a tag, an older feed page)."""
        if push:
            self.history.append(self.route)
        self.route = list(route)
        self.page_box = col()
        tab = "home" if route[0] == "post" and self.history and self.history[-1][0] == "home" else "site"
        if route[0] in ("circle", "circle-members"):
            self.space = route[1]
        if self.space is not None:
            tab = "circle-members" if route[0] == "circle-members" else "circle-feed"
        back = row(button("← Back", lambda w: self.go_back(), "quiet"), margin_bottom=6)
        self.show(col(self.header(), self.nav(tab), back, self.page_box), "page")
        asyncio.ensure_future(self.refresh_page())

    def go_back(self):
        prev = self.history.pop() if self.history else ["home"]
        if prev == ["home"]:
            self.go("home")
        elif prev == ["feed"]:
            self.go("site")
        else:
            self.open_route(prev, push=False)

    async def _home_loaded(self):
        await self._refresh_spaces()
        st = await self.run("Loading", "status", self.pid)
        if st is not FAILED:
            self.show_sync(st)
        n = await self.run("Loading", "unseen", self.pid)
        if n is not FAILED and n:
            self.notes_button.text = f"Notifications {n}"
        await self.refresh_page()

    async def refresh_timeline(self):  # (older name)
        await self.refresh_page()

    async def refresh_page(self):
        route = self.route
        if route[0] == "circles":
            return await self._circles_page()
        if route[0] == "circle-members":
            return await self._members_page(route[1])
        same = bool(getattr(self, "page", None)) and self.page.get("route") == route
        v = await self.run("Loading", "view", self.pid, route)
        if v is FAILED or route is not self.route:
            return
        compose = getattr(self, "compose", None)
        carry = compose.value if same and route[0] == "post" and compose is not None else ""
        self.page, self.page_stale = v, False
        self.editing.clear()
        box = self.page_box
        box.clear()
        kind = route[0]
        if kind == "feed":
            box.add(self.site_header(v["profile"]))
        if kind == "circle":
            box.add(self.composer(circle=route[1]))
        elif v["heading"]:
            box.add(title(v["heading"]))
        if kind == "post":
            for c in v["ancestors"]:
                box.add(self.card_widget(c))
            box.add(self.card_widget(v["focus"], focus=True))
            if v["focus"].get("state") == "ok":
                box.add(self.composer(reply_to=v["focus"]))
                self.compose.value = carry  # (what you were writing stays through a redraw)
            if v["tree"]:
                box.add(h2(f"Replies ({render.tree_size(v['tree'])})"))
            self.add_tree(box, v["tree"], 0)
            if v.get("more"):
                box.add(h2("From others"))
                for c in v["more"]:
                    box.add(self.card_widget(c))
        elif kind == "notifications":
            for x in v["notes"]:
                what = render.NOTE[x["kind"]] + (f" {x['key']}" if x["key"] else "")
                box.add(muted(f"{x['name']} {what} · {ago(x['created'])}", margin_top=6))
                if x["card"] is not None:
                    box.add(self.card_widget(x["card"], nested=x["kind"] not in ("reply", "quote", "mention")))
            if not v["notes"]:
                box.add(muted("Nothing yet.", margin_top=M))
        elif kind == "tags":
            for t, n in v["tags"]:
                box.add(row(button(f"#{t}", lambda w, t=t: self.open_route(["tag", t]), "quiet"),
                            muted(f"{n} post{'' if n == 1 else 's'}"), align_items="center"))
            if not v["tags"]:
                box.add(muted("No tags yet: write #something in a post."))
        else:
            for c in v["cards"]:
                box.add(self.card_widget(c))
            if not v["cards"]:
                box.add(muted("No posts yet. Write your first one above, or follow someone under People."
                              if kind == "home" else "No posts yet.", margin_top=M))
        if v["newer"] or v["older"]:
            box.add(row(button("← Newer", lambda w: self.open_route(v["newer"]), "quiet") if v["newer"] else None,
                        spacer(),
                        button("Older →", lambda w: self.open_route(v["older"]), "quiet") if v["older"] else None,
                        margin_top=M))

    # --- a post card ----------------------------------------------------------------------

    def card_widget(self, c: dict, nested: bool = False, focus: bool = False):
        if c.get("state") != "ok":
            what = "deleted" if c.get("state") == "deleted" else "not available here"
            return card(Text(f"Post {what}", "c-gone"), margin_bottom=8)
        if c["kind"] == "repost":
            inner = self.card_widget(c["target"], nested) if c.get("target") else None
            return col(Text(f"↻ {c['name']} reposted", "c-repost-note", style=Pack(color=theme.MUTED,
                                                                                   margin_bottom=2)), inner)
        mod = c.get("moderation")
        why = ", ".join(dict.fromkeys(lb["value"] for lb in c.get("labels") or [] if lb["action"] == mod))
        if mod == "hide":
            return card(Text(f"Hidden: {why}", "c-gone"), margin_bottom=8)
        pic = col()
        if c.get("avatar"):
            asyncio.ensure_future(self.load_picture(pic, c["avatar"], "", avatar_size=40))
        else:
            pic.add(avatar(c["name"]))
        meta = row(Text(c["name"], style=Pack(font_weight="bold")),
                   muted(f"· {ago(c['created'])}" + (" · edited" if c.get("edited") else ""), margin_left=5),
                   button(f"🔒 {c['circle']['name']}", lambda w: self.open_route(["circle", c["circle"]["id"]]),
                          "quiet") if c.get("circle") else None,
                   margin_bottom=2)
        body = col(meta, flex=1)
        outer = body
        if mod == "warn":  # (the post behind a tap)
            body = col()
            outer.add(self._reveal(f"Warning: {why}", body))
        if c.get("reply_to"):
            body.add(row(muted("replying to"), button(c.get("reply_name") or "a post",
                                                      lambda w: self.open_route(["post", c["reply_to"]]), "quiet"),
                         align_items="center"))
        if c.get("text"):
            body.add(Text(c["text"], "c-post-text", style=Pack(font_size=15 if focus else 14)))
        media = body
        if mod == "blur" and c.get("embeds"):
            media = col()
            body.add(self._reveal(f"Media: {why}", media))
        for e in c.get("embeds") or []:
            holder = col()
            media.add(holder)
            if e["held"]:
                asyncio.ensure_future(self.load_picture(holder, e["id"], e["alt"]))
            else:
                holder.add(muted("[image not on this device]"))
            if e["alt"]:
                media.add(muted(e["alt"]))
        if c.get("quote") and not nested:
            q = self.card_widget(c["quote"], nested=True)
            theme.add_class(q, "c-quote")
            body.add(q)
        if c["mine"] and c.get("tags"):
            body.add(row(*[button(f"#{t}", lambda w, t=t: self.open_route(["tag", t]), "quiet")
                           for t in c["tags"]]))
        if not nested:
            outer.add(self.card_actions(c))
        box = row(pic, outer)
        return box if nested else card(box, margin_bottom=8)

    def _reveal(self, label: str, inner):
        """`inner` behind a button (a label's warn or blur)."""
        holder = col()

        def show(w):
            holder.clear()
            holder.add(inner)
        holder.add(button(f"{label} · Show", show, "quiet"))
        return holder

    def card_actions(self, c: dict):
        n = c.get("counts") or {}
        acts = row(margin_top=4)
        theme.add_class(acts, "c-actions")
        sealed = bool(c.get("circle"))  # (a circle's post stays in the circle: no reposts or bookmarks)
        acts.add(*filter(None, (
            button(f"Reply {n.get('reply') or ''}".strip(), lambda w: self.open_route(["post", c["id"]]), "quiet"),
            None if sealed else button(("Reposted " if c.get("reposted") else "Repost ") + str(n.get("repost") or ""),
                                       self._toggle("repost", c["id"], not c.get("reposted")), "quiet"),
            button("React", lambda w: self.editing.add(c["id"]) or self._pick_reaction(
                acts, lambda k: self._post_react(c["id"], k, True), self.refresh_page), "quiet"),
            button("Quote", lambda w: self.quote_post(c), "quiet"),
            None if sealed else button("Bookmarked" if c.get("bookmarked") else "Bookmark",
                                       self._toggle("bookmark", c["id"], not c.get("bookmarked"), publish=False),
                                       "quiet"),
        )))
        if c["mine"]:
            acts.add(spacer(), button("Edit", lambda w: self._edit_post(acts, c), "quiet"),
                     button("Delete", lambda w: self._delete_confirm(acts, c), "quiet"))
        else:
            if c.get("reportable") or c.get("labelable"):
                acts.add(spacer())
            if c.get("reportable"):
                acts.add(button("Report", lambda w: self._report(acts, c), "quiet"))
            if c.get("labelable"):
                acts.add(button("Label", lambda w: asyncio.ensure_future(self._label_post(acts, c)), "quiet"))
        mine = set(c.get("my_reactions") or [])
        reacts = [button(f"{k} {v}" + (" ✓" if k in mine else ""),
                         lambda w, k=k: asyncio.ensure_future(self._post_react(c["id"], k, k not in mine)), "quiet")
                  for k, v in (n.get("react") or {}).items()]
        return col(row(*reacts), acts) if reacts else acts

    async def _label_post(self, box, c: dict):
        """Swap the card's actions for my labels on it: withdraw one, add one."""
        self.editing.add(c["id"])
        mine = await self.run("Loading", "my_labels", self.pid, c["id"])
        value = toga.TextInput(placeholder="Label, e.g. spam or !warn", style=Pack(flex=1))

        async def apply(v, on):
            if v and await self.run("Labeling", "label", self.pid, c["id"], v, on) is not FAILED:
                self.set_status("Labeled." if on else "Withdrawn.", "ok")
                self.publish_soon()
                await self.refresh_page()
        box.clear()
        for v in [] if mine is FAILED else mine:
            box.add(button(f"{v} ✕", lambda w, v=v: asyncio.ensure_future(apply(v, False)), "quiet"))
        box.add(value, button("Label", lambda w: asyncio.ensure_future(apply(value.value.strip(), True)), "primary"),
                button("Cancel", lambda w: asyncio.ensure_future(self.refresh_page()), "quiet"))

    def _report(self, box, c: dict):
        """Swap the card's actions for a report form (sent to my labelers)."""
        self.editing.add(c["id"])
        reasons = ["spam", "abuse", "sexual", "violence", "illegal", "other"]  # (coulomb.aggregate.REASONS)
        pick = theme.selection(reasons)
        note = toga.TextInput(placeholder="Note", style=Pack(flex=1))

        async def send(w):
            if await self.run("Reporting", "report", self.pid, c["id"], pick.value, note.value.strip() or None) \
                    is not FAILED:
                self.set_status("Reported.", "ok")
                await self.refresh_page()
        box.clear()
        box.add(pick, note, button("Report", send, "primary"),
                button("Cancel", lambda w: asyncio.ensure_future(self.refresh_page()), "quiet"))

    def _pick_reaction(self, box, chosen, cancel):
        """Swap `box`'s content for a row of reactions (async `chosen(key)`;
        async `cancel()` puts things back)."""
        box.clear()
        for k in REACTIONS:
            box.add(button(k, lambda w, k=k: asyncio.ensure_future(chosen(k)), "quiet"))
        box.add(button("All emoji…", lambda w: self._emoji_picker(box, chosen, cancel), "quiet"),
                button("Cancel", lambda w: asyncio.ensure_future(cancel()), "quiet"))

    def _emoji_picker(self, box, chosen, cancel):
        """Every emoji (for computers without a picker of their own), by
        group, in a skin tone. One bar: what's typed narrows the emoji as you
        type; Enter (or React) reacts with the text itself."""
        from microblog import emoji

        box.clear()
        grid = col()
        search = toga.TextInput(placeholder="Search emoji", style=Pack(flex=1))
        group_names = [f"{g['icon']} {g['label']}" for g in emoji.GROUPS]
        tone_names = [emoji.with_tone("✋", i) for i in range(len(emoji.TONES))]
        groups = theme.selection(group_names)
        tones = theme.selection(tone_names)

        def pick(k):
            asyncio.ensure_future(chosen(k))

        def react_text(*_):
            if (search.value or "").strip():
                pick(search.value)

        def show(*_):
            q = (search.value or "").strip()
            g = emoji.GROUPS[group_names.index(groups.value)] if groups.value in group_names else emoji.GROUPS[0]
            tone = tone_names.index(tones.value) if tones.value in tone_names else 0
            keys = [emoji.with_tone(e, tone, t) for e, _n, t in (emoji.search(q) if q else g["items"])]
            grid.clear()
            for i in range(0, len(keys), 8):
                grid.add(row(*[button(k, lambda w, k=k: pick(k), "quiet") for k in keys[i:i + 8]]))
            if not keys:
                grid.add(muted("No emoji by that name."))

        search.on_change = groups.on_change = tones.on_change = show
        search.on_confirm = react_text
        box.add(col(row(search, button("React", react_text, "quiet"),
                        button("Cancel", lambda w: asyncio.ensure_future(cancel()), "quiet"), align_items="center"),
                    row(groups, tones, align_items="center"), grid, flex=1))
        show()

    async def _post_react(self, eid, key, on):
        if await self.act("Saving", "react", self.pid, eid, key, on) is not FAILED:
            await self.refresh_page()

    def _edit_post(self, acts, c):
        acts.clear()
        self.editing.add(c["id"])
        area = theme.text_area(3)
        area.value = c.get("text") or ""

        async def save(w):
            if await self.act("Saving", "edit_post", self.pid, c["id"], area.value) is not FAILED:
                await self.refresh_page()

        acts.add(col(area, row(spacer(), button("Cancel", lambda w: asyncio.ensure_future(self.refresh_page()),
                                                "quiet"),
                               button("Save", save, "primary"), margin_top=4), flex=1))

    def _toggle(self, method, eid, on, publish=True):
        async def act(widget):  # (a bookmark is sealed: it syncs to your devices, unreadable to others)
            if await self.act("Saving", method, self.pid, eid, on) is not FAILED:
                await self.refresh_page()
        return act

    def _delete_confirm(self, acts, c):
        async def really(widget):
            if await self.act("Deleting", "delete", self.pid, c["id"]) is not FAILED:
                if self.route[0] == "post" and self.route[1] == c["id"]:
                    return self.go_back()
                await self.refresh_page()

        self.confirm(acts, "Delete", really,
                     lambda w: (acts.clear(), [acts.add(x) for x in self.card_actions(c).children]),
                     Text("Delete this post everywhere it's published?", style=Pack(margin_right=M)))

    async def load_picture(self, holder, oid: str, alt: str, avatar_size: int | None = None):
        data = self.blobs.get(oid)
        if data is None:
            try:
                b64 = await self.call("blob", self.pid, oid)
            except Exception:  # noqa: BLE001 -- an image that can't be read just isn't shown
                b64 = None
            if b64 is None:
                return
            import base64

            data = self.blobs[oid] = base64.b64decode(b64)
        w = theme.picture(data, alt, avatar_size=avatar_size, on_zoom=None if avatar_size else self.zoom)
        if w is not None:
            holder.add(w)

    def zoom(self, data: bytes, alt: str):
        """An image filling the window; a tap (or Close) goes back."""
        try:
            image = toga.Image(src=data)
        except Exception:  # noqa: BLE001
            return
        ww, wh = self.main_window.size
        w, h = image.size
        scale = min((ww - 24) / w, (wh - 90) / h) if w and h else 1.0
        size = (max(1, int(w * scale)), max(1, int(h * scale)))
        back = lambda *a: setattr(self.main_window, "content", self.scroller)
        pic = theme.tappable(image, size, back) or toga.ImageView(image, style=Pack(width=size[0], height=size[1]))
        view = col(row(button("Close", back, "quiet")), pic, margin=12)
        if alt:
            view.add(muted(alt))
        self.main_window.content = view

    # --- writing ----------------------------------------------------------------------------

    def composer(self, reply_to: dict | None = None, circle: str | None = None):
        """Write a post (or a reply to `reply_to`), with images and a quote.
        `circle`: posts go to that circle; else a new post's audience is chosen."""
        ctx = {"reply_to": reply_to, "quote": self.pending_quote if reply_to is None else None, "images": [],
               "circle": circle}
        self.compose_ctx = ctx
        self.compose = theme.text_area(3, placeholder="Write a reply" if reply_to else "What's happening?")
        self.attach_box = col()
        self.post_btn = button("Reply" if reply_to else "Post", self.on_post, "primary")
        quote_box = None
        if ctx["quote"]:
            q = self.card_widget(ctx["quote"], nested=True)
            theme.add_class(q, "c-quote")
            quote_box = col(row(muted("Quoting"), spacer(), button("Remove", self._unquote, "quiet"),
                                align_items="center"), q)
            self.quote_box = quote_box
        ctx["draft"] = None
        self.attach_to = (ctx["images"], self.attach_box)
        return card(self.compose, quote_box, self.attach_box,
                    row(button("Add images", lambda w: self._attach(w, ctx["images"], self.attach_box), "quiet"), spacer(),
                        None if circle else button("Save draft", self.on_save_draft, "quiet"), self.post_btn,
                        margin_top=M, align_items="center"))

    async def on_save_draft(self, widget):
        ctx = self.compose_ctx
        if not self.compose.value.strip():
            return
        d = await self.act("Saving", "save_draft", self.pid, self.compose.value,
                           ctx["reply_to"]["id"] if ctx["reply_to"] else None,
                           ctx["quote"]["id"] if ctx["quote"] else None, ctx.get("draft"))
        if d is not FAILED:
            ctx["draft"] = d
            self.set_status("Draft saved.", "ok")
            await self._drafts_loaded()

    async def _drafts_loaded(self):
        box = getattr(self, "drafts_box", None)
        if box is None:
            return
        ds = await self.run("Loading", "drafts", self.pid)
        box.clear()
        for d in [] if ds is FAILED else ds:
            box.add(row(Text(d["text"][:80].replace("\n", " "), flex=1),
                        button("Edit", lambda w, d=d: self._edit_draft(d), "quiet"),
                        button("Delete", lambda w, d=d: asyncio.ensure_future(self._delete_draft(d)), "quiet"),
                        align_items="center", margin_bottom=4))

    def _edit_draft(self, d: dict):
        self.compose.value = d["text"]
        self.compose_ctx["draft"] = d["id"]

    async def _delete_draft(self, d: dict):
        if await self.act("Deleting", "delete_draft", self.pid, d["id"]) is not FAILED:
            await self._drafts_loaded()

    def _unquote(self, widget):
        self.pending_quote = self.compose_ctx["quote"] = None
        self.quote_box.clear()

    def quote_post(self, c: dict):
        self.pending_quote = c
        self.go("home")

    def _attach(self, widget, images: list, box):
        """Add images to a post's or a message's (`images`, shown in `box`)."""
        self.attach_to = (images, box)
        self.on_add_images(widget)

    def on_add_images(self, widget):  # not async: a browser's file input needs the click's gesture
        if WEB:
            theme.pick_images(self._add_images)
        else:
            asyncio.ensure_future(self._pick_native_images())

    async def _pick_native_images(self):
        try:
            paths = await self.main_window.dialog(toga.OpenFileDialog(
                "Add images", file_types=["png", "jpg", "jpeg", "gif", "webp"], multiple_select=True))
        except Exception as e:  # noqa: BLE001 -- a backend without file dialogs
            return self.set_status(f"Can't choose files here ({e}).", "err")
        files = []
        for p in paths or []:
            from pathlib import Path

            files.append((Path(p).name, Path(p).read_bytes()))
        self._add_images(files)

    def _add_images(self, files):
        from coulomb.media import IMAGE_MAX, IMAGES_PER_POST, sniff

        imgs = self.attach_to[0]
        for name, data in files:
            if len(imgs) >= IMAGES_PER_POST:
                self.set_status(f"At most {IMAGES_PER_POST} images at a time.", "err")
                break
            if sniff(data) is None or len(data) > IMAGE_MAX:
                self.set_status(f"{name}: only PNG, JPEG, GIF and WebP images up to "
                                f"{IMAGE_MAX // (1024 * 1024)} MB.", "err")
                continue
            imgs.append({"name": name, "data": data, "alt": toga.TextInput(placeholder="Alt text")})
        self._show_attachments()

    def _show_attachments(self):
        imgs, box = self.attach_to
        box.clear()
        for img in imgs:
            def remove(w, img=img, imgs=imgs, box=box):
                imgs.remove(img)
                self.attach_to = (imgs, box)
                self._show_attachments()
            pic = theme.picture(img["data"], "", max_width=160)
            box.add(col(pic, row(img["alt"], button("Remove", remove, "quiet", margin_left=M),
                                 align_items="center", margin_top=4), margin_top=M))

    async def on_post(self, widget):
        import base64

        ctx = self.compose_ctx
        text = self.compose.value
        if not text.strip() and not ctx["images"] and not ctx["quote"]:
            return
        images = [{"data": base64.b64encode(i["data"]).decode(), "alt": i["alt"].value.strip()}
                  for i in ctx["images"]]
        reply = ctx["reply_to"]["id"] if ctx["reply_to"] else None
        quote = ctx["quote"]["id"] if ctx["quote"] else None
        widget.enabled = False
        circle = ctx.get("circle")
        if await self.act("Posting", "post", self.pid, text, reply, quote, images, circle) is not FAILED:
            if ctx.get("draft"):
                await self.run("Saving", "delete_draft", self.pid, ctx["draft"])
                ctx["draft"] = None
                await self._drafts_loaded()
            self.compose.value = ""
            ctx["images"].clear()
            self.attach_box.clear()
            if quote:
                self.pending_quote = None
                self.quote_box.clear()
            theme.set_pill(self.sync_pill, "Publishing…", "warn")
            await self.refresh_page()
        widget.enabled = True

    async def on_sync(self, widget):
        if await self.run("Refreshing", "sync", self.pid) is not FAILED:
            self.publish_soon()  # a sync may write (this device's message keys, a session reset)
            await self.refresh_page()
