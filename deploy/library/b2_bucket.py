#!/usr/bin/python
"""What B2 says about a bucket and the key for it, so the deploy takes it from there rather than
from settings copied by hand: the key's bucket (a key limited to one names it), the region (in
its S3 endpoint), the download host (f00N.backblazeb2.com, what Cloudflare points at), whether
the bucket is public (or private), and what the key can do. Any of those the settings do give must
agree. And, as warnings, what the README asks of a bucket: the sites' CORS rule (`cors`), the
backups' Object Lock (`lock`) and a lifecycle rule for their folder (`folder`).
Reads only (check mode the same).
"""

from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.parse
import urllib.request

AUTH = "https://api.backblazeb2.com/b2api/v3/b2_authorize_account"


class B2Error(Exception):
    pass


def urllib_request(method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _json(status: int, out: bytes, what: str) -> dict:
    try:
        got = json.loads(out or b"{}")
    except ValueError:
        got = {}
    if status >= 300:
        raise B2Error(f"{what}: HTTP {status}: {got.get('code', '')} {got.get('message', out[:200])}".strip())
    return got


def look(p: dict, request=urllib_request) -> dict:
    basic = base64.b64encode(f"{p['key_id']}:{p['key']}".encode()).decode()
    auth = _json(*request("GET", AUTH, {"Authorization": f"Basic {basic}"}, None), f"the key {p['key_id']}")
    api = auth["apiInfo"]["storageApi"]
    allowed = api.get("allowed") or {}
    buckets = [b.get("name") for b in allowed.get("buckets") or [] if b.get("name")]
    bucket = p.get("bucket") or ""
    if bucket and buckets and bucket not in buckets:
        raise B2Error(f"the key {p['key_id']} is for {', '.join(buckets)}, not {bucket}")
    if not bucket:
        if len(buckets) != 1:
            raise B2Error(f"the key {p['key_id']} isn't limited to one bucket: name the bucket")
        bucket = buckets[0]
    m = re.fullmatch(r"https://s3\.([a-z0-9-]+)\.backblazeb2\.com/?", api.get("s3ApiUrl") or "")
    if m is None:
        raise B2Error(f"no region in B2's S3 endpoint {api.get('s3ApiUrl')!r}")
    region = m.group(1)
    if p.get("region") and p["region"] != region:
        raise B2Error(f"the bucket's region is {region}, not {p['region']}")
    out = {"bucket": bucket, "region": region, "download_host": urllib.parse.urlsplit(api["downloadUrl"]).netloc,
           "capabilities": sorted(allowed.get("capabilities") or []), "type": None, "cors": None, "warnings": []}
    status, body = request("POST", api["apiUrl"] + "/b2api/v3/b2_list_buckets",
                           {"Authorization": auth["authorizationToken"], "Content-Type": "application/json"},
                           json.dumps({"accountId": auth["accountId"], "bucketName": bucket}).encode())
    if status >= 300:  # (a key that can't list buckets: what it is goes unchecked)
        out["warnings"].append(f"the key {p['key_id']} can't list its bucket, so whether {bucket} is "
                               f"{p.get('want') or 'public or private'} isn't checked")
        return out
    found = [b for b in _json(status, body, "listing the bucket").get("buckets") or [] if b.get("bucketName") == bucket]
    if not found:
        raise B2Error(f"no bucket {bucket} for the key {p['key_id']}")
    out["type"], out["cors"] = found[0].get("bucketType"), found[0].get("corsRules") or []
    want = {"public": "allPublic", "private": "allPrivate"}.get(p.get("want") or "")
    if want and out["type"] != want:
        raise B2Error(f"the bucket {bucket} is {out['type']}, it should be {want} (B2's console, Bucket Settings)")
    say = out["warnings"].append
    if p.get("cors") and not any("*" in (r.get("allowedOrigins") or []) and
                                 any(o.startswith("s3_") for o in r.get("allowedOperations") or [])
                                 for r in out["cors"]):
        say(f"the bucket {bucket} has no CORS rule sharing it with all origins for the S3-compatible API "
            "(README, \"Sites in B2\")")
    lock = found[0].get("fileLockConfiguration") or {}
    if p.get("lock") and lock.get("isClientAuthorizedToRead") and not (lock.get("value") or {}).get("isFileLockEnabled"):
        say(f"the bucket {bucket} has no Object Lock: someone holding the server could remove backups "
            "(README, \"The backup bucket in B2\")")
    folder = (p.get("folder") or "").strip("/")
    if folder and not any(folder.startswith((r.get("fileNamePrefix") or "").rstrip("/")) and r.get("daysFromHidingToDeleting")
                          for r in found[0].get("lifecycleRules") or []):
        say(f"the bucket {bucket} has no lifecycle rule for {folder}/: old backups are kept for ever "
            "(README, \"The backup bucket in B2\")")
    return out


def main():
    from ansible.module_utils.basic import AnsibleModule

    m = AnsibleModule(argument_spec={
        "key_id": {"type": "str", "required": True},
        "key": {"type": "str", "required": True, "no_log": True},
        "bucket": {"type": "str", "default": ""},
        "region": {"type": "str", "default": ""},
        "want": {"type": "str", "default": "", "choices": ["", "public", "private"]},
        "cors": {"type": "bool", "default": False},
        "lock": {"type": "bool", "default": False},
        "folder": {"type": "str", "default": ""},
    }, supports_check_mode=True)
    try:
        out = look(m.params)
    except (B2Error, OSError, KeyError, TypeError) as e:
        m.fail_json(msg=f"B2: {e}")
    for w in out.pop("warnings"):
        m.warn(w)
    m.exit_json(changed=False, **out)


if __name__ == "__main__":
    main()
