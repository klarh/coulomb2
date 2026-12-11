"""Where a device's master key lives (it seals keys.sealed and secrets.sealed,
see coulomb.vault). One provider per platform:

  Android   a 32-byte master key wrapped (AES-GCM) by a non-exportable key in
            the Android Keystore (hardware-backed where the device has it)
  iOS       a Keychain item, this-device-only, readable after first unlock
  desktop   the OS keyring (macOS Keychain, Windows Credential Locker, Secret
            Service on Linux), via the `keyring` package
  browser   a random master key wrapped by one derived from a passphrase
            (PBKDF2-SHA256) on every visit, so a copied browser profile
            reveals nothing and the passphrase can change
  fallback  a 0600 file next to the data, for tests and headless servers only
            (COULOMB_MASTER=file); a desktop without a keyring asks for a
            passphrase instead

The private tier (design C.K.4: the box keyring, messages, rooms, circles)
has its own master where the platform can tie one to the user's presence:
`platform_private_master`. Android: a Keystore key usable for a few minutes
after the user unlocks the screen; iOS: a Keychain item that asks for Face
ID, Touch ID or the passcode. Elsewhere it shares the everyday master,
unless the user sets a password for messages (`PassphraseMaster` on its own
files).

The Android and iOS providers use the bridges a native build ships with
(Chaquopy's `java`, rubicon-objc); they are exercised only on devices.
"""

from __future__ import annotations

import hashlib
import os
import platform
import subprocess
import sys
import threading
from pathlib import Path

MASTER_LEN = 32
PBKDF2_ITERATIONS = 300_000


class SecretsError(RuntimeError):
    pass


class SecretsLocked(SecretsError):
    """The key needs the user first (a screen unlock, Face ID, the passcode)."""


PRIVATE_UNLOCK_SECONDS = 300  # (Android: how long after a screen unlock the private tier's key works)


class FileMaster:
    """Fallback: the master key in a 0600 file (no better store available)."""

    kind, secure = "file", False

    def __init__(self, base: str | Path):
        self.path = Path(base) / "master.key"

    def load(self) -> bytes | None:
        return self.path.read_bytes() if self.path.exists() else None

    def create(self) -> bytes:
        from coulomb.vault import write_atomic

        self.path.parent.mkdir(parents=True, exist_ok=True)
        key = os.urandom(MASTER_LEN)
        write_atomic(self.path, key)
        return key


class PassphraseMaster:
    """Browser: a random master key, wrapped (master.wrapped: salt, then the
    sealed key) by PBKDF2(passphrase, salt). A wrong passphrase raises
    SecretsError. Changing it (`rewrap`) rewrites that one file; nothing
    the master key seals changes. (Older: master.salt alone, the master
    key being PBKDF2(passphrase, salt) itself; a change converts it.)"""

    kind, secure = "passphrase", True
    AAD = b"coulomb-app/master"

    def __init__(self, base: str | Path, passphrase: str):
        if len(passphrase) < 8:
            raise SecretsError("use a passphrase of at least 8 characters")
        self.salt_path = Path(base) / "master.salt"
        self.wrapped_path = Path(base) / "master.wrapped"
        self.passphrase = passphrase

    def _derive(self, salt: bytes) -> bytes:
        return hashlib.pbkdf2_hmac("sha256", self.passphrase.encode(), salt, PBKDF2_ITERATIONS, MASTER_LEN)

    def load(self) -> bytes | None:
        from coulomb.vault import Vault, VaultError

        if self.wrapped_path.exists():
            blob = self.wrapped_path.read_bytes()
            try:
                return Vault(self._derive(blob[:16])).unseal(blob[16:], self.AAD)
            except VaultError:
                raise SecretsError("wrong passphrase") from None
        return self._derive(self.salt_path.read_bytes()) if self.salt_path.exists() else None

    def create(self) -> bytes:
        key = os.urandom(MASTER_LEN)
        self.rewrap(key)
        return key

    def rewrap(self, key: bytes):
        """Wrap `key` (the master key in use) with this passphrase."""
        from coulomb.vault import Vault, write_atomic

        self.wrapped_path.parent.mkdir(parents=True, exist_ok=True)
        salt = os.urandom(16)
        write_atomic(self.wrapped_path, salt + Vault(self._derive(salt)).seal(key, self.AAD))
        self.salt_path.unlink(missing_ok=True)


class KeyMaster:
    """A master key already in hand (the web front end: unsealed from a
    signed-in browser's session)."""

    kind, secure = "session", True

    def __init__(self, key: bytes):
        self.key = key

    def load(self) -> bytes | None:
        return self.key

    def create(self) -> bytes:
        raise SecretsError("no new master key here")


# The web front end's password derivation, done in the browser (kdf.js) so the
# server never sees the password: scrypt (OWASP's N=2^15, r=8, p=3: 32 MiB,
# hard on GPUs), then two keys. "server" unwraps the account's master key and
# is all the server is sent; "browser" never leaves the browser (it will seal
# what only the browser opens). Without JS the form sends the password and the
# server derives the server key itself, discarding the password.
WEB_KDF = {"kdf": "scrypt", "n": 1 << 15, "r": 8, "p": 3}
WEB_SALT_LEN = 16


def web_kdf_params(kdf) -> dict:
    """`kdf` ({"kdf", "salt" (hex), "n", "r", "p"}, e.g. from a browser), checked."""
    if not isinstance(kdf, dict) or any(kdf.get(k) != v for k, v in WEB_KDF.items()):
        raise SecretsError("unsupported key derivation")
    try:
        salt = bytes.fromhex(kdf.get("salt", ""))
    except (TypeError, ValueError):
        raise SecretsError("bad salt") from None
    if len(salt) != WEB_SALT_LEN:
        raise SecretsError("bad salt")
    return {**WEB_KDF, "salt": salt.hex()}


def new_web_kdf() -> dict:
    return {**WEB_KDF, "salt": os.urandom(WEB_SALT_LEN).hex()}


_DERIVING = threading.BoundedSemaphore(2)  # (each derivation is 32 MiB and a third of a second: a server
#   deriving for many requests at once does them two at a time)


def web_keys(password: str, kdf: dict) -> tuple[bytes, bytes]:
    """(server key, browser key) from a password, as kdf.js derives them."""
    import hmac

    with _DERIVING:
        s = hashlib.scrypt(password.encode(), salt=bytes.fromhex(kdf["salt"]), n=kdf["n"], r=kdf["r"], p=kdf["p"],
                           maxmem=1 << 26, dklen=32)
    return (hmac.new(s, b"coulomb-web/v1 server", hashlib.sha256).digest(),
            hmac.new(s, b"coulomb-web/v1 browser", hashlib.sha256).digest())


class WebMaster:
    """The web front end's: a random master key, wrapped by the server key
    (`web_keys`), in master.web: {"kdf": params with the salt, "wrapped"}.
    (Accounts from before it have PassphraseMaster's master.wrapped: the next
    sign-in with the password converts them.)"""

    AAD = b"coulomb-web/master"
    FILE = "master.web"

    @classmethod
    def kdf(cls, base: str | Path) -> dict | None:
        import json

        f = Path(base) / cls.FILE
        return json.loads(f.read_text())["kdf"] if f.exists() else None

    @classmethod
    def load(cls, base: str | Path, server_key: bytes) -> bytes:
        """The master key; a wrong server key raises SecretsError."""
        import base64
        import json

        from coulomb.vault import Vault, VaultError

        rec = json.loads((Path(base) / cls.FILE).read_text())
        if not isinstance(server_key, bytes) or len(server_key) != 32:
            raise SecretsError("wrong password")
        try:
            return Vault(server_key).unseal(base64.b64decode(rec["wrapped"]), cls.AAD)
        except VaultError:
            raise SecretsError("wrong password") from None

    @classmethod
    def write(cls, base: str | Path, key: bytes, kdf: dict, server_key: bytes):
        """Wrap `key` with `server_key` (derived with `kdf`); an older wrapping goes."""
        import base64
        import json

        from coulomb.vault import Vault, write_atomic

        base = Path(base)
        base.mkdir(parents=True, exist_ok=True)
        wrapped = base64.b64encode(Vault(server_key).seal(key, cls.AAD)).decode()
        write_atomic(base / cls.FILE, json.dumps({"kdf": web_kdf_params(kdf), "wrapped": wrapped}).encode(),
                     mode=0o600)
        for old in ("master.wrapped", "master.salt"):
            (base / old).unlink(missing_ok=True)


class KeyringMaster:
    """Desktop: the master key in the OS keyring, one entry per device directory."""

    kind, secure = "keyring", True
    SERVICE = "org.coulomb.app"

    def __init__(self, base: str | Path):
        import keyring  # noqa: F401  (ImportError: not available)

        self.account = "device-" + hashlib.sha256(str(Path(base).resolve()).encode()).hexdigest()[:16]

    def load(self) -> bytes | None:
        import keyring

        v = keyring.get_password(self.SERVICE, self.account)
        return bytes.fromhex(v) if v else None

    def create(self) -> bytes:
        import keyring

        key = os.urandom(MASTER_LEN)
        keyring.set_password(self.SERVICE, self.account, key.hex())
        if self.load() != key:
            raise SecretsError("the keyring did not keep the key")
        return key

    @staticmethod
    def usable() -> bool:
        try:
            import keyring
            from keyring.backends import fail
        except ImportError:
            return False
        kr = keyring.get_keyring()
        name = type(kr).__module__ + "." + type(kr).__name__
        # refuse the null backend and the plaintext/obfuscated file backends
        return not isinstance(kr, fail.Keyring) and "keyrings.alt" not in name


class AndroidMaster:
    """Android: master key wrapped by an AES key that never leaves the Keystore."""

    kind, secure = "android-keystore", True
    ALIAS = "coulomb-master"

    def __init__(self, base: str | Path, alias: str = ALIAS, file: str = "master.wrapped",
                 auth_seconds: int | None = None):
        """auth_seconds: the key works only that long after the user unlocks
        the screen or confirms their credential (the private tier's)."""
        self.path = Path(base) / file
        self.alias, self.auth_seconds = alias, auth_seconds

    def _key(self):
        from java import jclass  # type: ignore[import-not-found]  # Chaquopy

        ks = jclass("java.security.KeyStore").getInstance("AndroidKeyStore")
        ks.load(None)
        if not ks.containsAlias(self.alias):
            kp = jclass("android.security.keystore.KeyProperties")
            builder = jclass("android.security.keystore.KeyGenParameterSpec$Builder")
            b = (builder(self.alias, kp.PURPOSE_ENCRYPT | kp.PURPOSE_DECRYPT)
                 .setBlockModes([kp.BLOCK_MODE_GCM])
                 .setEncryptionPaddings([kp.ENCRYPTION_PADDING_NONE])
                 .setKeySize(256))
            if self.auth_seconds:
                b = b.setUserAuthenticationRequired(True)
                if sys.getandroidapilevel() >= 30:
                    b = b.setUserAuthenticationParameters(
                        self.auth_seconds, kp.AUTH_DEVICE_CREDENTIAL | kp.AUTH_BIOMETRIC_STRONG)
                else:
                    b = b.setUserAuthenticationValidityDurationSeconds(self.auth_seconds)
            gen = jclass("javax.crypto.KeyGenerator").getInstance(kp.KEY_ALGORITHM_AES, "AndroidKeyStore")
            gen.init(b.build())
            gen.generateKey()
        return ks.getKey(self.alias, None)

    @staticmethod
    def _locked(e: Exception) -> bool:
        return "UserNotAuthenticated" in type(e).__name__ or "UserNotAuthenticated" in str(e)

    def load(self) -> bytes | None:
        if not self.path.exists():
            return None
        from java import jclass  # type: ignore[import-not-found]

        blob = self.path.read_bytes()
        iv, ct = blob[:12], blob[12:]
        cipher = jclass("javax.crypto.Cipher").getInstance("AES/GCM/NoPadding")
        try:
            cipher.init(jclass("javax.crypto.Cipher").DECRYPT_MODE, self._key(),
                        jclass("javax.crypto.spec.GCMParameterSpec")(128, iv))
            return bytes(b & 0xFF for b in cipher.doFinal(ct))
        except Exception as e:  # noqa: BLE001 -- (Java exceptions, by name)
            if self._locked(e):
                raise SecretsLocked("unlock first") from None
            raise SecretsError(f"the Keystore can't use this key: {e}") from None

    def create(self) -> bytes:
        from java import jclass  # type: ignore[import-not-found]

        from coulomb.vault import write_atomic

        key = os.urandom(MASTER_LEN)
        cipher = jclass("javax.crypto.Cipher").getInstance("AES/GCM/NoPadding")
        try:
            cipher.init(jclass("javax.crypto.Cipher").ENCRYPT_MODE, self._key())
            ct = bytes(b & 0xFF for b in cipher.doFinal(key))
        except Exception as e:  # noqa: BLE001 -- (Java exceptions, by name)
            if self._locked(e):
                raise SecretsLocked("unlock first") from None
            raise SecretsError(f"the Keystore can't use this key: {e}") from None
        iv = bytes(b & 0xFF for b in cipher.getIV())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(self.path, iv + ct)
        return key


class IOSMaster:
    """iOS: a generic-password Keychain item, kept on this device only."""

    kind, secure = "ios-keychain", True
    SERVICE, ACCOUNT = "org.coulomb.app", "master"

    def __init__(self, account: str = ACCOUNT, presence: bool = False):
        """presence: reading the item asks for Face ID, Touch ID or the
        passcode (the private tier's), and it's readable only while unlocked."""
        self.account, self.presence = account, presence

    def _sec(self):
        from ctypes import POINTER, c_int32, c_void_p

        from rubicon.objc import ObjCClass  # type: ignore[import-not-found]
        from rubicon.objc.runtime import load_library, objc_const  # type: ignore[import-not-found]

        sec = load_library("Security")
        sec.SecItemCopyMatching.restype = c_int32
        sec.SecItemCopyMatching.argtypes = [c_void_p, POINTER(c_void_p)]
        sec.SecItemAdd.restype = c_int32
        sec.SecItemAdd.argtypes = [c_void_p, c_void_p]
        c = {n: objc_const(sec, n) for n in (
            "kSecClass", "kSecClassGenericPassword", "kSecAttrService", "kSecAttrAccount", "kSecValueData",
            "kSecReturnData", "kSecMatchLimit", "kSecMatchLimitOne", "kSecAttrAccessible",
            "kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly", "kSecAttrAccessibleWhenUnlockedThisDeviceOnly",
            "kSecAttrAccessControl")}
        return sec, c, ObjCClass("NSMutableDictionary"), ObjCClass("NSData"), ObjCClass("NSNumber")

    def _query(self, c, dict_cls):
        q = dict_cls.alloc().init()
        q.setObject(c["kSecClassGenericPassword"], forKey=c["kSecClass"])
        q.setObject(self.SERVICE, forKey=c["kSecAttrService"])
        q.setObject(self.account, forKey=c["kSecAttrAccount"])
        return q

    def load(self) -> bytes | None:
        from ctypes import byref, c_void_p, string_at

        from rubicon.objc import ObjCInstance  # type: ignore[import-not-found]

        sec, c, dict_cls, _data, number = self._sec()
        q = self._query(c, dict_cls)
        q.setObject(number.numberWithBool(True), forKey=c["kSecReturnData"])
        q.setObject(c["kSecMatchLimitOne"], forKey=c["kSecMatchLimit"])
        out = c_void_p()
        status = sec.SecItemCopyMatching(q.ptr, byref(out))
        if status == -25300:  # errSecItemNotFound
            return None
        if status in (-128, -25293, -25308):  # errSecUserCanceled, errSecAuthFailed, errSecInteractionNotAllowed
            raise SecretsLocked("unlock first")
        if status != 0:
            raise SecretsError(f"Keychain read failed ({status})")
        d = ObjCInstance(out)
        return string_at(d.bytes, d.length)

    def create(self) -> bytes:
        sec, c, dict_cls, data_cls, _number = self._sec()
        key = os.urandom(MASTER_LEN)
        q = self._query(c, dict_cls)
        q.setObject(data_cls.dataWithBytes(key, length=len(key)), forKey=c["kSecValueData"])
        if self.presence:
            from ctypes import c_uint64, c_void_p

            sec.SecAccessControlCreateWithFlags.restype = c_void_p
            sec.SecAccessControlCreateWithFlags.argtypes = [c_void_p, c_void_p, c_uint64, c_void_p]
            ac = sec.SecAccessControlCreateWithFlags(None, c["kSecAttrAccessibleWhenUnlockedThisDeviceOnly"].ptr,
                                                     1, None)  # kSecAccessControlUserPresence
            if not ac:
                raise SecretsError("Keychain access control failed")
            from rubicon.objc import ObjCInstance  # type: ignore[import-not-found]

            q.setObject(ObjCInstance(ac), forKey=c["kSecAttrAccessControl"])
        else:
            q.setObject(c["kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly"], forKey=c["kSecAttrAccessible"])
        status = sec.SecItemAdd(q.ptr, None)
        if status != 0:
            raise SecretsError(f"Keychain write failed ({status})")
        return key


def is_android() -> bool:
    return hasattr(sys, "getandroidapilevel")


def is_ios() -> bool:
    return sys.platform == "ios" or platform.system() in ("iOS", "iPadOS")


def platform_master(base: str | Path):
    """The best provider here, or None in a browser (which needs a passphrase).
    COULOMB_MASTER=file forces the file provider (tests, headless servers)."""
    if os.environ.get("COULOMB_MASTER") == "file":
        return FileMaster(base)
    if sys.platform == "emscripten":
        return None
    if is_android():
        return AndroidMaster(base)
    if is_ios():
        return IOSMaster()
    if KeyringMaster.usable():
        return KeyringMaster(base)
    return None  # (no keyring: a passphrase, as in a browser; never a key file beside the data)


def platform_private_master(base: str | Path):
    """The private tier's own master (C.K.4), where the platform can tie one
    to the user's presence; None: it shares the everyday master."""
    if os.environ.get("COULOMB_MASTER") == "file" or sys.platform == "emscripten":
        return None
    if is_android():
        return AndroidMaster(base, alias="coulomb-private", file="private.wrapped",
                             auth_seconds=PRIVATE_UNLOCK_SECONDS)
    if is_ios():
        return IOSMaster(account="private", presence=True)
    return None


def exclude_from_backup(path: str | Path):
    """Keep `path` (a device's private/ directory) out of platform backups
    (C.K.4: restored ratchet or MLS state would fork). Best effort: macOS
    Time Machine and iOS by their exclusion attribute; Android by the
    Keystore (its keys are never backed up, so a restored copy doesn't
    open); elsewhere there's nothing standard to set."""
    p = Path(path)
    if is_ios():
        try:
            from rubicon.objc import ObjCClass  # type: ignore[import-not-found]

            url = ObjCClass("NSURL").fileURLWithPath(str(p))
            url.setResourceValue(True, forKey="NSURLIsExcludedFromBackupKey", error=None)
        except Exception:  # noqa: BLE001, S110 -- best effort
            pass
    elif sys.platform == "darwin":
        try:
            subprocess.run(["tmutil", "addexclusion", str(p)], capture_output=True, timeout=10, check=False)
        except (OSError, subprocess.SubprocessError):
            pass
