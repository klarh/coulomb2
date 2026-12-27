"""The services as a serverless function (design C.L.2): AWS Lambda behind a
function URL or an API Gateway HTTP API (payload format 2.0), or anything
that hands over the same event shape.

The roles are stateless between requests: everything they keep is in the
store, so any number of instances can answer side by side. What a function
can't do well is wait: it's billed for the time a request is open, so the
push service's long-poll mailbox (`wait`) is capped short here (devices
then poll, or use a platform channel: Web Push, APNs, FCM). The web front
end and the aggregation roles keep state in memory and belong on a server.

Configured from the environment:

  COULOMB_PUBLIC_URL    where others reach this function (required)
  COULOMB_KEY           the server's signing key: a service.key file's bytes
                        in hex, 64 digits (Ed25519) or 74 (a key that names
                        its signatures, coulomb.crypto.key_file) (required;
                        the same on every instance; keep it in a secret)
  COULOMB_STORE         "postgres://..." (shared by every instance), or
                        "sqlite:///path" or "memory:" for trying it out
  COULOMB_ROLES         comma-separated (default: inbox,prekeys,sequencer,
                        witness,push,host)
  COULOMB_OPEN          "1": any identity listing this server may enroll
  COULOMB_OPEN_SIGNUP   "1": the content host takes anyone
  COULOMB_QUOTA_MB      bytes per site, in MB (default 1024)
  COULOMB_SIGNUPS_HOUR, COULOMB_SIGNUPS_SOURCE_DAY, COULOMB_BUDGET_MB
                        open sign-up bounds (100, 3, 0: as coulomb-serve's --signups-hour ...)
  COULOMB_SITES_URL     the sites' own address (with COULOMB_SITES_S3)
  COULOMB_SITES_S3      https://ENDPOINT/BUCKET[/PREFIX]: the sites in object
                        storage (keys in COULOMB_S3_KEY, COULOMB_S3_SECRET)
  COULOMB_WAIT_MAX_MS   the longest a mailbox `wait` holds a request
                        (default 5000)
  COULOMB_APNS_KEY      an APNs auth key (the .p8's text), with
                        COULOMB_APNS_KEY_ID, COULOMB_APNS_TEAM, COULOMB_APNS_TOPIC
  COULOMB_FCM_ACCOUNT   a Firebase service account's key (its JSON)

    handler = coulomb.serverless.handler   # (the function's entry point)
"""

from __future__ import annotations

import base64
import os

from .crypto import SigningKey
from .kv import open_kv
from .loopback import LoopFetcher
from .serve import (
    ROLES,
    _cdn,
    make_roles,
    peer_headers,
    platform_senders,
    respond,
    server_info,
    sites_bucket,
)
from .services import Push, now_ms

WAIT_MAX_MS = 5_000  # (a function is billed while a request is open)

_roles: dict | None = None  # (built once per instance, on its first request)
_info: dict | None = None


def roles_from_env(env=os.environ) -> tuple[dict, dict]:
    """(the roles, what /.well-known/coulomb.json says), from the environment."""
    public = env.get("COULOMB_PUBLIC_URL", "")
    if not public:
        raise RuntimeError("COULOMB_PUBLIC_URL is required")
    public = public if public.endswith("/") else public + "/"
    raw = env.get("COULOMB_KEY", "")
    try:
        key = SigningKey.from_file(bytes.fromhex(raw))
    except ValueError:
        raise RuntimeError("COULOMB_KEY must be the server's signing key: a service.key file's bytes in hex "
                           "(64 digits, or 74 for a key that names its signatures)") from None
    names = tuple(r.strip() for r in env.get("COULOMB_ROLES", ",".join(ROLES)).split(",") if r.strip())
    unknown = set(names) - set(ROLES)
    if unknown:
        raise RuntimeError(f"COULOMB_ROLES: these run on a server, not here: {', '.join(sorted(unknown))}")
    kv = open_kv(env.get("COULOMB_STORE", "memory:"), now_ms)
    fetcher = LoopFetcher({}, public)
    bucket = sites_bucket(env["COULOMB_SITES_S3"], env.get("COULOMB_SITES_S3_REGION", "auto")) \
        if env.get("COULOMB_SITES_S3") else None
    is_open = env.get("COULOMB_OPEN") == "1"
    roles = make_roles(key, kv, fetcher, names, (), is_open, public_url=public,
                       quota=int(env.get("COULOMB_QUOTA_MB", "1024")) * 1024 * 1024,
                       open_signup=env.get("COULOMB_OPEN_SIGNUP") == "1",
                       signups_hour=int(env.get("COULOMB_SIGNUPS_HOUR", "100")),
                       signups_source_day=int(env.get("COULOMB_SIGNUPS_SOURCE_DAY", "3")),
                       budget=int(env.get("COULOMB_BUDGET_MB", "0")) * 1024 * 1024 or None,
                       sites_url=env.get("COULOMB_SITES_URL") or None, bucket=bucket,
                       cdn=_cdn(env.get("COULOMB_CDN"), background=False),  # (a function's threads stop with it)
                       platforms=platform_senders(env.get("COULOMB_APNS_KEY"), env.get("COULOMB_APNS_KEY_ID"),
                                                  env.get("COULOMB_APNS_TEAM"), env.get("COULOMB_APNS_TOPIC"),
                                                  env.get("COULOMB_FCM_ACCOUNT")))
    fetcher.roles = roles
    push = roles.get("/push")
    if isinstance(push, Push):
        push.wait_max_ms = int(env.get("COULOMB_WAIT_MAX_MS", str(WAIT_MAX_MS)))
    return roles, server_info(roles, public, is_open)


def handler(event: dict, context=None) -> dict:
    """One HTTP request (payload format 2.0) -> the response."""
    global _roles, _info
    if _roles is None:
        _roles, _info = roles_from_env()
    http = (event.get("requestContext") or {}).get("http") or {}
    method = http.get("method") or event.get("httpMethod") or "GET"
    path = event.get("rawPath") or event.get("path") or "/"
    query = event.get("rawQueryString") or ""
    body = event.get("body") or b""
    if isinstance(body, str):
        body = base64.b64decode(body) if event.get("isBase64Encoded") else body.encode()
    headers = peer_headers(event.get("headers") or {}, http.get("sourceIp"))  # (the API gateway's)
    status, out_headers, out = respond(_roles, method, path + ("?" + query if query else ""), body, headers,
                                       info=_info)
    return {"statusCode": status, "headers": out_headers, "isBase64Encoded": True,
            "body": base64.b64encode(out).decode()}
