"""Server monitoring snapshot + concurrent-user capacity estimation.

Stdlib only. Platform-neutral: reads /proc when available (Linux server
installs), falls back to os.getloadavg / shutil.disk_usage elsewhere.

Capacity model (transparent on purpose — every assumption is a portal
setting the admin can tune on the monitoring page):

* network viewers  = bandwidth_mbps / per-viewer downlink Mbps
  (Galene is an SFU: the teacher's stream is forwarded to every viewer,
  so egress grows linearly with viewers — this is usually the ceiling)
* cpu viewers      = cores * viewers-per-core (forwarding is cheap;
  recording render is excluded because it runs off-peak, one at a time)
* memory viewers   = available RAM / assumed MB per concurrent viewer
* bottleneck       = min(network, cpu, memory)
* conservative     = 50% of bottleneck, recommended = 70% (headroom for
  login storms at bell change, TURN relays and OS cache)
* classes          = viewers / average class size

Disk is reported separately as recording retention hours, because disk
pressure depends on how much raw recording is kept, not on concurrency.
"""
from __future__ import annotations

import os
import shutil
import time

# Defaults mirror DEFAULT_SETTINGS keys capacity_* in portal/db.py.
DEFAULT_BANDWIDTH_MBPS = 100.0
DEFAULT_VIEWER_MBPS = 1.2
DEFAULT_CLASS_SIZE = 30
VIEWERS_PER_CORE = 90
MB_PER_VIEWER = 8.0
GB_PER_CLASS_HOUR = 0.7  # ~1.5 Mbps teacher stream, one hour


def parse_meminfo(text: str) -> dict:
    """Parse /proc/meminfo style text -> {key: KB int}."""
    out = {}
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].endswith(":"):
            try:
                out[parts[0][:-1]] = int(parts[1])
            except ValueError:
                continue
    return out


def _read_text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except Exception:
        return ""


def cpu_percent(interval: float = 0.1):
    """Busy-CPU % sampled from /proc/stat; None when unavailable."""
    def sample():
        for line in _read_text("/proc/stat").splitlines():
            if line.startswith("cpu "):
                vals = [int(v) for v in line.split()[1:8]]
                idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
                return sum(vals), idle
        return None
    first = sample()
    if first is None:
        return None
    time.sleep(max(0.0, interval))
    second = sample()
    if second is None:
        return None
    total_d = second[0] - first[0]
    idle_d = second[1] - first[1]
    if total_d <= 0:
        return 0.0
    return round(max(0.0, min(100.0, 100.0 * (1.0 - idle_d / total_d))), 1)


def disk_snapshot(path):
    target = path if os.path.isdir(path) else (os.path.dirname(os.path.abspath(path)) or ".")
    try:
        usage = shutil.disk_usage(target)
    except Exception:
        return None
    return {"path": target, "total_bytes": usage.total, "used_bytes": usage.used,
            "free_bytes": usage.free,
            "used_pct": round(100.0 * usage.used / usage.total, 1) if usage.total else 0.0}


def estimate_capacity(*, cores, mem_avail_mb, disk_free_gb,
                      bandwidth_mbps=DEFAULT_BANDWIDTH_MBPS,
                      viewer_mbps=DEFAULT_VIEWER_MBPS,
                      class_size=DEFAULT_CLASS_SIZE,
                      viewers_per_core=VIEWERS_PER_CORE,
                      mb_per_viewer=MB_PER_VIEWER,
                      gb_per_class_hour=GB_PER_CLASS_HOUR) -> dict:
    """Pure capacity arithmetic (unit-tested with synthetic inputs)."""
    def _pos(v, fallback):
        try:
            v = float(v)
        except (TypeError, ValueError):
            return fallback
        return v if v > 0 else fallback

    cores = max(1, int(cores or 1))
    bandwidth_mbps = _pos(bandwidth_mbps, DEFAULT_BANDWIDTH_MBPS)
    viewer_mbps = _pos(viewer_mbps, DEFAULT_VIEWER_MBPS)
    class_size = max(1, int(_pos(class_size, DEFAULT_CLASS_SIZE)))
    limits = {
        "network": int(bandwidth_mbps / viewer_mbps),
        "cpu": cores * int(viewers_per_core),
        "memory": int(max(0.0, float(mem_avail_mb or 0)) / mb_per_viewer)
        if mem_avail_mb else 0,
    }
    active = {k: v for k, v in limits.items() if v > 0}
    bottleneck_name = min(active, key=active.get) if active else "network"
    bottleneck = active.get(bottleneck_name, 0)
    recommended = int(bottleneck * 0.7)
    conservative = int(bottleneck * 0.5)
    return {
        "limits": limits,
        "bottleneck": bottleneck_name,
        "bottleneck_viewers": bottleneck,
        "recommended_viewers": recommended,
        "conservative_viewers": conservative,
        "recommended_classes": recommended // class_size,
        "conservative_classes": conservative // class_size,
        "theoretical_classes": bottleneck // class_size,
        "class_size": class_size,
        "assumptions": {
            "bandwidth_mbps": bandwidth_mbps,
            "viewer_mbps": viewer_mbps,
            "viewers_per_core": int(viewers_per_core),
            "mb_per_viewer": mb_per_viewer,
            "cores": cores,
        },
        "recording_retention_hours": int(
            max(0.0, float(disk_free_gb or 0)) / gb_per_class_hour)
        if gb_per_class_hour else 0,
    }


def _count(db, sql, params=(), default=0):
    try:
        row = db.conn.execute(sql, params).fetchone()
        return int(row[0]) if row else default
    except Exception:
        return default


def collect_snapshot(db, settings, *, db_path, uploads_dir, recordings_dir,
                     today=None) -> dict:
    """Full monitoring snapshot. Never raises: every probe is guarded so
    the monitoring page itself stays up when a subsystem is down."""
    mem = parse_meminfo(_read_text("/proc/meminfo"))
    mem_total_kb = mem.get("MemTotal", 0)
    mem_avail_kb = mem.get("MemAvailable", mem.get("MemFree", 0))
    try:
        load = [round(v, 2) for v in os.getloadavg()]
    except Exception:
        load = []
    try:
        uptime_sec = int(float(_read_text("/proc/uptime").split()[0]))
    except Exception:
        uptime_sec = 0
    disks = {}
    for label, path in (("db", db_path), ("uploads", uploads_dir),
                        ("recordings", recordings_dir)):
        snap = disk_snapshot(path) if path else None
        if snap:
            disks[label] = snap
    db_disk = disks.get("db") or {}
    mem_avail_mb = mem_avail_kb // 1024 if mem_avail_kb else 0
    capacity = estimate_capacity(
        cores=os.cpu_count() or 1,
        mem_avail_mb=mem_avail_mb,
        disk_free_gb=(db_disk.get("free_bytes", 0) // (1024 ** 3)) if db_disk else 0,
        bandwidth_mbps=settings.get("capacity_bandwidth_mbps"),
        viewer_mbps=settings.get("capacity_viewer_mbps"),
        class_size=settings.get("capacity_class_size"),
    )
    now_iso = None
    role_counts = {}
    try:
        for row in db.conn.execute("SELECT role, COUNT(*) c FROM users GROUP BY role"):
            role_counts[row["role"]] = int(row["c"])
    except Exception:
        pass
    try:
        from portal.db import now_iso as _now_iso, today_str
        now_iso = _now_iso()
        today = today or today_str()
    except Exception:
        today = today or ""
    recordings = {}
    try:
        for row in db.conn.execute("SELECT status, COUNT(*) c FROM recordings GROUP BY status"):
            recordings[row["status"]] = int(row["c"])
    except Exception:
        pass
    live_classes = _count(
        db, "SELECT COUNT(*) FROM classes WHERE live_ends_at > ?", (now_iso or "",))
    # "online now": heartbeat inside the last 2 minutes (same rule the
    # recording worker uses to decide whether a class is live).
    online_cutoff = ""
    try:
        from datetime import datetime, timedelta
        online_cutoff = (datetime.now().astimezone()
                         - timedelta(minutes=2)).isoformat(timespec="seconds")
    except Exception:
        pass
    online_users = _count(
        db, "SELECT COUNT(DISTINCT user_id) FROM attendance WHERE last_seen >= ?",
        (online_cutoff,))
    present_today = _count(
        db, "SELECT COUNT(*) FROM attendance WHERE date=?", (today,))
    uploads_bytes = _count(db, "SELECT COALESCE(SUM(size),0) FROM books")
    recommendations = []
    if disks.get("db") and disks["db"]["used_pct"] >= 85:
        recommendations.append("فضای دیسک رو به اتمام است (بیش از ۸۵٪)؛ ضبط‌های قدیمی را حذف یا فضای سرور را افزایش دهید.")
    if load and os.cpu_count() and load[0] > os.cpu_count() * 1.5:
        recommendations.append("بار CPU بالاتر از ظرفیت پردازنده‌هاست؛ رندر ضبط‌ها را بررسی و ارتقا را برنامه‌ریزی کنید.")
    if mem_total_kb and mem_avail_kb and mem_avail_kb < mem_total_kb * 0.15:
        recommendations.append("حافظه رو به اتمام است (کمتر از ۱۵٪ آزاد)؛ بیشترین مصرف معمولاً رندر ضبط است، نه کلاس زنده.")
    if not recommendations:
        recommendations.append("وضعیت سرور در محدوده امن است؛ برای شروع سال تحصیلی ظرفیت پیشنهادی را ملاک برنامه‌ریزی قرار دهید.")
    return {
        "system": {
            "cores": os.cpu_count() or 1,
            "load": load,
            "cpu_percent": cpu_percent(),
            "mem_total_mb": mem_total_kb // 1024 if mem_total_kb else 0,
            "mem_available_mb": mem_avail_mb,
            "mem_used_pct": round(100.0 * (1 - mem_avail_kb / mem_total_kb), 1)
            if mem_total_kb and mem_avail_kb else 0.0,
            "uptime_sec": uptime_sec,
            "disks": disks,
        },
        "portal": {
            "db_size_bytes": _file_size(db_path),
            "users_by_role": role_counts,
            "users_total": sum(role_counts.values()),
            "classes_total": _count(db, "SELECT COUNT(*) FROM classes"),
            "live_classes": live_classes,
            "online_users": online_users,
            "present_today": present_today,
            "books_total": _count(db, "SELECT COUNT(*) FROM books"),
            "books_bytes": uploads_bytes,
            "whiteboard_strokes": _count(db, "SELECT COUNT(*) FROM whiteboard_strokes"),
            "recordings_by_status": recordings,
            "logs_total": _count(db, "SELECT COUNT(*) FROM system_logs"),
        },
        "capacity": capacity,
        "recommendations": recommendations,
    }


def _file_size(path):
    try:
        return os.path.getsize(path) if path and os.path.isfile(path) else 0
    except Exception:
        return 0
