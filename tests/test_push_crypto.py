"""The signatures platform push needs (ES256 for Web Push and APNs, RS256 for
FCM), pure Python, checked against RFC 6979 and against OpenSSL."""

import pytest

from coulomb import der, p256, rsa


def test_rfc6979_p256_sha256_sample():
    # RFC 6979 A.2.5, P-256 with SHA-256, message "sample"
    d = 0xC9AFA9D845BA75166B5C215767B1D6934E50C3DB36E89B127B8A622B120F6721
    pub = p256.public_key(d)
    assert pub[1:33].hex().upper() == "60FED4BA255A9D31C961EB74C6356D68C049B8923B61FA6CE669622E60F29FB6"
    assert pub[33:].hex().upper() == "7903FE1008B8BC99A41AE9E95628BC64F2F1B20C2D7E9F5177A3C294D4462299"
    sig = p256.sign(d, b"sample")
    assert sig[:32].hex().upper() == "EFD48B2AACB6A8FD1140DD9CD45E81D69D2C877B56AAF991C34D0EA84EAF3716"
    assert sig[32:].hex().upper() == "F7CB1C942D657C41D436C7A1B6E29F65F3E900DBB9AFF4064DC4AB2F843ACDA8"
    assert p256.verify(pub, b"sample", sig) and not p256.verify(pub, b"other", sig)


def test_against_openssl():
    crypto = pytest.importorskip("cryptography.hazmat.primitives")
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, padding
    from cryptography.hazmat.primitives.asymmetric import rsa as crsa
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

    pkcs8 = {"encoding": serialization.Encoding.PEM, "format": serialization.PrivateFormat.PKCS8,
             "encryption_algorithm": serialization.NoEncryption()}
    # an APNs-style .p8: EC P-256, PKCS #8
    k = ec.generate_private_key(ec.SECP256R1())
    kind, d = der.private_key(k.private_bytes(**pkcs8).decode())
    assert kind == "ec" and d == k.private_numbers().private_value
    sig = p256.sign(d, b"hello")
    k.public_key().verify(encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")),
                          b"hello", ec.ECDSA(hashes.SHA256()))  # (raises if it doesn't verify)
    assert p256.public_key(d) == k.public_key().public_bytes(serialization.Encoding.X962,
                                                             serialization.PublicFormat.UncompressedPoint)
    # a service account's RSA key, PKCS #8
    r = crsa.generate_private_key(public_exponent=65537, key_size=2048)
    kind, key = der.private_key(r.private_bytes(**pkcs8).decode())
    assert kind == "rsa" and key[0] == r.public_key().public_numbers().n
    sig = rsa.sign(key, b"token request")
    r.public_key().verify(sig, b"token request", padding.PKCS1v15(), hashes.SHA256())
    assert sig == r.sign(b"token request", padding.PKCS1v15(), hashes.SHA256())  # (deterministic: the same bytes)
    assert rsa.verify(key[0], key[1], b"token request", sig)
    assert crypto  # (imported for the skip)


def test_bad_keys():
    with pytest.raises(ValueError):
        der.private_key("no key here")
    with pytest.raises(ValueError):
        p256.public_key(0)


# --- the platform senders ----------------------------------------------------------------------------------

import base64 as _b64
import json as _json
import socket as _socket
import threading as _threading

from coulomb import platform_push as pp
from coulomb.crypto import SigningKey
from coulomb.kv import MemoryKV
from coulomb.services import Push, ServiceError, now_ms


def _unb64(s: str) -> bytes:
    return _b64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _jwt_parts(token: str):
    h, c, sig = token.split(".")
    return _json.loads(_unb64(h)), _json.loads(_unb64(c)), f"{h}.{c}".encode(), _unb64(sig)


def _service(*senders):
    push = Push(SigningKey.generate(), MemoryKV(now_ms))
    for s in senders:
        push.add(s)
    return push


def test_web_push_wakes_with_a_vapid_token():
    sent = []
    wp = pp.WebPush(b"s" * 32, "https://coulomb.example/", clock=lambda: 1_000_000.0,
                    request=lambda *a: (sent.append(a), (201, b""))[1])
    push = _service(wp)
    ep = "https://push.example.net/send/abc"
    tok = push.register({"args": {"channel": {"kind": "webpush", "endpoint": ep}}})
    assert push.wake({"args": {"token": tok}}) is True
    method, url, headers, body, _ = sent[0]
    assert headers["Topic"] == "wake"  # (a device away keeps only the newest)
    assert (method, url, body, headers["TTL"]) == ("POST", ep, b"", str(4 * 3600))
    t, k = headers["Authorization"].removeprefix("vapid t=").split(", k=")
    head, claims, signed, sig = _jwt_parts(t)
    assert head["alg"] == "ES256" and claims["aud"] == "https://push.example.net" and claims["exp"] > 1_000_000
    assert _unb64(k) == wp.public and p256.verify(wp.public, signed, sig)
    assert push.wake({"args": {"token": tok}}) is False  # (merged: one delivery per WAKE_EVERY_MS)
    for bad in ({"kind": "webpush", "endpoint": "http://plain.example/"}, {"kind": "webpush"},
                {"kind": "webpush", "endpoint": ep, "extra": 1}, {"kind": "apns", "token": "ab" * 32}):
        with pytest.raises(ServiceError):
            push.register({"args": {"channel": bad}})  # (no APNs configured: not a channel here)


def test_fcm_gets_an_access_token_then_sends():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa as crsa

    r = crsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = r.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                          serialization.NoEncryption()).decode()
    calls = []

    def request(method, url, headers, body, timeout):
        calls.append((url, headers, body))
        if url.endswith("/token"):
            return 200, b'{"access_token": "ya29.x", "expires_in": 3600}'
        return 200, b"{}"

    fcm = pp.FCM({"private_key": pem, "client_email": "svc@proj.iam.example", "project_id": "proj",
                  "token_uri": "https://oauth.example/token"}, request=request)
    push = _service(fcm)
    tok = push.register({"args": {"channel": {"kind": "fcm", "token": "device-token-1"}}})
    push.wake({"args": {"token": tok}})
    (turl, _, tbody), (surl, sheaders, sbody) = calls
    assert turl == "https://oauth.example/token"
    from urllib.parse import parse_qs

    _, claims, signed, sig = _jwt_parts(parse_qs(tbody.decode())["assertion"][0])
    n = r.public_key().public_numbers().n
    assert claims["iss"] == "svc@proj.iam.example" and rsa.verify(n, 65537, signed, sig)
    assert surl == "https://fcm.googleapis.com/v1/projects/proj/messages:send"
    assert sheaders["Authorization"] == "Bearer ya29.x"
    assert _json.loads(sbody)["message"] == {"token": "device-token-1", "data": {"t": "coulomb.wake"},
                                             "android": {"priority": "HIGH"}}


def _h2_server(status_block: bytes, body: bytes):
    """One HTTP/2 exchange, cleartext: what it got (path, headers), and a canned reply."""
    srv = _socket.create_server(("127.0.0.1", 0))
    got = {}

    def integer(block, i):  # (a 7-bit-prefix HPACK integer)
        n, i = block[i] & 0x7F, i + 1
        if n == 0x7F:
            shift = 0
            while True:
                b, i = block[i], i + 1
                n += (b & 0x7F) << shift
                shift += 7
                if not b & 0x80:
                    break
        return n, i

    def literals(block):
        out, i = {}, 0
        while i < len(block):
            assert block[i] == 0
            n, i = integer(block, i + 1)
            name, i = block[i:i + n].decode(), i + n
            m, i = integer(block, i)
            out[name], i = block[i:i + m].decode(), i + m
        return out

    def run():
        c, _ = srv.accept()
        buf = b""
        while b"\r\n\r\nSM\r\n\r\n" not in buf or len(buf) < 24:
            buf += c.recv(65536)
        buf = buf[24:]
        while True:
            while len(buf) < 9 or len(buf) < 9 + int.from_bytes(buf[:3], "big"):
                buf += c.recv(65536)
            n, kind, flags = int.from_bytes(buf[:3], "big"), buf[3], buf[4]
            payload, buf = buf[9:9 + n], buf[9 + n:]
            if kind == 1:
                got.update(literals(payload))
            elif kind == 0:
                got["body"] = payload
                if flags & 1:
                    break
        c.sendall(pp._frame(4, 0, 0) + pp._frame(1, 0x4, 1, status_block) + pp._frame(0, 0x1, 1, body))
        try:
            c.recv(100)  # (the client's SETTINGS acknowledgement)
        finally:
            c.close()
            srv.close()

    t = _threading.Thread(target=run, daemon=True)
    t.start()
    return srv.getsockname()[1], got, t


def test_apns_over_http2():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    k = ec.generate_private_key(ec.SECP256R1())
    pem = k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                          serialization.NoEncryption()).decode()
    port, got, t = _h2_server(b"\x88", b"")  # (:status 200, indexed)
    apns = pp.APNs(pem, "KEYID12345", "TEAM123456", "org.example.coulomb",
                   post=lambda host, _p, path, headers, body: pp.h2_post("127.0.0.1", port, path, headers, body,
                                                                         tls=False))
    push = _service(apns)
    dev = "ab" * 32
    tok = push.register({"args": {"channel": {"kind": "apns", "token": dev, "sandbox": True}}})
    apns.send(decode_channel(push, tok))  # (directly: a failure would be swallowed by dispatch)
    t.join(5)
    assert got[":path"] == f"/3/device/{dev}" and got["apns-push-type"] == "background"
    assert got["apns-topic"] == "org.example.coulomb" and _json.loads(got["body"])["aps"] == {"content-available": 1}
    head, claims, signed, sig = _jwt_parts(got["authorization"].removeprefix("bearer "))
    assert head["kid"] == "KEYID12345" and claims["iss"] == "TEAM123456"
    assert p256.verify(p256.public_key(der.private_key(pem)[1]), signed, sig)
    # a token Apple says is gone, as a literal :status with a reason
    port, got, t = _h2_server(b"\x08\x03410", b'{"reason":"Unregistered"}')
    with pytest.raises(pp.Gone):
        apns.send({"kind": "apns", "token": dev})
    t.join(5)
    with pytest.raises(ServiceError):
        push.register({"args": {"channel": {"kind": "apns", "token": "not hex!" * 8}}})


def decode_channel(push, tok):
    from coulomb import chacha
    from coulomb.codec import decode

    return decode(chacha.open(push._k, tok[:12], tok[12:], b"coulomb-push-token"))
