# Coulomb

A small, decentralized core for social apps: **authenticated IDs, content, and
verification**, plus the primitives apps need to build **derived views,
indexes, and pagination** on top. Repositories are plain static files, so any
static host (GitHub Pages, S3, a directory) is a complete deployment.

Design: [`coulomb_design_v0_9.md`](coulomb_design_v0_9.md). Python is the
reference implementation; `tests/vectors/v4.json` pins the wire format for
other-language implementations.

```
uv venv && uv pip install -e '.[dev]'     # '.[fast]' for PyNaCl outside development
.venv/bin/python -m pytest
```

## The model in five lines

- An **identity** is the hash of an immutable genesis; its current authority (devices, publishers, locations) verifies in one fetch.
- Each **device** appends signed **commits** carrying `create` / `edit` / `delete` ops. No coordination between devices.
- An **entity** (post, profile, bookmark…) is named by the content hash of its **original record**; edits and deletes keep that ID.
- A **publisher** signs a **checkpoint**: the roots of authenticated trees (`archive` + indexes) and exactly which commits they cover. Every device is a publisher: when you post, *that* device builds the checkpoint and the pages its post affects, and pushes them.
- Others **sync selectively** ("Bob's replies to me") with complete, verified range reads, without replaying history or fetching transitively.

## Layers

| Module | What it gives you |
|---|---|
| `codec`, `crypto`, `ids` | strict canonical CBOR, tagged hashing/signing, IDs, `ckey` ordered tuple keys |
| `identity`, `writer`, `fold` | envelopes, recovery, commits, revocation/forks, the create/edit/delete fold |
| `tree`, `checkpoint` | content-defined authenticated maps (range proofs = visited nodes), signed checkpoints |
| `files`, `store`, `index` | content as files at their published paths (a partial clone); SQLite as a rebuildable index; index rules → maintained indexes with retractions |
| `sync`, `transport`, `layout` | history catch-up, selective proof-carrying sync, verified `lookup`, `audit_source`; static layout; fetchers; dir / git / S3 targets |
| `pack`, `hints` | commit/node/record packs + catalog for few-request transfers; unsigned push hints |
| `derive`, `pages` | incremental view engine: push-marked deps, early cutoff, partitioned output manifests, rule revisions; boundary-key pagination |
| `repo`, `cli` | owner-side workflow: post/edit/delete (applied locally at once), build+sign, publish rounds, follow/sync; device grants and admin certs; shallow devices (`bootstrap` from a checkpoint, on-demand reads), writer inboxes/hints/recovery/retirement |

## Building an app on it

`examples/mini_site.py` is a minimal static site in ~130 lines; `microblog/` is the full Twitter-like app (below). The pieces:

**Records** are CBOR maps with a `type`. Core-recognized fields: `links`
(`[[rel, target], …]`, where target is an object ID, identity ID, URL or tag), `embeds`
(blobs), `nonce`.

```python
repo, recovery_keys = Repo.new("alice-device", ["https://alice.example/"])
post = repo.create({"type": "coulomb.microblog.post@1", "text": "hello"})
reply = repo.create({"type": "coulomb.microblog.post@1", "text": "hi", "links": [["reply", post]]})
repo.edit(post, {"type": "coulomb.microblog.post@1", "text": "hello, edited"})
repo.delete(reply)
repo.build()                         # fold, index, erase, sign checkpoint
repo.publish(DirTarget("public/"))   # only changed files are written
```

With several devices, publish in **rounds** instead (design C.D): pull the
other devices' commits, merge the live head, build, render, push, and confirm
that the live head is ours and covers every device's commits, retrying with
backoff if another device pushed in between. Parallel pushes always converge,
with or without compare-and-swap on the host:

```python
target = DirTarget("public/")
repo.sync_publish(round_fetcher(target, repo.authority.locations), target, render=lambda r: app.render())
```

**Indexes.** Every repo maintains `archive`, `time` (`type, created, entity`)
and `links` (`rel, target…, created, entity`). These cover feeds, replies,
threads, mentions, tags and URL discussions. Apps can add their own:

```python
@index_rule("by-lang")
def by_lang(e):                      # must be pure; key must end with the entity id
    if e.live and e.record.get("lang"):
        yield ckey(e.record["lang"], e.created, *split_oid(e.id)), None
store.add_rule(by_lang)              # re-emits for existing entities
```

**Selective sync** subscribes to index prefixes on someone else's repository:

```python
repo.follow(bob_id, ["https://bob.example/"], [Selection("links", links_prefix("reply", repo.iid))])
repo.sync(HttpFetcher())             # verified; fetches only matching entries and payloads
```

**Derived views** are pure rules. Every read through `ctx` is recorded, so
changes invalidate only what depends on them, including queries that were
empty before:

```python
eng = Engine(store)

@eng.rule("thread@1")
def thread(ctx, post_id):
    replies = ctx.range("links", *prefix_range(links_prefix("reply", post_id)))
    return render(ctx.entity(post_id), [ctx.entity(entity_of_key(k)) for k, _ in replies])

files = eng.outputs("site@1")        # {path: bytes}
publish_files(store, target, files)  # strict no-op: unchanged pages are not rewritten
```

**Pagination** uses `pages.paginate(keys, target)`. Boundaries are
content-defined, so inserting an old item changes only its own page (or the
run of pages it sits in), and pages keep stable names.

**Unresolved references**: `lookup(store, object_id, fetcher, locations)`
returns `live` / `deleted` / `unavailable` / `absent` / `not_covered`, verified
against the owner's current checkpoint, without importing anything.

## CLI

```
coulomb -C alice init --location https://alice.example/
coulomb -C alice post "hello"            # prints the post's c1o… id
coulomb -C alice publish ./public        # a publish round (--simple: mirror only, one device)
coulomb -C alice follow c1i… https://bob.example/      # replies-to-me (or --all)
coulomb -C alice sync && coulomb -C alice ls
coulomb -C phone join c1i… https://alice.example/      # prints a device request
coulomb -C alice device-grant <request> [--admin]      # writer + publisher (+ admin cert); then publish
coulomb -C phone refresh && coulomb -C phone bootstrap # granted; start from the checkpoint
coulomb -C phone admin-install <cert>                  # the phone may now grant devices itself
coulomb -C alice admin-revoke <device key>             # sticky for every reader who saw it
coulomb -C tab join c1i… https://alice.example/ --inbox https://tab-inbox.example/
coulomb -C alice device-grant <request> --types 'coulomb.microblog.*'   # scoped writer, not a publisher
coulomb -C phone bootstrap --recent-days 7             # shallow: start from the checkpoint, no history
coulomb -C ci bootstrap --full                         # a builder without history
coulomb -C phone recover-writer                        # after losing local state (never forks)
coulomb -C alice publish ./pages --git --push          # or: publish --s3 https://endpoint/bucket
coulomb -C alice publish --github alice/alice.github.io@main   # GitHub API; token in COULOMB_GITHUB_TOKEN
coulomb -C alice lookup c1o… https://bob.example/      # five-way verified lookup
coulomb -C alice audit c1i… https://bob.example/       # replay history, check signed roots
coulomb -C alice gc
coulomb -C alice devices                               # this identity's devices (writer ids)
coulomb -C alice revoke-device <wid>                   # a lost device: writer, publisher, admin key
coulomb -C alice init --location https://a.example/ --recovery 3 --threshold 2 \
    --recovery-location https://a.example/ --recovery-location https://alice.github.io/   # a recovery policy
coulomb -C new take-over alice/recovery-0.key          # recovery: this device becomes the controller;
                                                       # the keys used are spent, new ones are written
coulomb -C old seal                                    # encrypt plaintext keys of an older device dir
```

Device keys are sealed under a passphrase: `init` and `join` ask for one on the terminal
(or read `COULOMB_PASSPHRASE`), and every later command asks for it again. The salt and work
factor are kept in `keys.kdf` (PBKDF2-SHA256), never the passphrase. `--plaintext` skips the
sealing, for development only. Recovery key files are written with mode 0600; move them
offline.

## Scripts and bots

`coulomb-app` calls whatever the app's pages can (design C.L.9):

```
coulomb-app methods [--needs post]                     # name, what it needs, summary
coulomb-app help post
coulomb-app call post 'text=hello from cron'           # prints JSON; publishes the change
coulomb-app call timeline n:=5                         # name:=json for numbers, lists, true
coulomb-app call edit_post eid=c1o… text@=draft.txt    # name@=FILE (or -: stdin) for long or secret text
coulomb-app call --allow read,read-private timeline    # what this run may call; secrets only with --allow all
```

It uses the device in `$XDG_DATA_HOME/coulomb` (`--dir`, `COULOMB_HOME`). Unlocking uses the OS
keyring. Without one, the passphrase comes from `--passphrase-file` or `COULOMB_PASSPHRASE_FILE`
(mode 600), from systemd's `LoadCredential=coulomb-passphrase`, or from a prompt.

A bot with an account of its own is just another identity (`coulomb-app call --allow all
create_from_invite name=Newsbot invite@=invite.txt`). One that acts for you joins as one of your
devices, and on Settings → Devices you can choose that it may only post, only message, or both:

```
coulomb-app join - --wait 600 < code.txt      # then approve it on the Devices page
coulomb-app call post 'text=…'
```

A limited device can't delete or change anything else of yours. Its posts appear on your site
when one of your other devices next syncs.

## Moving to a new version

A version that can't read an older one's data (a change to how content is signed,
addressed or encrypted) doesn't convert it. Each account moves instead (design C.B.1):

```
coulomb-app export alice.archive          # on the old version; asks for a passphrase for the file
coulomb-app import alice.archive          # as a new identity on the new version
```

On a server, it's Settings → Move: download, then sign up on the new server and import.
Settings → Move also renames an account (its old name keeps working), or moves it to
another server as the same identity: download its file, then use "Moving here?" on the
new server's sign-in page with the old password. A shallow move downloads only the
account's file, and the new server copies the site's images and pages from the old one. A
deep move also downloads the site's files, in parts of up to 24 MB, for when the old server
is going away: give "Moving here?" all of them, in any order.

Moving a whole server is a backup and a restore (stop the server first; the file holds
its key, so keep it like the server's disk). A newer version restores an older one's
backup, and each account moves to the new version when its owner next signs in:

```
coulomb-serve backup server.tar.gz --dev DIR
coulomb-serve backup server.tar.gz --config FILE --live   # (while it runs)
coulomb-serve backup server.tar.gz --config FILE --deep   # (with the bucket's files)
coulomb-serve restore server.tar.gz --dev NEWDIR
coulomb-serve --dev NEWDIR --archive-opener 'uvx --from coulomb==0.9 coulomb-app'
                                    # (only if the new version can't read the old accounts)
coulomb-serve export-archives archives/ --dev DIR   # (one NAME.account file per account)
```

With `--live` the server keeps running: each account's writes wait a moment while its
index is copied, and the backup is what a crash at that moment would have left. The store
is copied a moment before the accounts: after a live backup is restored, each account's
first sync sends its site what it published in that moment, and nothing else.

With `--sites-s3`, a backup holds the store and the accounts but not the bucket (shallow):
enough when the bucket keeps its own copies. `--deep` adds every site's files from the
bucket; restored, they go to the bucket the new server's config names, or into its store
when it has none. Without a bucket the sites are in the store, and every backup has them.
An account's file (Settings → Move, `export-archives`) always has everything, whatever is
left on its site.

Replies, likes and follows that point at people who haven't moved yet are linked once
they do. Encryption changes that can run side by side don't need this: each conversation
keeps its suite, and old suites keep opening.

## The web app

`coulomb_app/` is the front end: HTML pages (`hosted.py`, `web_social.py`, `web_chat.py`)
with a small script (`app.js`) that makes them feel like an app. They run two ways:

- **On a Coulomb server** (`coulomb-serve`, under `/app/`), for accounts it hosts.
- **With no server** (design C.L.8): `scripts/build.py web [BASE]` writes a folder of static
  files (dist/web/) to put on any static host, GitHub Pages included. A worker in the
  browser runs Pyodide and the same Python, holds every key behind a passphrase, keeps the
  device in IndexedDB, and publishes the site itself: to a GitHub repository through the
  GitHub API (`GitHubTarget`, which sends CORS headers, so no `git` binary is needed), or to
  a Coulomb host from an invite. `static.js` answers the page's requests through the worker
  as a server would, so the pages are the same in both.

  **Getting one.** Download the app's zip: a release's `coulomb-app.zip`, or `/static-app/` on a
  Coulomb server that offers it (`coulomb-serve --web-static-app`). Then, on GitHub:
  1. Make a public repository with a README. Its name is your site's address:
     `https://you.github.io/NAME/` (or name it `you.github.io`: `https://you.github.io/`).
  2. *Add file → Upload files*: the files in the zip, unzipped (GitHub doesn't unpack a zip).
     Its *Settings → Pages*: deploy from a branch, `main`, root.
  3. A fine-grained token for only that repository, with **Contents: read and write**.
  4. Open your site's address. Start: your name, the token, a passphrase (the repository and
     site address are filled in).

  At Start the app moves itself into the repository's `app/`, and your site is published in
  its place, at the root; from then on the app is your site's address with `app/` on the end
  (unlock it there once more). Nothing on the site links to it, and it says whose it is, with
  a link to make your own. A newer zip's files uploaded to the root again (over your site) are put right
  when you next open your site's address and unlock it: the app moves back to `app/`, newer, and
  your site's own files are put back. The token stays in
  your copy (in this browser, behind your passphrase). With a token that can also make
  repositories, `GITHUB_TOKEN=… python -m coulomb_app.static_build - --deploy you/NAME` does
  steps 1 and 2.

  **Updating it.** Each copy's `version.json` says its version and where it's updated from (where
  its zip came from). Settings → Publishing → *This app* checks there and, when you choose, writes
  the newer files to your repository's `app/` with your site's token. What runs is then that
  source's code, as it was when you updated.

  **Releasing it** (this repository): a tag `release/` + the minutes since 1970 in hex (they
  sort in order):

      git tag release/$(printf %x $(( $(date +%s) / 60 ))) && git push origin --tags

  The `static app` workflow makes the release with its zip and puts the guide and the
  update files on this repository's Pages. Once: *Settings → Pages*, source GitHub Actions; and
  *Settings → Environments → github-pages*, allow tags `release/*` to deploy.

**Installing it.** On a server the front end is an installable app (`pwa.py`): a manifest,
icons drawn in code, and a service worker (`sw.js`) on every server. The worker keeps only
files whose URL carries their content's hash, plus an offline page. Pages are never cached,
because they hold an account's posts and messages. On iOS, installing it to the Home Screen
is what lets Web Push work. Installing needs the server at an https:// address (or
localhost); over plain http, browsers neither install it nor run its service worker.
The manifest is fetched with cookies (`crossorigin=use-credentials`), so a sign-in gate in
front of the server, such as Cloudflare Access, lets it through. If the gate still blocks the
app's public files, let `/app/manifest.webmanifest`, `/app/icon-*.png`, `/app/sw.js` and
`/app/offline` through without signing in: they hold nothing private.

**Sharing to it.** Installed on Android (Chrome, Edge), the app is in the system's share sheet
(the manifest's `share_target`). What's shared goes to `/app/share`, which opens the page of
the link it carries with the rest of its text in the post box, after signing in if need be.
Apps put the link in different places, so it's `url` if that's a link, else the first link in
`text`. An app installed before this picks it up when the browser next refreshes the manifest,
or at once if it's installed again. iOS has no share targets for web apps; `/app/share?url=…`
works from a Shortcut or a bookmarklet.

**Home's order.** Home is newest first unless a preset above it says otherwise (Best of,
Close circle, Long reads, Quiet voices), or Settings › Posts gives each axis its own weight
from −1 to 1 (`microblog/rank.py`, design C.RK). Everyone has the same presets, chosen
separately; the ones about the reader (Close circle) are about whoever is signed in.
Both feeds page back in time ("older →") and return to their newest ("← newest"). Pages are still cut by time: only the posts
within a page are reordered, by weights times percentiles against the newest posts held.
Engagement is compared with posts of the same age and settles at its first week. The choice is
this device's. A writer can also give their site weights (Settings › Posts › Top, public in
its SITE record): it then has Top pages for each month and year, and publishes the raw values
behind them (`rank/YYYY-MM.json`) and the day's reference (`rank/table.json`).
A reader can reorder a Top page by their own weights ("Your order", kept in their browser).

**Notifications.** Settings → App turns them on for the browser in use (`web_notify.py`).
The browser subscribes with the server's VAPID key. After a sync, if the account has more
unread chats or new notifications than at the last one, the server sends each of its browsers
an empty push. The service worker then asks the server what came (`/app/notify/what`) and
shows that, unless an app page is in view. The server syncs an account only while someone is
signed in to it (it keeps the account's key in memory, never on disk), so after a restart
notifications resume once someone opens the app. An account with no page open for 15 minutes is
closed, and opened for a moment when something arrives for it, or every 30 minutes, to sync.
Memory and open files follow the accounts in use, not everyone signed in. Where the browser
runs the account's device, that device's own subscription does this instead.

Each device is a writer and a publisher. Nothing native is required: without PyNaCl,
signing uses `cryptography` or pure Python.

**Signatures** (`coulomb.crypto`, `coulomb.suites.SIGN_PRESETS`). An identity's keys are Ed25519,
or Ed25519 paired with ML-DSA-65 (FIPS 204), where a forgery needs both broken. Each hybrid key
carries the kinds of record it may still sign with Ed25519 alone, so a reader needs nothing but
the key to know which signature to require. Identity records (genesis, authority, admin certs,
recovery, device keys) always take the hybrid. New identities default to `standard`: the hybrid
also for checkpoints, which name every writer's head commit, so they vouch for the commits before
them, and Ed25519 for what's signed per post or message (adding almost nothing per post).
`all` puts the hybrid on everything (about 3.3 KB more per commit and per group message);
`classic` is Ed25519 alone. `coulomb init --signing` chooses; `coulomb signing PRESET
recovery-*.key` moves an existing identity (new keys, through a recovery event: the recovery
chain fixes the controller). Devices that join make keys of the identity's kind; ones already
added keep theirs until they're added again. A server's key keeps its kind in `service.key`
(`coulomb-serve --signing`, used when the key is made); a key from before is Ed25519.

**Images.** Posts take up to four images, and the profile (`coulomb/profiles.py`, shared by every
part: the site, chat, the header) takes a picture. They're stored as
the identity's own blobs: content-addressed files in its repository, published to its own
destinations with everything else. No separate media host is involved. Before an image is stored,
`microblog/media.py` recognises it by its bytes (PNG, JPEG, GIF or WebP, up to 8 MB; never
SVG, which can carry script) and strips metadata. Phone photos carry EXIF with the GPS
position and the camera's serial number. JPEGs keep only the orientation, PNGs lose text and
time chunks, and WebP and GIF lose EXIF, XMP and comments. Pixels are never re-encoded, so
it runs everywhere, Pyodide included.
In the compose forms (posts and messages), chosen images show as thumbnails, each with its
own alt text, its size as it will be sent, and a button to take it out. Images can also be
pasted or dropped. A row of sizes above them (Original, Large, Medium, Small: at most 2560,
1600 or 1024 pixels across) sets how big they go; the browser remembers the choice, and
changing it redraws those already chosen. Larger ones are drawn smaller in the browser, as
JPEG, or WebP for PNG and WebP so transparency is kept where the browser can write WebP.
At Original only one over 8 MB is made smaller. GIFs are always sent as they are.

**Devices and recovery.** Devices lists the identity's devices from its authority. Each
writer grant now records its device key (`device`), so **Revoke** ends a lost device's
writer, drops its publisher grant and revokes its key as an admin, in one authority
revision. Revoking first pulls what that device published, so its writer ends after its
last published post: nothing it published is lost, and nothing later is accepted. A
publish round overwrites a live head that a revoked device signed instead of merging it.
The revoked device reports "Device revoked" and stops retrying.

The device an identity was created on holds its controller key, which can sign anything
about the identity. If it's lost or stolen, the recovery key (shown once at creation)
makes another device the controller (`Repo.take_over`). This is one new controller
generation in which that device is the only admin and publisher. Every other writer ends at
what it published, and old admin certs are void. It can happen on a device that already
has the identity (Settings → Devices → "Lost the device you started on?") or on a new device when every
device is lost (setup → "Recover with my recovery key"). The new device then starts from the
published checkpoint.

**Local first.** **Post** commits on the device and returns at once. In a browser
that means IndexedDB, so the post is in the timeline even offline. A background
flusher then publishes it: it renders the pages the post affects and pushes them.
When a destination is unreachable it retries with backoff (5 s up to 5 min). What's still pending
is each destination's journal backlog (one cursor per target in the store), so it
survives restarts without a separate outbox.

**Destinations.** An identity publishes to any number of destinations (GitHub, S3,
or a folder natively; `coulomb_app/destinations.py`):
- **The home** is the host that serves the site address. Publish rounds run against
  it: pull the other devices, merge, build, swap the head (compare-and-swap), confirm.
- **Mirrors** get a copy only after a home round is confirmed, so they never see an
  unconfirmed head. A *required* mirror must be caught up before a change counts as
  published. An *optional* one is best effort and retried quietly.

**Destinations.** An identity publishes to any number of destinations (GitHub, S3, a
Coulomb host, or a folder; `coulomb_app/destinations.py`):
- **The home** is the host that serves the site address. Publish rounds run against
  it: pull the other devices, merge, build, swap the head (compare-and-swap), confirm.
- **Mirrors** get a copy only after a home round is confirmed, so they never see an
  unconfirmed head. A *required* mirror must be caught up before a change counts as
  published. An *optional* one is best effort and retried quietly.

A folder destination (`FolderTarget`) claims its folder with `.coulomb-site.json`, refuses
one claimed by another identity, backs up files it replaces to `.coulomb-backup/<time>/`,
and refuses your drive, your home folder and the app's own data. In a browser
(`coulomb_app/webfolder.py`, the File System Access API) the worker publishes into a copy
in IndexedDB and copies each change into the picked folder; the web app doesn't offer
it yet.

**Site addresses.** An identity can have several site addresses (its canonical
locations), and they can change over time. Each destination may name the address it
serves. Under Publish an admin device can list an address, make one primary (shown
first, preferred by readers, used for absolute links), or retire one. Moving to your
own domain:
1. Add a destination that serves the new address, and list it.
2. Make the new address primary, then make its destination the home.
3. Retire the old address. Its destination keeps getting updates, so old links still
   find you and learn the new address.
4. Remove the old destination once readers have caught up.

Readers prefer the addresses in the newest identity they've verified, skip one that
lags, and follow a move found at a retired address. A device that joined from a
checkpoint holds only part of the site, so it can't fill a new destination; add new
destinations on a device that holds everything.

The status line separates "offline" and "conflict" (retried) from "credentials
refused" and "not found" (they wait until you fix the settings). One limit: a mirror
gets what *this* device publishes, so for a multi-device identity, set the mirror up
on every device that posts.

**Secrets at rest.** Each identity's signing keys (`keys.sealed`) and destination secrets
(`secrets.sealed`) are encrypted (`coulomb.vault`) under a device master key: the desktop
keyring natively (`coulomb_app/secrets.py`), and in a browser a key derived from a passphrase
asked on each visit, so only a salt is stored. Where no keystore exists, the key falls back
to a 0600 file with a warning. The command line seals keys too, under a passphrase (see CLI).

The logic is in `coulomb_app/controller.py`, tested headless (`tests/test_app_controller.py`);
the pages are tested through their handlers (`tests/test_hosted.py`,
`tests/test_static_web.py`).

## The microblog app

`microblog/` is a Twitter-like app (posts, replies, quotes, reposts, likes,
follows, tags, profiles, notifications, a static site with Atom) built only on
the public API: `mb -C me init --name … --location …`, then `post`, `follow`,
`sync`, `timeline`, `build`, `publish`. See [`microblog/README.md`](microblog/README.md).

## Chat

`chat/` is messages and groups (one-to-one, groups on circles with no live
service, and MLS groups with a sequencer), over the core's `coulomb.dm`, and
public rooms (`chat/rooms.py`: messages are public records on their authors'
sites; the room's sequencer keeps their order as signed pointers; design C.O). It
is a second projection of the same identity: it keeps no follow graph of its
own (who may message you is who you follow), and is read along with the
microblog (`chat.attach(app)`: each sync reads what messaging needs of everyone
followed, plus group members, privately).

The web front end (`coulomb-serve --web`) is a shell (accounts, sign-in,
devices, follows; `coulomb_app/hosted.py`) with parts: `social`
(`web_social.py`) and `chat` (`web_chat.py`: conversations and groups, MLS when the
server runs a sequencer, else on circles, and rooms) and `gallery` (`web_gallery.py`: its
own picture posts, with comments, reactions and a page each; its own notifications, tags,
circles, search, labels and settings, as the feed has), chosen with `--web-apps` or
`[web] apps` in the config; all three by default, and leaving one out turns it off.

People's sites are shown as the front end's own pages, built from their
verified posts (`/app/people/<id>`, or by name: `/@alice` for a site here,
`/@alice@host` or `/@alice.example` for a checked handle: posts, tags, a tag's posts), never their
published HTML: what a site publishes (scripts, say) never runs here. The
raw files under `/s/` are for readers and stay sandboxed; a browser opening
one of a site's pages there is sent to the matching page of ours.

With `--web-public` (`[web] public = true`), anyone can read what's public
here without signing in: Everyone, articles, people's pages, posts and their
replies, the gallery and the rooms this server lists. These pages are
read-only, a page at a time, from the server's directory (no account's mutes
or circles). What the server doesn't carry isn't shown. It's off by default.
`--web-noindex` (`[web] noindex = true`) asks search engines to leave the
pages and their images out (`X-Robots-Tag: noindex, nofollow`).

Each person chooses too, with Public index in Settings › Profile (on by
default). Turned off, their profile says `"index": false`. Their own site's
pages then carry a robots `noindex` tag, and this server adds the header to
their site's files. The signed-out lists (Everyone, Articles, the gallery)
leave them out, and their own pages there ask not to be indexed. It's in the
published profile, so it moves with them and other servers can honour it.

Both the web and the app show one list of chats, most recent activity first,
marked 🔒 (end-to-end encrypted: people and groups) or 🌐 (anyone can read it:
rooms), with one screen for any of them: replies and edits in the box at the
bottom, the rest in each message's "…", and an ⓘ screen for who's in it, its
address, moderation and leaving. Rooms show a dot for anything new and a count
of replies and mentions for you; a setting (`rooms_in_list`) keeps rooms out of
the list unless something new is for you.

Images in posts and messages open large with a tap (a tap or Escape closes
them).

Messages are written like posts: the same markdown subset (`microblog.text`:
**bold**, *em*, `code`, code blocks, quotes, lists, links), images (stripped of
metadata like a post's), and a post named in a message (its `c1o…` id) shown with
it. In conversations and groups an image is a sealed blob (design C.B.3): its
ciphertext is the sender's blob, published like any, and its key travels only in
the message; deleting the message erases it. In rooms images are public, as the
room is.

Preview, beside Post, Reply and Send, shows a draft as it will look, drawn by the
same renderer (`POST /app/preview`; a post's #tags and @mentions linked as they'll
be); Edit goes back to the text.

People are mentioned as `@bob` (someone you know, or someone on this server),
`@alice@social.example` (anyone's server handle) or `@alice.example` (a domain of
their own); `[the editor](@alice.example)` mentions with text of your own. Every
account has its server handle (`alice@this-server`); Settings → Profile → Names adds
a domain, which counts once `https://alice.example/.well-known/coulomb-handle` holds
the file shown there. A handle counts only both ways: the server or domain names the
identity, and the identity lists the handle (design C.N). Moving keeps the identity:
the new server's handle becomes the preferred one, and posts that mention you keep
pointing at you.

A post's look is picked as it's written, and changed with Edit: under Look, the
post's own (in the feed its kind, collapsed in feeds, featured; in the gallery its
tile, one tile or a tile each, featured), and beside each image its fit, focus and
role (`coulomb_app/web_look.py`). Left at "As usual", the post says nothing and
the site's defaults decide. Those are in Settings, a tab per part: Posts (collapsed
in feeds, the pictures' fit, and the formatting the site draws), Gallery (the
grid's tiles and fit) and Chat (math in messages, pictures whole or cropped: the
reader's own).

Article, beside Images, writes an article (`/app/write`): a title, long text, and
up to 16 pictures, each put in the text where the cursor is by its "Place in text"
(`![alt](embed:N)`); its preview draws the site's formatting with the pictures
chosen.

Articles are among the posts unless Settings › Posts keeps them apart ("Only in
Articles"). That choice is public (a `coulomb.microblog.site@1` record), so the
site and everyone's apps agree: apart, the site's Posts, `feed.xml` and Home leave
them out, while Articles, `articles.xml` (always just the articles) and the
app's Articles (everyone's, in the menu, with Write) have them.

A site's pages share one header, whichever part made them: who it is, then a tab
per section (Posts; Articles, once there's one, at `articles.html`; Pictures, with
the gallery; Tags). Someone's page in the app has the same tabs. A page's header
is as of when it was drawn (only the lists' newest pages and the feeds follow a
new name or bio); the site's own picture comes from `style.css`, so a new one
changes that file alone.

Settings › App › Menu arranges the app's menu in this browser (show or hide each
link, move it up or down), and a circle's menu on its own.

On the web, `coulomb_app/app.js` makes it feel like an app (every page still
works without it): links and forms swap in the next page instead of loading
it, and on the same page what's new is merged into what's there, element by
element, leaving alone whatever you're busy with (a form you've typed in, the
field you're in, an open menu). Pages update live (`GET /app/events`, a long
poll per open page, which also has the server fetch new messages sooner): a
chat, the list of chats, a thread, the notifications and the menu's counts; a
feed fetches its new posts and holds them behind "New posts". A reaction asks
for its post only. A chat sends on Enter and shows what you send
at once. What you type anywhere (a post, a reply, a message, an edit)
is kept in the tab until it's sent, so a page that changes under it, or a
reload, puts it back. Times are the reader's: the browser names its zone in a
cookie (where days begin, "Today"), and writes each time in its own format.

## Circles

A circle (`coulomb.circle`, design C.C) is a sealed audience: a family, a
club, a team. Its members and admins are listed only inside it; what's sealed
to it is one encryption under the circle's current key, whatever its size (up
to 500 members), and nothing needs a live service: changes are records in the
admins' own repositories, keys are wrapped to each member's box key, and
everyone resolves changes made at the same moment alike. Admins add (with or
without the history), remove and promote; any member writes, reacts and
leaves. The key changes with every membership change and on a schedule
(weekly for posts, daily for chats; admins choose).

In the microblog a post's audience is public or a circle (`App.post(...,
circle=cid)`): replies, reactions and quotes stay in it, it can't be reposted,
and its images are sealed blobs. In chat a new group is a circle when no
sequencer is listed (`chat/circles.py`).

Once you're in a circle or a square, the web and the app show **spaces**: 🌐
(public) and an icon per circle and per square, in a rail on the left of a wide
screen (a row on top of a narrow one), with ＋ (circles and squares) and ⚙ (your
account: devices, publishing, profile) at the end. A space's menu is its own:
public has Home, Notifications, Everyone, Chat and People; a circle has its Feed,
its Chat (sealed to the same circle) and its Members; a square has its Feed, its
Chat and its People. Home is public; a circle's posts and chat are only in its
space, and a space's icon shows a count of what's new in its chat.

## Squares

A square (design C.SQ) is an open community, beside circles (closed ones):
anyone can read it, anyone who joins can post in it, and its team keeps it.
It's a public room (`chat.rooms`) whose record says it's a square, so it has a
room's sequencer, list and address to share, and its chat is the room's. Its
posts are ordinary public posts (`App.post(..., square=room)`), on their
authors' sites with a `room` link: whoever's in the square reads them from the
people in it, replies and reactions stay in it, and Home stays the people you
follow.

The team grows by itself (`coulomb.standing`): the owner and admins name
admins, every moderator names moderators, and taking someone off the team
takes off whoever only they named. The team hides posts, replies and messages
for everyone, and bans. Every reader works this out from the team's records,
so nobody has to be trusted to enforce it. A circle's admins and the
moderators they name keep a circle's feed the same way.

A square works without an app: a site can give it pages (`sq/<room>.html`, and
one per month), so anyone can read it in a browser. In the app, a square's link
lets you look at it before joining. Write `+gardening` (or
`[text](+gardening)`) to link a square in a post, message or caption, as
`@handle` links a person; compose boxes suggest squares as you type `+`.

A square has everything a circle has: its feed (with a tag's posts and its
articles), its chat, its gallery (picture posts put in it, on the sites that
show it too) and its people.

## Aggregation

People opt in: `Profile.set_aggregate` (Settings → Profile in the web front end)
puts `aggregate: "index"` or `"serve"` in the identity's authority. Without it,
no aggregation service reads them. An operator serves the identities they trust, of those who
consented:

    coulomb-serve --roles all,heads,query,cache \
        --trust c1i…=https://alice.example/ --trust-seed c1i…=https://me.example/ --trust-hops 1 \
        --trust-list LISTID=https://bob.example/ --block c1i… --agg-dir ./aggregate

* `heads`: a head relay. It keeps each member's latest head and a log of changes, and no content.
  `aggregate.relay_sync` checks only the heads that changed, verifies each one as if fetched,
  and checks every source directly once an hour.
* `query`: pointers across the set (replies, quotes, reactions, mentions, tags, a timeline),
  with no records. Readers fetch the content from the author or a cache.
* `cache`: `GET /c/<identity>/<path>`, immutable files only, for `"serve"` consent. Media only
  with `--cache-media`; `--block-hash` refuses objects. `aggregate.CacheFetcher` tries caches
  first.

Readers choose an aggregator by its address (`Profile.set_aggregator`, in the app's People
settings). The web front end uses its own server's roles when it has them. `App.sync` then goes
through the relay, immutable files come from the cache first, and a post's view gains "From
others": replies from people not followed. The query service points to them; each is checked
at its author's site and never imported, so it never appears on the reader's own pages.

Lists (`aggregate.list_record`, `list_item`: trust, curate, starter, mute, block) and labels
(`aggregate.label`, read with `labels_for`) are ordinary records. Readers choose labelers
(`App.set_labeler`, on the web People page). A label on a post or its author hides it, puts it
behind a warning, or blurs its media, by the reader's own mapping over `DEFAULT_ACTIONS`. Reports
(`App.report`) go encrypted to the reader's labelers. Services take `--labeler ID=URL` and
`--drop-label VALUE`: identities labeled with that value leave the set, and labeled hashes are
refused. `--block-list` drops a list's people. Query answers carry proofs on request
(`aggregate.verify_pointer`). People who turn on "Label posts myself" get a Label action on
posts and accounts.

With `--trust-local` (included in `--dev`), a server's own sites join its set, and the web
front end's Everyone and stranger pages come from its query service.

`--search` adds full-text search to the query service, with costs the operator bounds:

    --search-days 30 --search-max-posts 1000000 --search-max-mb 512 --search-fetch 500 --search-qps 20

It keeps a token index only, never post text. The oldest posts leave first, and edits and
deletions are followed. Design: C.A.

## Deploying in pieces

One `coulomb-serve` runs everything. An action's changes are published a moment after its
page is served (several close together in one round); stopping the server publishes what's
still to go. Posts, messages and reactions made in the browser are kept there (IndexedDB) until the
server has them, and sent again when it's reachable; each carries an id, so the server does it
once. To see where time goes (requests, publish rounds, bucket requests, waits for
the store, the spool):

    (in the app: Moderation → Server, for the server's owners and admins)
    coulomb-serve stats --config FILE                  # (or --prometheus)
    coulomb-serve … --metrics-listen 127.0.0.1:9108    # /metrics for Prometheus, /stats

To run each part where it's cheapest:

* **Sites in object storage** (S3, R2, B2, MinIO), read from the bucket or a CDN in front of it:

      COULOMB_S3_KEY=… COULOMB_S3_SECRET=… coulomb-serve --roles all \
          --sites-s3 https://ENDPOINT/BUCKET --sites-url https://sites.example/

  Heads and identity files stay in the store too (the authority); everything else is only in
  the bucket. The server's accounts don't keep a copy of their images, packs or rendered
  pages once published: they read them from their site when needed. The bucket is the only
  copy, so back it up (versioning, or `backup --deep`). The web app's pages load public
  images straight from `--sites-url` (its CSP allows that one address for images); withheld
  and circle images still go through the server.

  Writes to the bucket wait in a spool on the server's disk (`spool/` beside the store, or
  `--sites-spool DIR`; `none` writes straight to the bucket) and are uploaded in the
  background, several at once, over kept-open connections. A post waits for the disk, not the
  bucket. Readers of the bucket see a head only after what it names, and the CDN is purged
  after the upload. A bucket that's down: uploads are retried, and the spool grows until the
  bucket is back. Live backups include the spool.

  The server's own reads of the bucket (accounts here following each other, re-rendering
  their pages) keep the files read most recently in memory: `--sites-cache-mb` (default 16,
  per worker; files over 2 MB aren't kept; 0: none). `coulomb-serve stats` shows its hits and
  misses (`bucket.cache`).
* **A copy of every site as plain files**, kept up to date as they're published, to see them
  as any static host would serve them (with or without JavaScript):

      coulomb-serve … --sites-copy ./sites-copy     # then e.g. python -m http.server -d sites-copy

  Each site is in `<DIR>/<name>/`, under the name it was made with. At startup the folder is
  filled with what the server holds, and files that are no longer there are removed. It's a
  copy of what the host holds, so moderation decisions don't apply to it.
* **The stateless roles as a function**: `coulomb.serverless.handler` (AWS Lambda, payload 2.0),
  configured from `COULOMB_*` environment variables (see its docstring), on a shared Postgres
  store. Mailbox waits are capped short there.
* **A server** for the web front end, the aggregation roles and long-polling mailboxes.
* **Several processes on one machine**, for more signed-in accounts than one Python process
  keeps up with (one process runs one thread of Python at a time):

      coulomb-serve --dev ./data --workers 4      # or with --store sqlite:///…

  A router takes the connections and starts N workers. Each signed-in account is held by one
  worker at a time, recorded in the shared store (`coulomb.placement`), and its requests go there.
  Everything else (sites, inboxes, push) any worker serves. A worker that stops is started again,
  and its accounts move to another once its heartbeat lapses (15 s). The aggregation roles
  (`heads`, `query`, `cache`) keep their state in one process, so one worker holds them the
  same way and their requests go there; another takes them over when it stops. The web pages
  on each worker then read every site here themselves for Everyone and search. Not yet across
  machines.

Phones and browsers can be woken by their platform instead of a mailbox: Web Push is always on
(the VAPID key is in `/.well-known/coulomb.json`), APNs with `--apns-key KEY.p8 --apns-key-id …
--apns-team … --apns-topic BUNDLE_ID`, FCM with `--fcm-account service-account.json`. A device
switches with `Profile.set_push_channel`. Signed-in web accounts are woken in-process.

## Moderation

A server decides what it carries; it never changes anyone's repository (that would take their
keys, which moderation never uses). Decisions (`coulomb/moderation.py`) are enforced by every role:

* **withhold** a post, an image or a room: the host stops serving every file that carries it (its
  record, the packs holding it, the published pages showing it), and keeps withholding pages
  published again with it in. The aggregator stops indexing, searching and caching it; the
  sequencer stops listing, reading and taking pointers to a room; the web app hides it from every
  account here, whoever holds a copy. Optionally, sealed copies are kept for a set time
  (evidence), and opening them is logged;
* **withhold a hash**: every identical file, on any site here, at once (files are indexed by
  hash as they're written; `coulomb-serve mod reindex` covers older ones);
* **suspend** an account (its site isn't served or written, it can't sign in) or **block**
  someone elsewhere (nothing of theirs is carried).

Each decision has a reason, which its author is shown, and can be appealed and lifted. Every
decision, lift, staff change and look at kept copies is a signed, hash-chained log entry
(`coulomb-serve mod verify`). Anyone can report something, signed in or not
(`/app/reports/new`); report kinds can carry deadlines, and the queue shows what's due first.
A report without an account is kept with a keyed hash of the address it came from (an IPv6
address by its /64), never the address itself. Each source is rate limited, and staff can delete
all of a source's open reports at once and block it from reporting for a while. Behind a reverse
proxy, pass `--trust-proxy` so the address is the proxy's `X-Forwarded-For`.

Staff: owners (`--owner ID`), and admins and moderators they appoint, work at `/app/admin`. The
operator's commands: `coulomb-serve mod staff | grant ID ROLE | revoke ID | act ACTION SUBJECT
--reason … [--preserve] | lift DECISION --reason … | decisions | reports | log | verify | reindex |
purge-source SOURCE [--block --days N] | unblock-source SOURCE | sources`.

## Status

Milestones M0–M5 of the design are implemented and tested (`tests/test_m*.py`).
`python -m bench.m5` reproduces the M5 measurements; `python -m bench.scaling`
shows that per-post cost stays flat as an account grows. A device directory is
`files/` (the content, laid out like a published location), `cache/`, and
`index.sqlite`, which `Repo.rebuild_index()` can recreate from the files.
Rule @3 makes a checkpoint's archive entry a sufficient statistic of the ops it covers, so
writers and builders can start from a signed checkpoint instead of history (`python -m bench.shallow`:
a new phone needs ~28 requests to start writing, whether the account has 500 posts or 2000).
Appendix C of the design doc has implementation notes and measured results; C.S covers
shallow and decentralized writers, C.D multi-device builders.

Wire format v4 makes every device a builder: per-device admin certs, content-addressed
checkpoints, and publish rounds. A shallow phone renders the pages its post affects in
O(change): store reads complete themselves from the signed trees on demand, and the app's
routes name the affected pages. Posting to a 600–1500-post site, a phone holds ~50 entities
and writes 7 site files, byte-identical to a full render
(`tests/test_multidevice.py`, `tests/test_scaling.py`).

## The open web

Every site has Atom and JSON feeds and microformats (h-card, h-entry), so feed readers and
IndieWeb tools read it as posts. Under **Open web** in the app's settings (People in the web app),
each of these is off until turned on: a WebSub hub to ping after publishing, a webmention receiver
to name, and webmentions to the pages a post links to or replies to (that setting is the default
for each post: the composer's Webmention box chooses per post, and its Preview says which linked
pages take them; an edited or deleted post tells those pages again). Replies, likes and boosts
that other sites send as webmentions are received by the server's own receiver (`coulomb-serve`'s
`webmention` role) or by webmention.io, as each account chooses; the app shows them under **From
elsewhere**, and the author can show chosen replies on their site. Posts can reply to, like or
boost a post on another site by its address. Mastodon and Bluesky don't send webmentions
themselves; a service such as Brid.gy can turn replies to a person's own posts there into
webmentions (untested with hosted sites). On a static host with scripts allowed, `site.js` adds search, endless lists and
in-place browsing; the pages work the same without it.

## A CDN in front of the sites

    COULOMB_CDN_TOKEN=… coulomb-serve --cdn cloudflare:ZONE_ID …    # or --cdn bunny

The CDN then keeps the sites until they change, and the server purges exactly what each
publish and each moderation decision changed. Point the CDN at the sites' address
(`--sites-url`, or the bucket with `--sites-s3`).

## Installing and packaging

    uv tool install .            # coulomb, coulomb-serve, mb  (add [fast] for PyNaCl)
    scripts/build.py             # dist/: a wheel, coulomb.pyz, and a compiled coulomb
    scripts/smoke.sh dist/coulomb    # start a server from a build, sign up, post
    scripts/build.py nuitka-portable # the executable for older Linux too, built with podman
    scripts/build.py wheel-fast      # a wheel with the codec compiled by mypyc (this OS/CPU/Python)

To run a server on a VPS, with HTTPS, sites in Backblaze B2 and backups, see
[`deploy/`](deploy/README.md).

The packaged `coulomb` is one command: `coulomb serve …`, `coulomb mb …`, else the core
commands. `coulomb.pyz` needs Python 3.12+, and without PyNaCl and `cryptography` there it signs and
encrypts in pure Python (slower, and not constant-time); `coulomb backends` says which is in use.
The compiled one includes both. It needs nothing installed, but is
built for the machine's OS and CPU (and on Linux, its C library version or newer;
`nuitka-portable` builds against glibc 2.28).

## License

Copyright 2026 Matthew Spellings. Licensed under the [Apache License, Version 2.0](LICENSE).
