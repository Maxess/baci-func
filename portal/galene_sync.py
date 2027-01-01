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
        # token_urlsafe(32) is a 43-char b64url string decoding to the
        # exact 32 raw key bytes Galene wants for HS256.
        secret = secrets.token_urlsafe(32)
        db.set_setting("galene_jwt_secret", secret)
    return secret


# Galene's token.ParseKey (galene/token/jwt.go) accepts only exact key
# lengths: HS256 -> 32 bytes, HS384 -> 48 bytes, HS512 -> 64 bytes.
# Anything else makes Galene reject every token ("not authorised").
_ALG_BY_KEYLEN = {32: ("HS256", hashlib.sha256), 48: ("HS384", hashlib.sha384),
                  64: ("HS512", hashlib.sha512)}


def _key_bytes_and_alg(secret: str):
    """(raw_key_bytes, alg, hashfn) for a stored secret string.

    Stored secrets are b64url text (token_urlsafe). Older installs
    generated token_urlsafe(48) (48 raw bytes -> HS384); those keep
    working because we decode and pick the alg by raw length.
    """
    try:
        raw = _b64url_decode(secret)
    except Exception:
        raw = secret.encode("utf-8")
    if len(raw) not in _ALG_BY_KEYLEN:
        # Unknown-length legacy secret: derive a proper 32-byte key.
        raw = hashlib.sha256(raw).digest()
    alg, hashfn = _ALG_BY_KEYLEN[len(raw)]
    return raw, alg, hashfn


def auth_keys_jwk(secret: str, kid: str):
    raw, alg, _hashfn = _key_bytes_and_alg(secret)
    return [{
        "kty": "oct", "alg": alg, "kid": kid, "use": "sig",
        "k": _b64url(raw),
    }]


def make_jwt(secret: str, kid: str, username: str, audience: str,
             permissions, issuer: str = "school-portal", ttl: int = 180) -> str:
    raw, alg, hashfn = _key_bytes_and_alg(secret)
    now = int(time.time())
    header = {"alg": alg, "typ": "JWT", "kid": kid}
    payload = {
        "sub": username, "aud": audience, "permissions": list(permissions),
        "iat": now, "exp": now + ttl, "iss": issuer,
    }
    signing = (
        f"{_b64url(json.dumps(header, separators=(',', ':')).encode())}."
        f"{_b64url(json.dumps(payload, separators=(',', ':')).encode())}"
    )
    sig = hmac.new(raw, signing.encode("ascii"), hashfn).digest()
    return f"{signing}.{_b64url(sig)}"


def verify_jwt(secret: str, token: str) -> dict:
    """Verify signature + expiry. Used by tests / debugging."""
    head, payload_b64, sig_b64 = token.split(".")
    raw, _alg, hashfn = _key_bytes_and_alg(secret)
    expected = hmac.new(raw, f"{head}.{payload_b64}".encode("ascii"), hashfn).digest()
    if not hmac.compare_digest(expected, _b64url_decode(sig_b64)):
        raise ValueError("invalid signature")
    payload = json.loads(_b64url_decode(payload_b64))
    if payload.get("exp", 0) < int(time.time()):
        raise ValueError("token expired")
    return payload


def permissions_for_role(role: str):
    if role in ("admin", "teacher"):
        return ["op", "present", "message", "caption", "token", "record"]
    # student: chat + own camera/screen (teacher can unpresent/kick
    # from the classroom UI); prevents the old token-perms join failure
    return ["present", "message"]


def galene_slug_for(cls) -> str:
    """Galene group name for a class. Tenant 1 keeps the bare slug;
    other tenants are prefixed (t<id>-<slug>) so two schools can have
    classes with identical slugs without their groups colliding."""
    try:
        base = cls["galene_group"] or cls["slug"]
    except Exception:
        return ""
    try:
        tid = int(cls["tenant_id"] or 1) if "tenant_id" in cls.keys() else 1
    except Exception:
        tid = 1
    return base if tid == 1 else f"t{tid}-{base}"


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
    return f"{base}/group/{galene_slug_for(cls)}/"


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


def stop_class_recording(db, cls) -> bool:
    """Ask Galene to finalize a class recorder when the class ends.

    A short-lived token with the same record permission as a teacher is
    sufficient; no Galene administrator password is required.  Class end
    must still succeed if the media service is temporarily unreachable, so
    failures are logged and the normal closed-class retry scan continues.
    """
    if cls is None:
        return False
    try:
        tenant_id = int(cls["tenant_id"] or 1) if "tenant_id" in cls.keys() else 1
    except (TypeError, ValueError):
        tenant_id = 1
    settings = db.get_settings(tenant_id=tenant_id)
    slug = galene_slug_for(cls)
    if not slug:
        return False
    try:
        token = make_jwt(
            get_or_create_secret(db),
            settings.get("galene_jwt_kid") or "school-portal-1",
            "portal-class-controller", group_url(settings, cls), ["record"], ttl=30,
        )
        status, _headers, _raw = _api_request(
            settings, "POST", f"/galene-api/v0/.groups/{slug}/.recording",
            extra_headers={"Authorization": "Bearer " + token},
        )
        return 200 <= status < 300
    except Exception as exc:  # noqa: BLE001 - media outage must not block class end
        print(f"[portal] could not stop recording for class {cls['id']}: {exc}", flush=True)
        return False


def sync_class_to_galene(db, cls) -> dict:
    """Create/update the Galene group for a portal class.

    Returns {"ok": bool, "message": str, "url": str}.
    """
    settings = db.get_settings()
    mode = settings.get("galene_sync_mode", "groups-dir")
    slug = galene_slug_for(cls)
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


def _css_escape(text: str) -> str:
    return (str(text).replace("\\", "\\\\").replace('"', '\\"')
            .replace("\n", " ").replace("\r", " "))


def sync_school_branding(db, base_dir: str) -> bool:
    """Write Galene's runtime branding CSS (same-server installs).

    Galene's own group pages are never linked from the portal any more
    (the integrated classroom client speaks the Galene protocol
    directly), but if someone opens the media host directly the skin
    still carries the school name/colours instead of "Galene".
    Returns True when a file was written.
    """
    settings = db.get_settings()
    candidates = []
    groups_dir = settings.get("galene_groups_dir") or ""
    if groups_dir:
        candidates.append(os.path.join(os.path.dirname(os.path.abspath(groups_dir)), "static"))
    candidates.append(os.path.join(base_dir, "galene", "static"))
    static_dir = next((c for c in candidates if os.path.isdir(c)), None)
    if not static_dir:
        return False
    school = _css_escape(settings.get("school_name") or "مدرسه")
    primary = settings.get("primary_color") or "#2563eb"
    accent = settings.get("accent_color") or "#0ea5e9"
    css = (
        "/* Generated by school portal admin settings - do not edit. */\n"
        f":root{{--school-primary:{primary};--school-accent:{accent}}}\n"
        ".galene-header{font-size:0 !important;line-height:1.4}\n"
        f'.galene-header::before{{content:"{school}";font-size:17px;font-weight:bold;color:var(--school-primary)}}\n'
        "#title{font-size:0 !important}\n"
        f'#title::before{{content:"{school} - کلاس آنلاین";font-size:19px;color:var(--school-primary)}}\n'
        ".btn-success{background-color:var(--school-primary) !important;border-color:var(--school-primary) !important}\n"
    )
    path = os.path.join(static_dir, "school-branding.css")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(css)
    os.replace(tmp, path)
    return True
