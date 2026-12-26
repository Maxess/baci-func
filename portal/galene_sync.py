"""Sync portal classes to Galene + SSO (authPortal / HS256 JWT).

How it works
------------
Galene supports an "authentication portal": each group can carry an
``authPortal`` URL. When a user opens ``/group/<slug>/`` Galene redirects
the browser to that URL. Our portal (which already has a login session)
then redirects back to Galene with a short-lived HS256 JWT
(``?token=...``). Users sign in once, in the portal, and never type a
second password. Permissions in the JWT depend on the portal role:
teacher/manager -> op+record, student -> message/present according to
settings.

Two sync transports are supported:
  * ``groups-dir`` (default): write ``<slug>.json`` into Galene's groups
    directory (same server). Galene picks the file up without restart.
  * ``api``: use Galene's admin HTTP API (``/galene-api/v0/``); requires
    ``writableGroups: true`` and an admin user in Galene's config.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import urllib.request
import urllib.error


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def get_or_create_secret(db) -> str:
    settings = db.get_settings()
    secret = settings.get("galene_jwt_secret", "")
    if not secret:
        secret = secrets.token_urlsafe(48)  # >= 32 bytes for HS256
        db.set_setting("galene_jwt_secret", secret)
    return secret


def auth_keys_jwk(secret: str, kid: str):
    return [{
        "kty": "oct", "alg": "HS256", "kid": kid, "use": "sig",
        "k": _b64url(secret.encode("utf-8")),
    }]


def make_jwt(secret: str, kid: str, username: str, audience: str,
             permissions, issuer: str = "school-portal", ttl: int = 60) -> str:
    now = int(time.time())
    header = {"alg": "HS256", "typ": "JWT", "kid": kid}
    payload = {
        "sub": username, "aud": audience, "permissions": list(permissions),
        "iat": now, "exp": now + ttl, "iss": issuer,
    }
    signing = (
        f"{_b64url(json.dumps(header, separators=(',', ':')).encode())}."
        f"{_b64url(json.dumps(payload, separators=(',', ':')).encode())}"
    )
    sig = hmac.new(secret.encode("utf-8"), signing.encode("ascii"), hashlib.sha256).digest()
    return f"{signing}.{_b64url(sig)}"


def verify_jwt(secret: str, token: str) -> dict:
    """Verify signature + expiry. Used by tests / debugging."""
    head, payload_b64, sig_b64 = token.split(".")
    expected = hmac.new(secret.encode("utf-8"), f"{head}.{payload_b64}".encode("ascii"),
                        hashlib.sha256).digest()
    if not hmac.compare_digest(expected, _b64url_decode(sig_b64)):
        raise ValueError("invalid signature")
    payload = json.loads(_b64url_decode(payload_b64))
    if payload.get("exp", 0) < int(time.time()):
        raise ValueError("token expired")
    return payload


def permissions_for_role(role: str):
    if role in ("admin", "teacher"):
        return ["op", "present", "message", "caption", "token", "record"]
    # student: chat + (teacher-controlled) presenting off by default via role
    return ["message"]


def build_group_definition(db, cls) -> dict:
    settings = db.get_settings()
    secret = get_or_create_secret(db)
    kid = settings.get("galene_jwt_kid") or "school-portal-1"
    portal_url = (settings.get("portal_public_url") or "").rstrip("/")
    slug = cls["slug"]
    definition = {
        "displayName": cls["title"],
        "description": cls["description"] or f"{cls['subject']} {cls['grade']}".strip(),
        "public": False,
        "allow-recording": True,
        "authPortal": f"{portal_url}/galene-auth/{slug}",
        "authKeys": auth_keys_jwk(secret, kid),
    }
    return definition


def group_url(settings, cls) -> str:
    base = (settings.get("galene_base_url") or "").rstrip("/")
    return f"{base}/group/{cls['galene_group'] or cls['slug']}/"


def _api_request(settings, method, path, body=None, extra_headers=None):
    base = (settings.get("galene_base_url") or "").rstrip("/")
    url = base + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"}
    user = settings.get("galene_admin_username", "")
    pw = settings.get("galene_admin_password", "")
    if user:
        cred = base64.b64encode(f"{user}:{pw}".encode()).decode()
        headers["Authorization"] = f"Basic {cred}"
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 (own server)
        raw = resp.read().decode("utf-8", "replace")
        return resp.status, resp.headers, raw


def sync_class_to_galene(db, cls) -> dict:
    """Create/update the Galene group for a portal class.

    Returns {"ok": bool, "message": str, "url": str}.
    """
    settings = db.get_settings()
    mode = settings.get("galene_sync_mode", "groups-dir")
    slug = cls["galene_group"] or cls["slug"]
    url = group_url(settings, cls)
    if mode == "off":
        return {"ok": True, "message": "همگام‌سازی با گالنه خاموش است (galene_sync_mode=off).", "url": url}
    definition = build_group_definition(db, cls)
    definition["displayName"] = cls["title"]
    try:
        if mode == "groups-dir":
            groups_dir = settings.get("galene_groups_dir") or "galene/groups"
            os.makedirs(groups_dir, exist_ok=True)
            path = os.path.join(groups_dir, f"{slug}.json")
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(definition, fh, ensure_ascii=False, indent=2)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
            return {"ok": True, "message": f"گروه گالنه ساخته شد: {path}", "url": url}
        if mode == "api":
            api_def = {k: v for k, v in definition.items() if k != "authKeys"}
            try:
                _api_request(settings, "PUT", f"/galene-api/v0/.groups/{slug}/",
                             api_def, {"If-None-Match": "*"})
            except urllib.error.HTTPError as exc:
                if exc.code not in (412, 409):
                    raise
                _, headers, _ = _api_request(settings, "GET", f"/galene-api/v0/.groups/{slug}/")
                etag = headers.get("ETag", "")
                _api_request(settings, "PUT", f"/galene-api/v0/.groups/{slug}/",
                             api_def, {"If-Match": etag} if etag else {})
            # keys endpoint expects a JWK set with its own content type
            base = (settings.get("galene_base_url") or "").rstrip("/")
            user = settings.get("galene_admin_username", "")
            pw = settings.get("galene_admin_password", "")
            req = urllib.request.Request(
                f"{base}/galene-api/v0/.groups/{slug}/.keys",
                data=json.dumps(definition["authKeys"]).encode(),
                method="PUT",
                headers={
                    "Content-Type": "application/jwk-set+json",
                    "Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode(),
                },
            )
            urllib.request.urlopen(req, timeout=10).read()
            return {"ok": True, "message": "گروه گالنه از طریق API ساخته/به‌روز شد.", "url": url}
        return {"ok": False, "message": f"حالت همگام‌سازی ناشناخته: {mode}", "url": url}
    except Exception as exc:  # network/file errors must not crash the portal
        return {"ok": False, "message": f"خطا در همگام‌سازی با گالنه: {exc}", "url": url}
