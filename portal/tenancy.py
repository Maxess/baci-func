"""Multi-school (SaaS) tenancy: resolution, roles, per-school settings.

Model
-----
* Every school is a tenant (``tenants`` table). Existing installs are
  tenant 1 (``default``) and keep working unchanged.
* The tenant for a request is resolved from the Host header against
  ``tenants.domain``; unknown hosts fall back to tenant 1 (direct-IP /
  single-school installs).
* ``users.is_platform_admin`` marks the *server* (platform) operator:
  sees every tenant, owns /admin/monitoring, /admin/logs and
  /admin/tenants. A school admin (role=admin, is_platform_admin=0) only
  ever sees their own tenant's data and settings.
* Per-school settings live in ``tenant_settings`` and override the
  global ``settings`` table for the keys in TENANT_SCOPED_SETTING_KEYS
  (branding, feature toggles, capacity, recording, bots, site-bridge).
  Infrastructure keys (Galene URLs, groups dir, JWT kid, sync master
  switch/token) stay global — they describe this one server.
"""
from __future__ import annotations

TENANT_SCOPED_SETTING_KEYS = {
    # branding
    "school_name", "school_subtitle", "welcome_text", "primary_color",
    "accent_color", "logo_text", "term_name",
    # whiteboard / attendance behaviour
    "whiteboard_enabled", "allow_student_draw", "heartbeat_seconds",
    # recording
    "recording_delay_minutes", "recording_offpeak_start",
    "recording_offpeak_end", "recording_only_when_no_class",
    "recording_render_mode", "recording_session_gap_minutes",
    "max_upload_mb",
    # messenger bots (tokens are per school)
    "bot_bale_token", "bot_telegram_token", "bot_rubika_token",
    "telegram_api_base", "bot_attendance_enabled",
    "bot_attendance_template", "bot_send_chunk_mb",
    # school-site plugin connection (each school has its own plugin)
    "sync_site_url", "sync_bridge_key", "sync_bot_from_site",
    "sync_bells", "sync_last_run", "sync_last_result",
    # learning features + monitoring assumptions
    "feature_quiz_enabled", "feature_homework_enabled",
    "capacity_bandwidth_mbps", "capacity_viewer_mbps",
    "capacity_class_size",
}

DEFAULT_TENANT_ID = 1


def _row_tenant_id(row, default=DEFAULT_TENANT_ID):
    try:
        if row is None:
            return default
        keys = row.keys() if hasattr(row, "keys") else row.keys()
        if "tenant_id" in keys:
            return int(row["tenant_id"] or default)
    except Exception:
        pass
    return default


def tenant_of(user_or_row) -> int:
    return _row_tenant_id(user_or_row)


def is_platform_admin(user) -> bool:
    try:
        if user is None or user["role"] != "admin":
            return False
        keys = user.keys()
        return bool("is_platform_admin" in keys and user["is_platform_admin"])
    except Exception:
        return False


def resolve_tenant(db, host: str) -> dict:
    """Tenant for a Host header value; falls back to tenant 1."""
    hostname = (host or "").strip().lower()
    if ":" in hostname:
        hostname = hostname.split(":", 1)[0]
    try:
        if hostname:
            row = db.conn.execute(
                "SELECT * FROM tenants WHERE lower(domain)=? AND is_active=1",
                (hostname,)).fetchone()
            if row:
                return dict(row)
        row = db.conn.execute(
            "SELECT * FROM tenants WHERE id=?", (DEFAULT_TENANT_ID,)).fetchone()
        if row:
            return dict(row)
    except Exception:
        pass
    return {"id": DEFAULT_TENANT_ID, "slug": "default", "name": "",
            "domain": "", "is_active": 1}


def effective_settings(db, tenant_id) -> dict:
    """Global settings with this tenant's overrides applied."""
    out = db.get_settings()
    try:
        out.update(db.get_tenant_settings(int(tenant_id or DEFAULT_TENANT_ID)))
    except Exception:
        pass
    return out


def user_settings(db, user) -> dict:
    """Settings as the given user sees them (platform admin = global
    merged with their home tenant's overrides)."""
    if user is None:
        return db.get_settings()
    return effective_settings(db, tenant_of(user))
