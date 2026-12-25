"""Extract the logged-in echo360.org session cookie from a local browser.

Supports Chromium-based browsers (Chrome, Brave, Edge, Chromium, Arc) and Firefox
on macOS and Linux. The browser must have an active logged-in Echo360 session.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

TARGET_HOST_SUFFIX = "echo360.org"

# (keychain service name, Local State dir, profile dir) for Chromium browsers on macOS
CHROMIUM_MAC = {
    "chrome": ("Chrome Safe Storage", "Google/Chrome", "Default"),
    "brave": ("Brave Safe Storage", "BraveSoftware/Brave-Browser", "Default"),
    "edge": ("Microsoft Edge Safe Storage", "Microsoft Edge", "Default"),
    "chromium": ("Chromium Safe Storage", "Chromium", "Default"),
    "arc": ("Arc Safe Storage", "Arc", "Default"),
}

# Chromium profile roots on Linux
CHROMIUM_LINUX = {
    "chrome": "google-chrome",
    "brave": "BraveSoftware/Brave-Browser",
    "edge": "microsoft-edge",
    "chromium": "chromium",
}


def _die(msg: str) -> None:
    raise SystemExit(f"error: {msg}")


def _read_sqlite_rows(db_path: Path) -> list[dict]:
    """Copy a locked browser cookie DB and return echo360 rows."""
    tmp = Path(tempfile.mkdtemp(prefix="echo360-cookies-"))
    try:
        dst = tmp / "Cookies"
        try:
            shutil.copy2(db_path, dst)
            # WAL files are optional but make the snapshot consistent
            for suffix in ("-wal", "-shm"):
                src_wal = Path(str(db_path) + suffix)
                if src_wal.exists():
                    shutil.copy2(src_wal, Path(str(dst) + suffix))
        except PermissionError:
            # Chromium on macOS may restrict reading Cookies while running; the
            # immutable URI still works for the main DB file.
            shutil.copyfile(db_path, dst)
        con = sqlite3.connect(f"file:{dst}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute(
                "select host_key, name, value, encrypted_value, path, is_secure, is_httponly "
                "from cookies where host_key like ?",
                (f"%{TARGET_HOST_SUFFIX}",),
            ).fetchall()
        finally:
            con.close()
        return [dict(r) for r in rows]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _is_echo360_host(host: str) -> bool:
    return host.lstrip(".").endswith(TARGET_HOST_SUFFIX)


def _all_chromium_profiles(profile_root: Path, default_profile: str) -> list[str]:
    """Prefer the default profile, then any 'Profile N' / 'Guest Profile' dirs."""
    names = []
    if (profile_root / default_profile).is_dir():
        names.append(default_profile)
    if profile_root.is_dir():
        for p in sorted(profile_root.iterdir()):
            if p.is_dir() and p.name not in names and p.name.startswith(("Profile ", "Guest")):
                names.append(p.name)
    return names


def _keychain_password(service: str) -> str | None:
    """Read a macOS keychain password; returns None if denied or timed out.

    macOS may show a keychain permission prompt for the calling terminal app;
    if it is not approved this times out and the caller gets a clear hint.
    """
    try:
        out = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-w"],
            capture_output=True, text=True, timeout=12,
        )
        if out.returncode == 0:
            return out.stdout.strip()
    except Exception:
        pass
    return None


def _decrypt_chromium_v10(blob: bytes, password: str | None) -> str:
    """Decrypt a Chromium 'v10'-prefixed cookie value (AES-128-CBC, PBKDF2-SHA1)."""
    if not blob.startswith(b"v10"):
        return blob.decode("utf-8", "replace")
    data = blob[3:]
    if not password:
        raise ValueError(
            "could not read the browser's safe-storage password from the keychain; "
            "pass cookies manually with --cookie 'PLAY_SESSION=...'"
        )
    try:
        from Crypto.Cipher import AES  # type: ignore
    except ImportError:
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes  # type: ignore
        except ImportError:
            _die("needs 'cryptography' or 'pycryptodome' to decrypt browser cookies; "
                 "install one (e.g. `uv tool install echo360-dl --with cryptography`) "
                 "or pass --cookie 'PLAY_SESSION=...'")
        import hashlib
        key = hashlib.pbkdf2_hmac("sha1", password.encode(), b"saltysalt", 1003, 16)
        cipher = Cipher(algorithms.AES(key), modes.CBC(b" " * 16))
        dec = cipher.decryptor()
        plain = dec.update(data) + dec.finalize()
        return _strip_pkcs7(plain)
    import hashlib
    key = hashlib.pbkdf2_hmac("sha1", password.encode(), b"saltysalt", 1003, 16)
    cipher = AES.new(key, AES.MODE_CBC, b" " * 16)
    plain = cipher.decrypt(data)
    return _strip_pkcs7(plain)


def _strip_pkcs7(plain: bytes) -> str:
    if plain:
        pad = plain[-1]
        if 1 <= pad <= 16:
            plain = plain[:-pad]
    # Chromium >= 130 prefixes the value with SHA256(host_key)
    try:
        text = plain.decode("utf-8")
    except UnicodeDecodeError:
        text = plain[32:].decode("utf-8", "replace") if len(plain) > 32 else plain.decode("utf-8", "replace")
    return text


def _chromium_cookie_db(profile_root: Path, profile: str = "Default") -> Path | None:
    for name in ("Cookies", "Network/Cookies"):
        p = profile_root / profile / name
        if p.exists():
            return p
    return None


def _decrypt_rows(rows: list[dict], password: str | None) -> list[dict]:
    out = []
    for row in rows:
        val = row["value"]
        if not val and row["encrypted_value"]:
            try:
                val = _decrypt_chromium_v10(bytes(row["encrypted_value"]), password)
            except Exception:
                continue
        if val:
            out.append({"host": row["host_key"], "name": row["name"], "value": val,
                        "path": row["path"], "secure": bool(row["is_secure"])})
    return out


def _extract_chromium_mac(browser: str) -> list[dict]:
    svc, rel, default_profile = CHROMIUM_MAC[browser]
    profile_root = Path.home() / "Library/Application Support" / rel
    password: str | None = None
    password_loaded = False
    for profile in _all_chromium_profiles(profile_root, default_profile):
        db = _chromium_cookie_db(profile_root, profile)
        if db is None:
            continue
        rows = _read_sqlite_rows(db)
        if not rows:
            continue
        if not password_loaded and any(not r["value"] and r["encrypted_value"] for r in rows):
            password = _keychain_password(svc)
            password_loaded = True
        out = _decrypt_rows(rows, password)
        if any(c["name"] == "PLAY_SESSION" for c in out):
            return out
    return []


def _extract_chromium_linux(browser: str) -> list[dict]:
    rel = CHROMIUM_LINUX[browser]
    for base in (Path.home() / ".config" / rel, Path.home() / "snap" / browser / "common" / rel):
        for profile in _all_chromium_profiles(base, "Default"):
            db = _chromium_cookie_db(base, profile)
            if db is None:
                continue
            rows = _read_sqlite_rows(db)
            out = _decrypt_rows(rows, "peanuts")
            if any(c["name"] == "PLAY_SESSION" for c in out):
                return out
    return []


def _extract_firefox() -> list[dict]:
    roots = []
    if sys.platform == "darwin":
        roots.append(Path.home() / "Library/Application Support/Firefox/Profiles")
    elif sys.platform.startswith("linux"):
        roots.append(Path.home() / ".mozilla/firefox")
    out = []
    for root in roots:
        if not root.exists():
            continue
        for prof in root.iterdir():
            db = prof / "cookies.sqlite"
            if not db.exists():
                continue
            tmp = Path(tempfile.mkdtemp(prefix="echo360-ff-"))
            try:
                shutil.copy2(db, tmp / "cookies.sqlite")
                con = sqlite3.connect(f"file:{tmp / 'cookies.sqlite'}?mode=ro", uri=True)
                rows = con.execute(
                    "select host, name, value, path, isSecure from moz_cookies "
                    "where host like ?", (f"%{TARGET_HOST_SUFFIX}",),
                ).fetchall()
                con.close()
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
            for host, name, value, path, secure in rows:
                if name in ("PLAY_SESSION", "ECHO_JWT"):
                    out.append({"host": host, "name": name, "value": value,
                                "path": path, "secure": bool(secure)})
            if out:
                return out
    return out


def read_echo360_cookies(browser: str = "auto") -> list[dict]:
    """Return [{'name','value',...}] cookies for echo360.org from the local browser."""
    candidates = list(CHROMIUM_MAC) if sys.platform == "darwin" else list(CHROMIUM_LINUX)
    if browser != "auto":
        candidates = [browser]
    found_echo_cookies = False
    for br in candidates:
        try:
            if sys.platform == "darwin" and br in CHROMIUM_MAC:
                cookies = _extract_chromium_mac(br)
            elif br in CHROMIUM_LINUX:
                cookies = _extract_chromium_linux(br)
            else:
                cookies = []
        except Exception:
            cookies = []
        if cookies:
            found_echo_cookies = True
        if any(c["name"] == "PLAY_SESSION" for c in cookies):
            return cookies
    if browser in ("auto", "firefox"):
        try:
            cookies = _extract_firefox()
            if cookies:
                found_echo_cookies = True
            if any(c["name"] == "PLAY_SESSION" for c in cookies):
                return cookies
        except Exception:
            pass
    if found_echo_cookies:
        _die(
            "found echo360 cookies in your browser but could not decrypt them "
            "(macOS may have denied keychain access — approve the keychain prompt for "
            "your terminal), or log in again at https://echo360.org, or pass "
            "--cookie 'PLAY_SESSION=...' manually."
        )
    _die(
        "no logged-in echo360.org session found in a local browser.\n"
        "Log in to echo360.org in Chrome/Brave/Firefox first, or pass --cookie 'PLAY_SESSION=...'."
    )
    return []
