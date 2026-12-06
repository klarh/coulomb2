"""The services as a serverless function (coulomb/serverless.py): one event in,
one response out, the roles built from the environment once per instance."""

import base64
import json

import pytest

from coulomb import serverless
from coulomb.crypto import SigningKey
from coulomb.services import call


@pytest.fixture
def fn(monkeypatch):
    key = SigningKey.generate()
    env = {"COULOMB_PUBLIC_URL": "https://fn.example", "COULOMB_KEY": key.seed.hex(), "COULOMB_STORE": "memory:",
           "COULOMB_OPEN_SIGNUP": "1", "COULOMB_WAIT_MAX_MS": "50"}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(serverless, "_roles", None)
    return key


def event(method, path, body=b"", query=""):
    return {"version": "2.0", "rawPath": path, "rawQueryString": query, "headers": {"Content-Type": "application/cbor"},
            "requestContext": {"http": {"method": method}}, "isBase64Encoded": True,
            "body": base64.b64encode(body).decode()}


def net(url, body):
    """A service call, through the function as its HTTP front would hand it over."""
    out = serverless.handler(event("POST", "/" + url.removeprefix("https://fn.example/"), body))
    assert out["statusCode"] == 200
    return base64.b64decode(out["body"])


def test_well_known_and_a_service_call(fn):
    out = serverless.handler(event("GET", "/.well-known/coulomb.json"))
    info = json.loads(base64.b64decode(out["body"]))
    assert out["statusCode"] == 200 and {"inbox", "push", "host"} <= set(info["roles"]) and info["signup"] == "open"
    push = {"url": "https://fn.example/push/", "key": fn.public}
    token = call(net, push, "register", {"channel": {"kind": "mailbox", "id": b"m" * 16}})
    assert call(net, push, "wait", {"id": b"m" * 16, "timeout": 25_000}) is False  # (capped short: 50 ms)
    assert call(net, push, "wake", {"token": token}) is True
    assert call(net, push, "wait", {"id": b"m" * 16, "timeout": 25_000}) is True


def test_bad_environment(monkeypatch):
    monkeypatch.setattr(serverless, "_roles", None)
    with pytest.raises(RuntimeError, match="COULOMB_KEY"):
        serverless.roles_from_env({"COULOMB_PUBLIC_URL": "https://x/", "COULOMB_KEY": "nope"})
    with pytest.raises(RuntimeError, match="run on a server"):
        serverless.roles_from_env({"COULOMB_PUBLIC_URL": "https://x/", "COULOMB_KEY": "00" * 32,
                                   "COULOMB_ROLES": "inbox,heads"})
