#!/usr/bin/python
"""Cloudflare in front of a B2 bucket of published sites (deploy/README.md, "Sites through
Cloudflare"): what this module sets in the zone of the sites' name, with a token that can.

    rules, each marked as coulomb's (its `ref`), so the zone's other rules are left as they are:
      - the address rewritten to the bucket's (a folder's to its index.html)
      - the headers coulomb serves sites with (its sandbox, nosniff, CORS), B2's own taken off
      - cached at the edge as the bucket's Cache-Control says (coulomb purges what changes)
      - TLS to the bucket checked (Full, strict), for the sites' name only
    then, the rules in place, DNS: the sites' name a proxied CNAME to the bucket's download host
    (an A/AAAA/CNAME it had replaced).

The app's name, too, if the token's zones hold it and it has no record yet: pointed at the
server's public addresses. And it says where both names point as Cloudflare has them (`records`:
a proxied name's origin, which DNS doesn't show), for the check that they're this server.

With `front: false` (this host's Caddy serves the sites' name) it goes back: the name pointed at
this host as the app's name is (its addresses, proxied or not as the app's are), if it pointed at
the bucket or nowhere, and coulomb's rules for it taken out. So changing coulomb_sites_front is all
a move either way takes.

It also finds the zone (by the name, or checks the one given), and checks the other token, the
one the server keeps, can purge the zone (a purge of a path that isn't there). Check mode reads
and reports, and changes nothing.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

API = "https://api.cloudflare.com/client/v4"
PHASES = ("http_request_transform", "http_response_headers_transform", "http_request_cache_settings",
          "http_config_settings")
B2_HEADERS = ("x-bz-file-name", "x-bz-file-id", "x-bz-content-sha1", "x-bz-upload-timestamp")
CHECK_PATH = ".coulomb-purge-check"  # (purged to see the token can: never a file)


class CloudflareError(Exception):
    pass


def urllib_request(method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


class Api:
    def __init__(self, token: str, request=urllib_request):
        self.headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        self.request = request

    def call(self, method: str, path: str, body=None, missing_ok: bool = False):
        status, out = self.request(method, API + path, self.headers,
                                   json.dumps(body).encode() if body is not None else None)
        if missing_ok and status == 404:
            return None
        try:
            got = json.loads(out or b"{}")
        except ValueError:
            got = {}
        if status >= 300 or not got.get("success", False):
            errs = "; ".join(f"{e.get('code')}: {e.get('message')}" for e in got.get("errors") or []) or out[:200]
            raise CloudflareError(f"{method} {path.split('?')[0]}: HTTP {status}: {errs}")
        return got.get("result")


def slug(host: str) -> str:
    return "".join(c if c.isalnum() else "_" for c in host.lower())


def rules(host: str, bucket: str, csp: str) -> dict[str, list[dict]]:
    """Each phase's rules for the sites' name, by ref."""
    on = f'http.host eq "{host}"'
    folder = 'ends_with(http.request.uri.path, "/")'
    ref = f"coulomb_sites_{slug(host)}"
    return {
        "http_request_transform": [
            {"ref": ref + "_folder", "description": f"coulomb: {host}/…/ is its index.html in the bucket",
             "expression": f"({on} and {folder})", "action": "rewrite",
             "action_parameters": {"uri": {"path": {
                 "expression": f'concat("/file/{bucket}", http.request.uri.path, "index.html")'}}}},
            {"ref": ref + "_file", "description": f"coulomb: {host}/… is a file in the bucket",
             "expression": f"({on} and not {folder})", "action": "rewrite",
             "action_parameters": {"uri": {"path": {"expression": f'concat("/file/{bucket}", http.request.uri.path)'}}}},
        ],
        "http_response_headers_transform": [
            {"ref": ref + "_headers", "description": f"coulomb: {host} as coulomb serves sites (a sandbox)",
             "expression": f"({on})", "action": "rewrite",
             "action_parameters": {"headers": {
                 "Content-Security-Policy": {"operation": "set", "value": csp},
                 "X-Content-Type-Options": {"operation": "set", "value": "nosniff"},
                 "Access-Control-Allow-Origin": {"operation": "set", "value": "*"},
                 **{h: {"operation": "remove"} for h in B2_HEADERS}}}},
        ],
        "http_request_cache_settings": [
            {"ref": ref + "_cache", "description": f"coulomb: {host} cached as the bucket says (coulomb purges)",
             "expression": f"({on})", "action": "set_cache_settings", "action_parameters": {"cache": True}},
        ],
        "http_config_settings": [
            {"ref": ref + "_tls", "description": f"coulomb: {host} to the bucket over checked TLS",
             "expression": f"({on})", "action": "set_config", "action_parameters": {"ssl": "strict"}},
        ],
    }


def holds(have, want) -> bool:
    """Does `have` (as Cloudflare returns it: with its own defaults) say all `want` says?"""
    if isinstance(want, dict):
        return isinstance(have, dict) and all(holds(have.get(k), v) for k, v in want.items())
    return have == want


def find_zone(api: Api, host: str, zone: str = "") -> tuple[str, str]:
    """(id, name) of the zone the sites' name is in: the one given, checked, else looked up."""
    if zone:
        got = api.call("GET", f"/zones/{zone}")
        name = got["name"]
        if not (host == name or host.endswith("." + name)):
            raise CloudflareError(f"zone {zone} is {name}, not one {host} is in")
        return zone, name
    labels = host.split(".")
    for i in range(len(labels) - 1):
        name = ".".join(labels[i:])
        got = api.call("GET", f"/zones?name={name}")
        if got:
            return got[0]["id"], got[0]["name"]
    raise CloudflareError(f"no zone this token can read holds {host}")


def ensure_rules(api: Api, zone: str, want: dict[str, list[dict]], check: bool) -> list[str]:
    done = []
    for phase in PHASES:
        rs = api.call("GET", f"/zones/{zone}/rulesets/phases/{phase}/entrypoint", missing_ok=True)
        if rs is None:
            done.append(f"{phase}: created with {', '.join(r['ref'] for r in want[phase])}")
            if not check:
                api.call("PUT", f"/zones/{zone}/rulesets/phases/{phase}/entrypoint", {"rules": want[phase]})
            continue
        have = {r.get("ref"): r for r in rs.get("rules") or []}
        for rule in want[phase]:
            old = have.get(rule["ref"])
            if old is None:
                done.append(f"{phase}: added {rule['ref']}")
                if not check:
                    api.call("POST", f"/zones/{zone}/rulesets/{rs['id']}/rules", rule)
            elif not holds(old, rule) or old.get("enabled") is False:
                done.append(f"{phase}: updated {rule['ref']}")
                if not check:
                    api.call("PATCH", f"/zones/{zone}/rulesets/{rs['id']}/rules/{old['id']}", {**rule, "enabled": True})
    return done


def ensure_dns(api: Api, zone: str, host: str, target: str, check: bool) -> list[str]:
    recs = [r for r in api.call("GET", f"/zones/{zone}/dns_records?name={host}&per_page=100") or []
            if r.get("name") == host and r.get("type") in ("A", "AAAA", "CNAME")]
    good = [r for r in recs if r["type"] == "CNAME" and r.get("content") == target and r.get("proxied")]
    if good:
        return []
    done = []
    keep, rest = (recs[0], recs[1:]) if recs else (None, [])
    for r in rest:  # (a CNAME can't sit beside others of the name)
        done.append(f"DNS: removed {r['type']} {host} → {r.get('content')}")
        if not check:
            api.call("DELETE", f"/zones/{zone}/dns_records/{r['id']}")
    rec = {"type": "CNAME", "name": host, "content": target, "proxied": True, "ttl": 1,
           "comment": "coulomb: published sites, from the bucket"}
    if keep is not None:
        done.append(f"DNS: {keep['type']} {host} → {keep.get('content')} is now a proxied CNAME → {target}")
        if not check:
            api.call("PUT", f"/zones/{zone}/dns_records/{keep['id']}", rec)
    else:
        done.append(f"DNS: added a proxied CNAME {host} → {target}")
        if not check:
            api.call("POST", f"/zones/{zone}/dns_records", rec)
    return done


def remove_rules(api: Api, zone: str, host: str, check: bool) -> list[str]:
    """coulomb's rules for the sites' name taken out (this host's Caddy serves it again)."""
    done, mark = [], f"coulomb_sites_{slug(host)}_"
    for phase in PHASES:
        rs = api.call("GET", f"/zones/{zone}/rulesets/phases/{phase}/entrypoint", missing_ok=True)
        for rule in (rs or {}).get("rules") or []:
            if str(rule.get("ref") or "").startswith(mark):
                done.append(f"{phase}: removed {rule['ref']}")
                if not check:
                    api.call("DELETE", f"/zones/{zone}/rulesets/{rs['id']}/rules/{rule['id']}")
    return done


def resolve(host: str) -> list[tuple[str, str]]:
    import socket

    try:
        got = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except OSError:
        return []
    return sorted({("AAAA" if fam == socket.AF_INET6 else "A", addr[0]) for fam, _, _, _, addr in got})


def app_addresses(api: Api, app_host: str, resolver=resolve) -> list[dict]:
    """Where the app's name points (its A and AAAA, and whether Cloudflare proxies them): from its
    zone if the token can read it, else as DNS answers (proxied names are in a zone it reads)."""
    try:
        zone, _ = find_zone(api, app_host)
        recs = [r for r in api.call("GET", f"/zones/{zone}/dns_records?name={app_host}&per_page=100") or []
                if r.get("name") == app_host and r.get("type") in ("A", "AAAA")]
        if recs:
            return [{"type": r["type"], "content": r["content"], "proxied": bool(r.get("proxied"))} for r in recs]
    except CloudflareError:
        pass
    return [{"type": t, "content": a, "proxied": False} for t, a in resolver(app_host)]


def public(addresses) -> list[dict]:
    """The server's addresses others can reach it at, as records (A, AAAA)."""
    import ipaddress

    out = []
    for a in addresses or []:
        try:
            ip = ipaddress.ip_address(str(a).split("%")[0])
        except ValueError:
            continue
        if ip.is_global and {"type": "AAAA" if ip.version == 6 else "A", "content": str(ip)} not in out:
            out.append({"type": "AAAA" if ip.version == 6 else "A", "content": str(ip)})
    return out


def ensure_app_dns(api: Api, app_host: str, server: list, check: bool) -> tuple[list[str], list[dict] | None]:
    """The app's name, if it's in a zone the token can read and has no record yet: pointed at the
    server's public addresses (not proxied: Caddy is its front). (what was done, its records as
    they are or will be: None if its zone isn't one the token reads)."""
    try:
        zone, _ = find_zone(api, app_host)
    except CloudflareError:
        return [], None
    recs = [r for r in api.call("GET", f"/zones/{zone}/dns_records?name={app_host}&per_page=100") or []
            if r.get("name") == app_host and r.get("type") in ("A", "AAAA", "CNAME")]
    if recs:
        return [], [{"type": r["type"], "content": r.get("content"), "proxied": bool(r.get("proxied"))} for r in recs]
    targets = [{**t, "proxied": False} for t in public(server)]
    if not targets:  # (nothing to make it from: the check that the names are this server's says so)
        return [], None
    done = []
    for t in targets:
        done.append(f"DNS: added {t['type']} {app_host} → {t['content']}")
        if not check:
            api.call("POST", f"/zones/{zone}/dns_records", {**t, "name": app_host, "ttl": 1,
                                                           "comment": "coulomb: the app, at this server"})
    return done, targets


def ensure_caddy_dns(api: Api, zone: str, host: str, app_host: str, check: bool,
                     resolver=resolve, app: list | None = None) -> tuple[list[str], list[str]]:
    """The sites' name pointed at this host, as the app's name is, if it points at the bucket (or
    nowhere); pointed anywhere else, it's left (and said)."""
    recs = [r for r in api.call("GET", f"/zones/{zone}/dns_records?name={host}&per_page=100") or []
            if r.get("name") == host and r.get("type") in ("A", "AAAA", "CNAME")]
    bucket = [r for r in recs if r["type"] == "CNAME" and str(r.get("content", "")).endswith(".backblazeb2.com")]
    app = [a for a in app or [] if a["type"] in ("A", "AAAA")] or app_addresses(api, app_host, resolver)
    if recs and not bucket:
        want = {(a["type"], a["content"]) for a in app}
        if all((r["type"], r.get("content")) in want or (r["type"] == "CNAME" and r.get("content") == app_host)
               for r in recs):
            return [], []
        where = ", ".join(str(r.get("content")) for r in recs)
        return [], [f"{host} points somewhere other than this host ({where}): left as it is"]
    targets = app
    if not targets:
        raise CloudflareError(f"no address for {app_host} to point {host} at")
    done = []
    for r in bucket:
        done.append(f"DNS: removed CNAME {host} → {r.get('content')}")
        if not check:
            api.call("DELETE", f"/zones/{zone}/dns_records/{r['id']}")
    for t in targets:
        done.append(f"DNS: added {t['type']} {host} → {t['content']}" + (" (proxied)" if t["proxied"] else ""))
        if not check:
            api.call("POST", f"/zones/{zone}/dns_records", {
                **t, "name": host, "ttl": 1, "comment": f"coulomb: published sites, served here as {app_host} is"})
    return done, []


def check_purge_token(purge: Api, zone: str, host: str) -> list[str]:
    """The server's token: can it purge the zone (a path that isn't there), and is it only that?"""
    try:
        purge.call("POST", f"/zones/{zone}/purge_cache", {"files": [f"https://{host}/{CHECK_PATH}"]})
    except CloudflareError as e:
        raise CloudflareError(f"coulomb_cdn_token can't purge the zone's cache ({e}): "
                              "give it Zone › Cache Purge › Purge for this zone") from None
    try:
        purge.call("GET", f"/zones/{zone}/dns_records?per_page=1")
    except CloudflareError:
        return []
    return [("coulomb_cdn_token can read the zone's DNS too: it's kept on the server, so give it "
             "Zone › Cache Purge only")]


def run(p: dict, check: bool, request=urllib_request, resolver=resolve) -> dict:
    """`front`: Cloudflare serves the bucket (rules, then DNS); else this host's Caddy serves the
    sites' name (DNS back to it, then the rules out). `purge_token` (the server's), if given, checked."""
    need = ("bucket", "download_host", "csp") if p.get("front", True) else ("app_host",)
    if missing := [k for k in need if not p.get(k)]:
        raise CloudflareError(f"missing {', '.join(missing)}")
    if p.get("purge_token") and p["token"] == p["purge_token"]:
        raise CloudflareError("coulomb_cloudflare_token and coulomb_cdn_token are the same token: the server's "
                              "should only purge (README, \"Sites through Cloudflare\")")
    api = Api(p["token"], request)
    zone, zone_name = find_zone(api, p["host"], p.get("zone") or "")
    warnings = check_purge_token(Api(p["purge_token"], request), zone, p["host"]) if p.get("purge_token") else []
    done, app = ensure_app_dns(api, p["app_host"], p.get("server_addresses") or [], check) if p.get("app_host") \
        else ([], None)
    records = {p["app_host"]: [a["content"] for a in app]} if app else {}
    if p.get("front", True):
        done += ensure_rules(api, zone, rules(p["host"], p["bucket"], p["csp"]), check)
        done += ensure_dns(api, zone, p["host"], p["download_host"], check)  # (once the rules are there)
    else:
        did, said = ensure_caddy_dns(api, zone, p["host"], p["app_host"], check, resolver, app)
        done += did
        warnings += said
        done += remove_rules(api, zone, p["host"], check)  # (once nothing sends the name through them)
        recs = [r for r in api.call("GET", f"/zones/{zone}/dns_records?name={p['host']}&per_page=100") or []
                if r.get("name") == p["host"] and r.get("type") in ("A", "AAAA")]
        if check and did:  # (as it will be)
            recs = app or []
        records[p["host"]] = [r["content"] for r in recs]
    return {"changed": bool(done), "zone": zone, "zone_name": zone_name, "actions": done, "warnings": warnings,
            "records": records}


def main():
    from ansible.module_utils.basic import AnsibleModule

    m = AnsibleModule(argument_spec={
        "token": {"type": "str", "required": True, "no_log": True},
        "purge_token": {"type": "str", "default": "", "no_log": True},
        "host": {"type": "str", "required": True},
        "app_host": {"type": "str", "default": ""},
        "server_addresses": {"type": "list", "elements": "str", "default": []},
        "front": {"type": "bool", "default": True},
        "bucket": {"type": "str", "default": ""},
        "download_host": {"type": "str", "default": ""},
        "csp": {"type": "str", "default": ""},
        "zone": {"type": "str", "default": ""},
    }, supports_check_mode=True)
    try:
        out = run(m.params, m.check_mode)
    except (CloudflareError, OSError, KeyError, TypeError) as e:
        m.fail_json(msg=f"Cloudflare: {e}")
    for w in out.pop("warnings"):
        m.warn(w)
    m.exit_json(**out)


if __name__ == "__main__":
    main()
