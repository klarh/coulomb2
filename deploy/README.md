# Deploying coulomb with Ansible

This folder sets up a coulomb server on a Debian 13 or Ubuntu 24.04 machine
(any VPS or spare box you can SSH into as root, or as a user with sudo) and
upgrades it later. One run does all of it:

- installs coulomb from this checkout into `/opt/coulomb/releases/<commit>`,
  in its own virtualenv, and switches `/opt/coulomb/current` to it;
- writes `/etc/coulomb/config.toml` from your settings, and checks it with
  the new release's `coulomb-serve --check-config` before using it;
- runs it as the `coulomb` user under a locked-down systemd unit, its data in
  `/var/lib/coulomb`;
- puts Caddy in front, which gets HTTPS certificates for your names;
- serves published sites from a public Backblaze B2 bucket (or from the
  server's disk if you'd rather);
- optionally backs up to a second B2 bucket, encrypted with age, on a schedule
  and before every upgrade.

Nothing needs installing on your machine but [uv](https://docs.astral.sh/uv/),
which you already use to build coulomb: `./run` fetches Ansible through `uvx`.

## First time

1. Make a server and point DNS at it: an A (and AAAA) record for the app's
   name, e.g. `coulomb.example.com`, and one for sites, e.g. `sites.example.com`.
2. For sites in B2: make a **public** bucket, and an application key that can
   only reach that bucket.
3. Describe the server:

       mkdir -p inventory/host_vars/coulomb.example.com
       cp examples/hosts.yml inventory/hosts.yml
       cp examples/vars.yml inventory/host_vars/coulomb.example.com/vars.yml

   and edit both. `inventory/` is ignored by git, so your servers and secrets
   stay out of the repository. Every setting and its default is in
   [`group_vars/all/defaults.yml`](group_vars/all/defaults.yml).
4. Encrypt each secret, and paste what it prints in place of the value:

       ./run vault-string coulomb_b2_sites_key

   (`./run` then asks for the vault password each time, or set
   `ANSIBLE_VAULT_PASSWORD_FILE`.)
5. Run it:

       ./run setup

## Upgrading

Commit, then `./run setup` again. It builds a wheel from the commit
`coulomb_version` names (`HEAD` by default; only committed code is deployed),
installs it next to the running release, backs up if backups are on, and
switches. The last three releases are kept; to go back, set `coulomb_version`
to the older commit and run it again.

A restart pauses web-push notifications until each person opens the app
again (their account keys are held only in memory), so upgrade when that's
least in the way.

## Other commands

    ./run setup -t caddy           only one part: base, backup, coulomb or caddy
    ./run setup --check --diff     what would change, changing nothing
    ./run setup -l HOST            one server of several
    ./run backup                   a backup now
    ./run ansible all -m ping      any other Ansible command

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

The age identity that can decrypt backups should live
somewhere other than the server. Give the backup bucket's key no
`deleteFiles` capability and add a lifecycle rule to the bucket to drop old
backups, so a stolen server can't erase them.

To restore, on a fresh server after `./run setup`:

    age -d -i identity.txt coulomb-….tar.gz.age > backup.tar.gz
    systemctl stop coulomb
    mv /var/lib/coulomb /var/lib/coulomb.old && mkdir -m 700 /var/lib/coulomb
    set -a; . /etc/coulomb/coulomb.env; set +a   # (the bucket's keys, for a deep backup)
    /opt/coulomb/current/bin/coulomb-serve restore backup.tar.gz --config /etc/coulomb/config.toml
    chown -R coulomb:coulomb /var/lib/coulomb && systemctl start coulomb

## Sites in B2

coulomb writes each published site's files to the bucket, and Caddy serves
`https://sites…/` from it, sending a folder's address on as its `index.html`
(B2 has no index pages; coulomb writes a small page at each folder's address
without its slash that sends it on). Downloads from B2 are free up to three times what
you store each month, and without limit through Cloudflare's CDN; set
`coulomb_cdn` and `coulomb_cdn_token` to have coulomb purge it on publish.
The bucket is where the sites' files live (see Backups).

## What isn't here yet

- PostgreSQL: the store is SQLite in `/var/lib/coulomb`.
- Apple and Firebase push: their files can be put on the server by hand and
  named through `coulomb_config_extra`.
- Firewall and SSH hardening, which most VPS images do their own way.
