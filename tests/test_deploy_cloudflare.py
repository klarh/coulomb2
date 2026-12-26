"""The deploy's lookups and Cloudflare set-up (deploy/library), against fakes of the two APIs:
what's asked of B2 rather than copied, and a zone set up for the sites with coulomb's rules only,
the zone's own left as they are, again changing nothing, the server's token only purging."""

import base64
import importlib.util
import json
import re
import uuid
from pathlib import Path

import pytest

from coulomb.host import SITE_HEADERS

LIB = Path(__file__).resolve().parent.parent / "deploy" / "library"
CSP = SITE_HEADERS["Content-Security-Policy"]


def load(name):
    spec = importlib.util.spec_from_file_location(name, LIB / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cf, b2 = load("cloudflare_sites"), load("b2_bucket")


class FakeCloudflare:
    """Zones, DNS records, phase entrypoint rulesets and purges, as far as the module uses them;
    each token: what it may do ("setup" or "purge")."""

    def __init__(self, tokens):
        self.tokens = tokens
        self.zones = {"z1": "example.com"}
        self.dns = {}
        self.rulesets = {}  # phase: {"id", "rules"}
        self.purged, self.writes = [], []

    def __call__(self, method, url, headers, body):
        role = self.tokens.get(headers["Authorization"].removeprefix("Bearer "), "").split()
        path = url.removeprefix(cf.API)
        data = json.loads(body) if body else None
        if method != "GET":
            self.writes.append((method, path))

        def ok(result):
            return 200, json.dumps({"success": True, "result": result}).encode()

        def no(status, msg):
            return status, json.dumps({"success": False, "errors": [{"code": status, "message": msg}]}).encode()

        if m := re.fullmatch(r"/zones/(\w+)/purge_cache", path):
            if "purge" not in role:
                return no(403, "Authentication error")
            self.purged += data["files"]
            return ok({"id": m.group(1)})
        if "setup" not in role:
            return no(403, "Authentication error")
        if m := re.fullmatch(r"/zones\?name=(.+)", path):
            return ok([{"id": z, "name": n} for z, n in self.zones.items() if n == m.group(1)])
        if m := re.fullmatch(r"/zones/(\w+)", path):
            return ok({"id": m.group(1), "name": self.zones[m.group(1)]}) if m.group(1) in self.zones else no(404, "no")
        if m := re.fullmatch(r"/zones/z1/dns_records(?:\?(?:name=([^&]+))?.*)?", path):
            if method == "GET":
                return ok([r for r in self.dns.values() if m.group(1) in (None, r["name"])])
            rid = uuid.uuid4().hex
            self.dns[rid] = {**data, "id": rid}
            return ok(self.dns[rid])
        if m := re.fullmatch(r"/zones/z1/dns_records/(\w+)", path):
            if method == "DELETE":
                del self.dns[m.group(1)]
                return ok({"id": m.group(1)})
            self.dns[m.group(1)] = {**data, "id": m.group(1)}
            return ok(self.dns[m.group(1)])
        if m := re.fullmatch(r"/zones/z1/rulesets/phases/(\w+)/entrypoint", path):
            if method == "GET":
                return ok(self.rulesets[m.group(1)]) if m.group(1) in self.rulesets else no(404, "none")
            self.rulesets[m.group(1)] = {"id": uuid.uuid4().hex, "rules": [self._rule(r) for r in data["rules"]]}
            return ok(self.rulesets[m.group(1)])
        if m := re.fullmatch(r"/zones/z1/rulesets/(\w+)/rules(?:/(\w+))?", path):
            rs = next(r for r in self.rulesets.values() if r["id"] == m.group(1))
            if method == "DELETE":
                rs["rules"] = [r for r in rs["rules"] if r["id"] != m.group(2)]
            elif m.group(2) is None:
                rs["rules"].append(self._rule(data))
            else:
                i = next(i for i, r in enumerate(rs["rules"]) if r["id"] == m.group(2))
                rs["rules"][i] = {**self._rule(data), "id": m.group(2)}
            return ok(rs)
        return no(400, f"unexpected {method} {path}")

    @staticmethod
    def _rule(r):  # (as Cloudflare keeps a rule: an id, a version, its defaults)
        out = {"version": "1", "enabled": True, **json.loads(json.dumps(r)), "id": uuid.uuid4().hex}
        if r.get("action") == "set_cache_settings":
            out["action_parameters"] = {**r["action_parameters"], "edge_ttl": {"mode": "respect_origin"}}
        return out


PARAMS = {"token": "S", "purge_token": "P", "host": "sites.example.com", "bucket": "my-sites",
          "download_host": "f005.backblazeb2.com", "csp": CSP, "zone": ""}


CADDY = {**PARAMS, "front": False, "app_host": "social.example.com"}


@pytest.fixture
def api():
    return FakeCloudflare({"S": "setup", "P": "purge"})


def test_a_zone_set_up_for_the_sites(api):
    api.dns["a"] = {"id": "a", "type": "A", "name": "sites.example.com", "content": "203.0.113.5", "proxied": False}
    api.dns["b"] = {"id": "b", "type": "AAAA", "name": "sites.example.com", "content": "2001:db8::5", "proxied": False}
    api.dns["c"] = {"id": "c", "type": "A", "name": "social.example.com", "content": "203.0.113.5", "proxied": False}
    theirs = {"id": "x", "ref": "mine", "expression": "true", "action": "rewrite", "enabled": True,
              "action_parameters": {"headers": {"X-Mine": {"operation": "set", "value": "1"}}}}
    api.rulesets["http_response_headers_transform"] = {"id": "rs1", "rules": [theirs]}

    out = cf.run(PARAMS, check=False, request=api)
    assert out["zone"] == "z1" and out["zone_name"] == "example.com" and out["changed"]
    assert api.purged == ["https://sites.example.com/.coulomb-purge-check"]  # (the server's token: it purges)
    names = {(r["type"], r["name"]): r for r in api.dns.values()}
    assert names[("CNAME", "sites.example.com")]["content"] == "f005.backblazeb2.com"
    assert names[("CNAME", "sites.example.com")]["proxied"] and ("AAAA", "sites.example.com") not in names
    assert ("A", "social.example.com") in names  # (the app's name: not ours)

    rules = {r["ref"]: r for rs in api.rulesets.values() for r in rs["rules"]}
    assert theirs in api.rulesets["http_response_headers_transform"]["rules"]  # (the zone's own: kept)
    slug = "coulomb_sites_sites_example_com"
    folder, file = rules[slug + "_folder"], rules[slug + "_file"]
    assert 'ends_with(http.request.uri.path, "/")' in folder["expression"] and "not ends_with" in file["expression"]
    assert folder["action_parameters"]["uri"]["path"]["expression"] == \
        'concat("/file/my-sites", http.request.uri.path, "index.html")'
    headers = rules[slug + "_headers"]["action_parameters"]["headers"]
    assert headers["Content-Security-Policy"]["value"] == CSP and headers["X-Content-Type-Options"]["value"] == "nosniff"
    assert headers["Access-Control-Allow-Origin"]["value"] == "*" and headers["x-bz-file-name"] == {"operation": "remove"}
    assert rules[slug + "_cache"]["action_parameters"]["cache"] is True
    assert rules[slug + "_tls"]["action_parameters"] == {"ssl": "strict"}
    assert all('http.host eq "sites.example.com"' in r["expression"] for k, r in rules.items() if k != "mine")

    api.writes.clear()
    again = cf.run(PARAMS, check=False, request=api)  # (Cloudflare's own defaults on a rule: still the same)
    assert not again["changed"] and again["actions"] == [] and api.writes == [("POST", "/zones/z1/purge_cache")]

    rules[slug + "_headers"]["action_parameters"]["headers"]["Content-Security-Policy"]["value"] = "changed by hand"
    rules[slug + "_cache"]["enabled"] = False
    fixed = cf.run(PARAMS, check=False, request=api)
    assert sorted(fixed["actions"]) == [f"http_request_cache_settings: updated {slug}_cache",
                                        f"http_response_headers_transform: updated {slug}_headers"]
    rules = {r["ref"]: r for rs in api.rulesets.values() for r in rs["rules"]}
    assert rules[slug + "_headers"]["action_parameters"]["headers"]["Content-Security-Policy"]["value"] == CSP
    assert rules[slug + "_cache"]["enabled"]


def test_check_mode_says_what_and_changes_nothing(api):
    api.dns["a"] = {"id": "a", "type": "A", "name": "sites.example.com", "content": "203.0.113.5", "proxied": True}
    out = cf.run(PARAMS, check=True, request=api)
    assert out["changed"] and any(a.startswith("DNS: A sites.example.com") for a in out["actions"])
    assert len([a for a in out["actions"] if "created" in a]) == 4
    assert api.writes == [("POST", "/zones/z1/purge_cache")] and api.rulesets == {}


def test_the_tokens(api):
    with pytest.raises(cf.CloudflareError, match="same token"):
        cf.run({**PARAMS, "purge_token": "S"}, check=False, request=api)
    api.tokens["P"] = "none"
    with pytest.raises(cf.CloudflareError, match="coulomb_cdn_token can't purge"):
        cf.run(PARAMS, check=False, request=api)
    assert api.rulesets == {} and api.dns == {}  # (nothing set up for a server that couldn't purge)
    api.tokens["P"] = "purge setup"  # (one that can do more than purge: said)
    out = cf.run(PARAMS, check=True, request=api)
    assert out["warnings"] and "Cache Purge only" in out["warnings"][0]
    api.purged.clear()
    cf.run({**CADDY, "purge_token": ""}, check=False, request=api, resolver=lambda h: [("A", "203.0.113.5")])
    assert api.purged == []  # (no CDN: no token to check)


def test_the_zone(api):
    assert cf.run({**PARAMS, "zone": "z1"}, check=True, request=api)["zone"] == "z1"
    api.zones["z2"] = "other.org"
    with pytest.raises(cf.CloudflareError, match="not one sites.example.com is in"):
        cf.run({**PARAMS, "zone": "z2"}, check=False, request=api)
    with pytest.raises(cf.CloudflareError, match="no zone"):
        cf.run({**PARAMS, "host": "sites.elsewhere.net"}, check=False, request=api)


class FakeB2:
    def __init__(self, buckets=("my-sites",), kind="allPublic", can_list=True, caps=("listBuckets", "readFiles"),
                 **more):
        self.buckets, self.kind, self.can_list, self.caps = list(buckets), kind, can_list, list(caps)
        self.more = more  # (the bucket's corsRules, fileLockConfiguration, lifecycleRules)

    def __call__(self, method, url, headers, body):
        if url == b2.AUTH:
            assert base64.b64decode(headers["Authorization"].removeprefix("Basic ")) == b"005kid:secret"
            return 200, json.dumps({"accountId": "acc", "authorizationToken": "tok", "apiInfo": {"storageApi": {
                "apiUrl": "https://api005.backblazeb2.com", "downloadUrl": "https://f005.backblazeb2.com",
                "s3ApiUrl": "https://s3.us-east-005.backblazeb2.com",
                "allowed": {"buckets": [{"id": "b" + n, "name": n} for n in self.buckets] or None,
                            "capabilities": self.caps}}}}).encode()
        assert url == "https://api005.backblazeb2.com/b2api/v3/b2_list_buckets" and headers["Authorization"] == "tok"
        if not self.can_list:
            return 401, b'{"code": "unauthorized", "message": "no"}'
        name = json.loads(body)["bucketName"]
        return 200, json.dumps({"buckets": [{"bucketName": name, "bucketType": self.kind, "corsRules": [],
                                             **self.more}]}).encode()


KEY = {"key_id": "005kid", "key": "secret"}


def test_b2_says_the_bucket_its_region_and_download_host():
    out = b2.look({**KEY, "want": "public"}, request=FakeB2())
    assert (out["bucket"], out["region"], out["download_host"]) == ("my-sites", "us-east-005", "f005.backblazeb2.com")
    assert out["type"] == "allPublic" and not out["warnings"]
    assert b2.look({**KEY, "bucket": "my-sites", "region": "us-east-005"}, request=FakeB2())["bucket"] == "my-sites"


def test_b2_catches_settings_copied_wrong():
    with pytest.raises(b2.B2Error, match="is for my-sites, not my-site"):
        b2.look({**KEY, "bucket": "my-site"}, request=FakeB2())
    with pytest.raises(b2.B2Error, match="region is us-east-005, not us-west-004"):
        b2.look({**KEY, "region": "us-west-004"}, request=FakeB2())
    with pytest.raises(b2.B2Error, match="allPrivate, it should be allPublic"):
        b2.look({**KEY, "want": "public"}, request=FakeB2(kind="allPrivate"))
    with pytest.raises(b2.B2Error, match="isn't limited to one bucket"):
        b2.look(KEY, request=FakeB2(buckets=()))
    assert b2.look({**KEY, "bucket": "any"}, request=FakeB2(buckets=()))["bucket"] == "any"  # (named: fine)
    out = b2.look({**KEY, "want": "private"}, request=FakeB2(can_list=False))
    assert out["type"] is None and "isn't checked" in out["warnings"][0]


def test_setup_asks_rather_than_copies():
    """The playbook takes B2's answers over the settings, hands the module coulomb's own sandbox,
    and keeps the setup token off the server (its environment, its config)."""
    deploy = LIB.parent
    setup = (deploy / "setup.yml").read_text()
    assert "b2_bucket:" in setup and "cloudflare_sites:" in setup and 'csp: "{{ coulomb_site_csp }}"' in setup
    tasks = setup.split("    - name: ")
    local = [t for t in tasks if "delegate_to: localhost" in t]
    assert len(local) >= 6 and all("become: false" in t for t in local)
    for f in [deploy / "vars" / "coulomb.yml", *deploy.glob("roles/**/*.j2"), *deploy.glob("roles/**/*.yml")]:
        assert "coulomb_cloudflare_token" not in f.read_text(), f


def test_b2_says_what_the_readme_asks_of_a_bucket():
    sharing = [{"allowedOrigins": ["*"], "allowedOperations": ["s3_head", "s3_get"]}]
    assert "no CORS rule" in b2.look({**KEY, "cors": True}, request=FakeB2())["warnings"][0]
    assert not b2.look({**KEY, "cors": True}, request=FakeB2(corsRules=sharing))["warnings"]
    backups = {**KEY, "bucket": "my-sites", "want": "private", "lock": True, "folder": "coulomb.example.com"}
    said = b2.look(backups, request=FakeB2(kind="allPrivate", fileLockConfiguration={
        "isClientAuthorizedToRead": True, "value": {"isFileLockEnabled": False}}))["warnings"]
    assert any("no Object Lock" in w for w in said) and any("no lifecycle rule for coulomb.example.com/" in w for w in said)
    assert not b2.look(backups, request=FakeB2(kind="allPrivate", fileLockConfiguration={
        "isClientAuthorizedToRead": True, "value": {"isFileLockEnabled": True}}, lifecycleRules=[
        {"fileNamePrefix": "coulomb.example.com/", "daysFromHidingToDeleting": 1}]))["warnings"]


def test_back_to_caddy_is_only_a_setting(api):
    """coulomb_sites_front back to caddy: the sites' name points at this host again, as the app's
    name does (its addresses, proxied as it is), and coulomb's rules come out; nothing else moves."""
    api.dns["app"] = {"id": "app", "type": "A", "name": "social.example.com", "content": "203.0.113.5", "proxied": False}
    api.dns["app6"] = {"id": "app6", "type": "AAAA", "name": "social.example.com", "content": "2001:db8::5",
                       "proxied": False}
    theirs = {"id": "x", "ref": "mine", "expression": "true", "action": "set_cache_settings", "enabled": True,
              "action_parameters": {"cache": False}}
    api.rulesets["http_request_cache_settings"] = {"id": "rs1", "rules": [theirs]}
    cf.run(PARAMS, check=False, request=api)  # (to Cloudflare)
    assert [r["type"] for r in api.dns.values() if r["name"] == "sites.example.com"] == ["CNAME"]

    seen = cf.run(CADDY, check=True, request=api)
    assert "DNS: removed CNAME sites.example.com → f005.backblazeb2.com" in seen["actions"]
    assert [r["type"] for r in api.dns.values() if r["name"] == "sites.example.com"] == ["CNAME"]  # (check: as it was)

    back = cf.run(CADDY, check=False, request=api)
    assert back["changed"] and not back["warnings"]
    sites = sorted((r["type"], r["content"], r["proxied"]) for r in api.dns.values() if r["name"] == "sites.example.com")
    assert sites == [("A", "203.0.113.5", False), ("AAAA", "2001:db8::5", False)]
    left = [r["ref"] for rs in api.rulesets.values() for r in rs["rules"]]
    assert left == ["mine"]  # (coulomb's out; the zone's own kept)
    assert cf.run(CADDY, check=False, request=api)["actions"] == []  # (again: nothing)

    cf.run(PARAMS, check=False, request=api)  # (and to Cloudflare once more: a setting, again)
    assert [r["type"] for r in api.dns.values() if r["name"] == "sites.example.com"] == ["CNAME"]


def test_back_to_caddy_leaves_a_name_pointed_elsewhere(api):
    api.dns["s"] = {"id": "s", "type": "A", "name": "sites.example.com", "content": "198.51.100.9", "proxied": True}
    out = cf.run(CADDY, check=False, request=api, resolver=lambda h: [("A", "203.0.113.5")])
    assert out["actions"] == [] and "points somewhere other than this host (198.51.100.9)" in out["warnings"][0]
    assert api.dns["s"]["content"] == "198.51.100.9"


def test_caddy_front_names_the_sites_for_this_host(api):
    """No record for the sites' name yet (a first set-up): this host's, from DNS for an app's name
    in a zone the token can't read."""
    out = cf.run(CADDY | {"app_host": "app.other.net"}, check=False, request=api,
                 resolver=lambda h: [("A", "203.0.113.7")] if h == "app.other.net" else [])
    assert out["actions"] == ["DNS: added A sites.example.com → 203.0.113.7"]
    with pytest.raises(cf.CloudflareError, match="no address for nowhere.net"):
        api.dns.clear()
        cf.run(CADDY | {"app_host": "nowhere.net"}, check=False, request=api, resolver=lambda h: [])


def test_missing_arguments_stop_it_before_any_call(api):
    with pytest.raises(cf.CloudflareError, match="missing app_host"):
        cf.run({**CADDY, "app_host": ""}, check=False, request=api)
    with pytest.raises(cf.CloudflareError, match="missing bucket, download_host"):
        cf.run({**PARAMS, "bucket": "", "download_host": ""}, check=False, request=api)
    assert api.writes == [] and api.purged == []


dns = load("dns_check")


def test_the_names_point_at_this_server():
    table = {"social.example.com": ["203.0.113.5"], "sites.example.com": ["198.51.100.9"],
             "ssh.example.com": ["203.0.113.5"]}
    look = lambda h: table.get(h, [])
    here = {"server_addresses": ["10.0.0.4", "fe80::1%eth0"], "connect_host": "ssh.example.com"}
    assert dns.check({**here, "names": ["social.example.com"]}, look) == []  # (as Ansible reached it: NAT)
    wrong = dns.check({**here, "names": ["social.example.com", "sites.example.com", "new.example.com"]}, look)
    assert len(wrong) == 2 and "sites.example.com points at 198.51.100.9, not this server" in wrong[0]
    assert "new.example.com doesn't resolve" in wrong[1]
    known = {"sites.example.com": ["203.0.113.5"]}  # (proxied: Cloudflare says where to)
    assert dns.check({**here, "names": ["sites.example.com"], "known": known}, look) == []


def test_a_new_app_name_gets_the_servers_public_addresses(api):
    out = cf.run({**CADDY, "server_addresses": ["10.0.0.4", "1.2.3.4", "2606:4700::6", "fe80::1%eth0",
                                                "198.51.100.1", "ssh.example.com", ""]},
                 check=False, request=api, resolver=lambda h: [])  # (only the public ones)
    made = sorted((r["type"], r["name"], r["content"], r["proxied"]) for r in api.dns.values())
    assert made == [("A", "sites.example.com", "1.2.3.4", False), ("A", "social.example.com", "1.2.3.4", False),
                    ("AAAA", "sites.example.com", "2606:4700::6", False),
                    ("AAAA", "social.example.com", "2606:4700::6", False)]
    assert out["records"] == {"social.example.com": ["1.2.3.4", "2606:4700::6"],
                              "sites.example.com": ["1.2.3.4", "2606:4700::6"]}
    assert not cf.run(CADDY, check=False, request=api)["changed"]  # (there now: left as it is)
