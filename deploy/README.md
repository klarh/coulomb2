# Deploying coulomb with Ansible

This folder sets up a coulomb server on a Debian 13 or Ubuntu 24.04 machine
(any VPS or spare box you can SSH into as root, or as a user with sudo) and
upgrades it later. One run does all of it:

- installs coulomb from this checkout into `/opt/coulomb/releases/<commit>`,
  in its own virtualenv, and switches `/opt/coulomb/current` to it;
- writes the config and secrets from your settings beside the release they
  go with (`/opt/coulomb/deploys/<…>/etc`), and checks the config with the
  new release's `coulomb-serve --check-config` before using it;
- runs it as the `coulomb` user under a locked-down systemd unit, its data in
  `/var/lib/coulomb`;
- puts Caddy in front, which gets HTTPS certificates for your names;
- serves published sites from a public Backblaze B2 bucket (or from the
  server's disk if you'd rather), through this host or through Cloudflare,
  which it sets up too;
- optionally backs up to a second B2 bucket, encrypted with age, on a schedule
  and before every upgrade.

Nothing needs installing on your machine but [uv](https://docs.astral.sh/uv/),
which you already use to build coulomb: `./run` fetches Ansible through `uvx`.

## First time

1. Make a server and point DNS at it: an A (and AAAA) record for the app's
   name, e.g. `coulomb.example.com`, and one for sites, e.g. `sites.example.com`.
   (With the zone on Cloudflare and `coulomb_cloudflare_token`, `./run setup`
   makes whichever has none: Sites through Cloudflare.)
2. For sites in B2: make a **public** bucket, and an application key that can
   only reach that bucket (see Sites in B2). The bucket's name and region
   come from B2 with that key.
3. Describe the server:

       ./run init coulomb.example.com

   makes `inventory/hosts.yml` and `inventory/host_vars/coulomb.example.com/vars.yml`
   from `examples/`; edit them. `inventory/` is ignored by git, so your
   servers and secrets stay out of the repository. Every setting and its
   default is in [`group_vars/all/defaults.yml`](group_vars/all/defaults.yml).
4. Type each secret (it's encrypted into `vault.yml` beside `vars.yml`):

       ./run secret coulomb_b2_sites_key

   The first one sets the vault's password; `./run` then asks for it each
   time, or set `ANSIBLE_VAULT_PASSWORD_FILE`. (`./run vault-string NAME`
   still prints one to paste into `vars.yml` yourself; a setting in
   `vars.yml` wins over `vault.yml`.)
5. Run it:

       ./run setup

   It checks the names point at the server before Caddy asks for
   certificates, and at the end that the app and the sites answer as
   readers will see them (Asked, not copied).

## Upgrading

Commit, then `./run setup` again. It builds a wheel from the commit
`coulomb_version` names (`HEAD` by default; only committed code is deployed),
installs it next to the running release, backs up if backups are on, and
hands over to `/usr/local/sbin/coulomb-switch` on the server.

The server keeps two deploys ready, like a phone's A and B system slots:
`/opt/coulomb/current` and `/opt/coulomb/previous` point into
`/opt/coulomb/deploys`. A deploy is a release's code (`release`, `bin`) with
its own `etc/config.toml` and `etc/coulomb.env` (root-owned; the config
readable by the `coulomb` group, the secrets by root only), so switching
back puts back the config and secrets that went with that code. A change to
the settings alone makes a new deploy of the same release, and goes through
the same checks and switch back. Switching to a new deploy:

1. tries the new release's upgrade steps on a copy of the store while
   coulomb runs, and stops there, changing nothing, if one fails (it
   needs room for one copy of the store; `coulomb_upgrade_trial: false`
   skips it),
2. stops coulomb and runs the steps on the data (only the ones the old
   release can still read; see below),
3. moves `previous` to the old release and `current` to the new one,
4. starts coulomb and waits for it to answer. If it doesn't, `current` goes
   back to the old release and that starts again.

Deploys beyond the last `coulomb_keep_releases` are removed, and releases
none of the rest use; the two slots are always kept. A release installed
before deploys had their own config runs with `/etc/coulomb/config.toml` and
`coulomb.env`, so leave those until both slots are deploys, then remove them
(until then a secret you take out of your settings still comes from the old
`coulomb.env`).

    ./run switch status    both slots, the code level each reads, the data's
    ./run switch back      run the previous release again
    ./run switch commit    finish an upgrade (the steps the previous release
                           couldn't read past), once the new one is fine

### Upgrade steps

Changes to how data is stored inside one data format are numbered steps in
`coulomb/upgrade.py`, run in order; the data records which have run. Most
steps only add (a field, a record, an index) and older releases ignore what
they added, so `switch back` stays possible. A step that removes or rewrites
what older code reads says the lowest release level that can read the data
after it; a deploy leaves such steps waiting, and `switch commit` (or the
next deploy) runs them. After that, `switch back` refuses, and a problem is
fixed forward, with a release that fixes it. Per-account steps run the same
way when each person next signs in (they can't be tried on a copy: they
open only with the account's key). Commit once the new release has run
well for a while; it tries the waiting steps on a copy first too.

`switch back` changes only the code: the data, and everything devices have
moved on to (group epochs, message keys), stays as it is. A restore is
different: it rewinds the data to the backup while people's devices keep
going, so it isn't a way to undo an upgrade. See "What a restore rewinds"
under Backups.

A restart pauses web-push notifications until each person opens the app
again (their account keys are held only in memory), so upgrade when that's
least in the way.

## Other commands

    ./run init HOST                start describing a server (inventory/ from examples/)
    ./run secret NAME [HOST]       type a secret setting into the host's vault.yml
    ./run restore FILE             put a backup back (Backups, Restoring)
    ./run setup -t caddy           only one part: base, backup, coulomb or caddy
    ./run setup --check --diff     what would change, changing nothing (B2 and
                                   Cloudflare are still asked, and say what they'd change)
    ./run setup -l HOST            one server of several
    ./run backup                   a backup now
    ./run switch status            which release runs, and the data's level
    ./run ansible all -m ping      any other Ansible command

## Down for maintenance

    ./run down --note "Back by 6pm UTC"   stop coulomb and keep it stopped
    ./run up                              start it again, and check it answers

While it's down, Caddy answers the app's address (and the sites', when
coulomb serves them itself) with a short page saying so, the note on it, as a
503 with `Retry-After` (`coulomb_maintenance_retry_after`, 10 minutes by
default): browsers and other servers try again later rather than take it for
gone. Sites in B2 stay up, served from the bucket. Nothing starts coulomb
meanwhile -- not a reboot, the backup timer or `./run setup`, which still
works (a config change, even an upgrade: its steps run and the release
switches, and it starts with `./run up`). `./run switch back` and `commit`
wait for `up`. `./run switch status` says it's down, and since when. The page
is `/var/lib/coulomb-maintenance/index.html`: it's both what Caddy serves and
the flag, so `coulomb-switch up` on the server does the same.

The page needs this release's Caddyfile and unit, so run `./run setup` once
before the first `./run down`.

## Backups

With `coulomb_backup: true`, `/usr/local/sbin/coulomb-backup` runs
`coulomb-serve backup --live` (its key, store and web accounts folder, taken
while it keeps running), encrypts the file to your age recipient and uploads
it with rclone. Set `coulomb_backup_live: false` to stop coulomb for the copy
instead.

With sites in B2, the bucket is the only copy of the sites' files: the
accounts on the server no longer keep their images and pages once they're
published. So the backup is `--deep` and copies the bucket's files too, and a
restore puts them back into the bucket the config names. If the bucket keeps
its own old versions (B2's default lifecycle setting keeps them all) and you'd
rather keep backups small, set `coulomb_backup_deep: false`.

The age identity that can decrypt backups should live somewhere other than
the server, and so should anything that can read or delete them: the server
gets a key that can only add files.

### The backup bucket in B2

Once, in B2's web console:

1. **Bucket:** Buckets, Create a Bucket. Make it Private, and a different
   bucket from the sites'. Turn on Object Lock and give it a default
   retention (30 days, say): until then nobody can remove a backup, not even
   someone holding the server.
2. **Old backups:** the bucket's Lifecycle Settings, a custom rule for the
   folder in `coulomb_backup_remote` (`coulomb.example.com/` in
   `b2:my-coulomb-backups/coulomb.example.com`): hide files after 90 days,
   delete them 1 day after hiding. (Object Lock keeps each one at least its
   retention, whatever the rule says.)
3. **The server's key:** Application Keys, Add a New Application Key. Allow
   access to that bucket only, with Type of Access "Write Only": it can add
   backups but not read, list or delete them. When it's made, B2 shows a
   `keyID` and an `applicationKey`, once. `coulomb_backup_b2_key_id` is the
   keyID (a string of hex digits, not the name you gave the key) and
   `coulomb_backup_b2_key` the applicationKey (`./run secret coulomb_backup_b2_key`).
4. **Your own key, for restores:** a second key, "Read Only", for the same
   bucket, kept off the server with the age identity. (Or download backups
   from the bucket's page in the web console.)
5. **Try it:** `./run setup` (which checks the key and the bucket with B2:
   Asked, not copied), then `./run backup`, and see the file arrive in the
   bucket.

To fetch one with your own key:

    export RCLONE_CONFIG_B2_TYPE=b2 RCLONE_CONFIG_B2_ACCOUNT=KEY_ID RCLONE_CONFIG_B2_KEY=APPLICATION_KEY
    rclone lsl b2:my-coulomb-backups/coulomb.example.com
    rclone copy b2:my-coulomb-backups/coulomb.example.com/coulomb-….tar.gz.age .

### What a restore rewinds

A restore is for a server whose data is lost, since it puts the data back
as it was when the backup was made while people's devices have moved on:

- **Web accounts' devices** (their keys live here): an account's messaging
  state goes back too, so its device would send under message keys it
  already used, which can expose those messages. Each such account should
  leave and rejoin its groups, and start its conversations afresh, before
  sending.
- **Groups' sequencers:** a group's order goes back to the backup's while
  its members are at later epochs. They can't read or post to it, and a
  member that was offline could start a different next epoch. Groups that
  changed since the backup need making again.
- **One-time prekeys** used since the backup can be handed out again.

The nearer the backup, the less of this there is: take a backup right
before restoring when the old data is still readable.

### Restoring

On a server set up with `./run setup` (a fresh one, or the same):

    ./run restore coulomb-….tar.gz.age --identity identity.txt -l coulomb.example.com

It decrypts the backup here (the age identity never goes to the server; it
needs [age](https://age-encryption.org)), asks you to type the server's name,
and sends the backup to it. There `coulomb-switch restore` stops coulomb, moves
the data aside (`/var/lib/coulomb.before-restore-<time>`: kept, never
removed), has the running release restore the backup (the sites' files too,
for a deep backup, into the bucket the config names) and upgrade it to what
that release reads, then starts it and checks it answers. A restore that
fails puts the data back as it was. The backup's copy is taken off the
server either way. Down for maintenance, it restores and starts with
`./run up`.

## Sites in B2

coulomb writes each published site's files to the bucket, and the bucket is
where they live (see Backups). Withheld files (moderation) are taken out of
the bucket and kept on the server; a withheld pack is replaced there by a
stand-in without what's withheld, so the rest of the site stays readable.

Make the bucket public, and give it a CORS rule so pages and apps on other
addresses can read the sites (they're public files; coulomb itself sends
`Access-Control-Allow-Origin: *` for them): in B2's web console, the
bucket's CORS Rules, "Share everything in this bucket with all origins",
for the S3-compatible API.

Its key: Application Keys, Add a New Application Key, access to that bucket
only, "Read and Write". `coulomb_b2_sites_key_id` is the `keyID` B2 shows
(hex digits, not the key's name) and `coulomb_b2_sites_key` the
`applicationKey`, shown once. That's all the settings need: the bucket's
name and region are asked of B2 with the key (see Asked, not copied).

Something has to serve `https://sites…/` from the bucket, adding what B2
can't: a folder's address sent on as its `index.html` (coulomb also writes
a small page at each folder's address without its slash), and the headers
coulomb serves sites with (a sandbox, since a site's owner can publish any
script; no type sniffing; CORS). `coulomb_sites_front` picks what:

- `caddy` (the default): this host's Caddy proxies the bucket. Simple, but
  every read of every site passes through this host.
- `cloudflare`: Cloudflare serves the bucket itself and this host isn't on
  that path at all. Recommended once sites have readers.

B2's downloads are free up to three times what you store each month, and
without limit through Cloudflare (a Bandwidth Alliance partner).

### Sites through Cloudflare

The zone the sites' name is in has to be on Cloudflare (the Free plan has
all of this). Make two API tokens (My Profile › API Tokens › Create Token ›
Custom token), each for that zone only (Zone Resources: Include, Specific
zone):

1. **To set it up**, kept with you: Zone › Zone › Read, Zone › DNS › Edit,
   Zone › Transform Rules › Edit, Zone › Cache Rules › Edit and Zone ›
   Config Rules › Edit. It's `coulomb_cloudflare_token`, used only from the
   machine you run `./run` on, never sent to the server.
2. **For the server**, to purge what changes: Zone › Cache Purge › Purge,
   and nothing else. It's `coulomb_cdn_token`, kept on the server.

Type both in (`./run secret coulomb_cloudflare_token`, and the same for
`coulomb_cdn_token`), set `coulomb_sites_front: cloudflare`, and run
`./run setup`. It finds the zone, checks the server's token can purge it
(and warns if it can do more), and sets the zone up for the sites' name
alone, leaving the rest of the zone as it is:

- rewrite rules sending an address to the bucket's file (`/file/BUCKET/…`,
  a folder's to its `index.html`);
- a response header rule with the headers coulomb serves sites with (its
  sandbox, `nosniff`, CORS), taking off B2's own `x-bz-*`;
- a cache rule, so pages stay at the edge as long as the bucket's
  `Cache-Control` says (coulomb purges each path as it changes);
- a configuration rule checking the bucket's certificate (Full, strict);
- then, the rules in place, DNS: the sites' name a proxied CNAME to the
  bucket's download host (`f00N.backblazeb2.com`, from B2), in place of
  whatever A, AAAA or CNAME it had.

Each rule is marked as coulomb's (its ref, `coulomb_sites_<name>_…`), so a
later run puts back only what changed, and changes nothing otherwise.
`./run setup --check` lists what it would do. The same run stops Caddy
answering for the sites' name, so readers whose resolvers still hold its
old address get no answer from this host until that runs out (the old
record's TTL): lower it beforehand to make that short. Check a page's
headers with `curl -sI https://sites…/NAME/`.

**Going back** is the setting too: `coulomb_sites_front: caddy` (the setup
token still set) and `./run setup`. The sites' name points at this host
again, with the same addresses as the app's name (proxied if that one is),
coulomb's rules come out, and Caddy serves the name. The same goes for a
first set-up with Caddy in front: setup makes the sites' name's record. A
name you've pointed somewhere else yourself is left alone (setup says so).

With Cloudflare in front of this host instead (the app's name proxied to
Caddy, and so the sites' name too), set `coulomb_cdn: cloudflare` and both
tokens, so coulomb purges. `coulomb_cdn: "cloudflare:ZONE_ID"` names the
zone without the setup token.

## Asked, not copied

Whatever a service can say, `./run setup` asks it (from your machine, before
anything else, whatever `-t` picks; the readers' check last), rather than having you copy it into
the settings, and checks what you did set against it:

- **The sites' bucket**, with its key: the bucket's name (a key limited to
  one bucket names it), its region, its download host; that it's public,
  and has a CORS rule for all origins (a warning if not).
- **The backups' bucket**, with the server's key: that the key is for the
  bucket in `coulomb_backup_remote` and can't read or delete files, and that
  the bucket is private; Object Lock on, and a lifecycle rule for the
  backups' folder (warnings if not).
- **Cloudflare**: the zone's id, that the server's token purges, and where
  the sites' name should point (the bucket, or this host as the app's name
  does); a name with no record yet gets one (the app's, the server's public
  addresses).
- **DNS**, before Caddy asks Let's Encrypt for certificates (enough failed
  asks lock them out for a while): that each name Caddy serves points at
  this server, as Cloudflare has it for a proxied name, else as DNS answers
  here. Set `coulomb_dns_check: false` if one is right in a way that can't
  see.
- **What readers see**, at the end: the app answers at its address, and a
  site's address comes with coulomb's sandbox headers (through Cloudflare,
  when it's the front).

Set `coulomb_b2_sites_bucket` or `coulomb_b2_region` only if you want them
checked; a key that isn't limited to one bucket needs the bucket named.

## Other settings

The named settings (`group_vars/all/defaults.yml`) cover the usual ones. Anything
else coulomb-serve's config file takes goes in `coulomb_config_extra`, in your
host's vars; it's merged over the generated config, table by table. Every
setting a running server has is in the file (`coulomb/serve.py`, `CONFIG`):
mostly the flag without its table's prefix, so `--web-public` is `public` in
`web`. For example:

```yaml
coulomb_config_extra:
  metrics:
    listen: 127.0.0.1:9100        # --metrics-listen
  roles:                          # what runs here (only these: by default, all but aggregation's)
    host: true
    inbox: true
    prekeys: true
    sequencer: true
    witness: true
    push: true
    release: true
    webmention: true
    query: true                   # and aggregation's query service
  aggregate:                      # --trust-local, --search, ...
    trust_local: true
    search: true
  apns:
    key: /etc/coulomb/apns.p8
    key_id: ABC123
    team: TEAM123
    topic: app.example.coulomb
```

A list replaces the generated one (it isn't added to). `./run setup` writes
the file; the service checks it as it starts (`coulomb-serve --check-config`).

## Your words on the pages

`coulomb_web_texts` holds short texts in Markdown for some of the web pages:
the sign-in page, the sign-up form, a banner, the foot of every page, the
report form and so on (the list, with where each shows, is in
`group_vars/all/defaults.yml`). They're all empty to start with, and an empty
one shows nothing. Set the ones you want in your host's vars:

```yaml
coulomb_web_texts:
  welcome: |
    A small server for friends and family.

    Ask for an invite at [the contact page](/app/about/contact).
  footer: "Run by @matthew"
```

Longer pages go in a folder next to your inventory, named in
`coulomb_web_pages_src`, one `.md` file each. A number in front sets the
order and is left out of the name: `01-About.md` and `02-Terms-of-use.md`
are "About" and "Terms of use", at `/app/about/about` and
`/app/about/terms-of-use`. Pages without a number come after. Each is linked
from the foot of every page, and listed in `/.well-known/coulomb.json`. A
changed file shows without a restart, and a file removed or renamed here is
removed there too.
`coulomb_web_security_contact` (an email as `mailto:…`, or a URL) adds
`/.well-known/security.txt`.

Links to the server's own pages can start with `/`. `@name` links to that
person's page.

## What isn't here yet

- PostgreSQL: the store is SQLite in `/var/lib/coulomb`.
- Apple and Firebase push: their files are put on the server by hand and
  named through `coulomb_config_extra` (Other settings).
- Firewall and SSH hardening, which most VPS images do their own way.
