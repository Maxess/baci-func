"""Delayed / off-peak recording render queue.

Recordings made in Galene are *not* rendered immediately. Each finished
recording becomes a job scheduled at::

    scheduled_at = finished_at + recording_delay_minutes

(optionally clamped to an off-peak window such as 22:00-06:00, and
optionally deferred while any class is live). A single worker process
renders one job at a time with low CPU priority (``nice``/``ionice``),
so live classes are never slowed down by transcoding.

Run:  python3 -m portal.recording_worker [--db data/portal.db] [--once]
In production run it as its own systemd service (deploy/systemd/).
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from portal.db import DB, now_iso  # noqa: E402


def parse_dt(value: str):
    try:
        return datetime.fromisoformat(value)
    except Exception:
        return None


def _time_in_window(now: datetime, start: str, end: str) -> bool:
    """HH:MM window, may wrap midnight (e.g. 22:00 -> 06:00)."""
    def to_min(v):
        h, m = v.split(":")[:2]
        return int(h) * 60 + int(m)
    cur = now.hour * 60 + now.minute
    s, e = to_min(start), to_min(end)
    if s <= e:
        return s <= cur < e
    return cur >= s or cur < e


def compute_scheduled_at(finished_at: datetime, delay_minutes: int, settings: dict) -> datetime:
    """Delay after the class, then (if configured) wait for off-peak window."""
    when = finished_at + timedelta(minutes=max(0, int(delay_minutes or 0)))
    start = (settings.get("recording_offpeak_start") or "").strip()
    end = (settings.get("recording_offpeak_end") or "").strip()
    if start and end and not _time_in_window(when, start, end):
        # push to the next window start
        h, m = (int(x) for x in start.split(":")[:2])
        candidate = when.replace(hour=h, minute=m, second=0, microsecond=0)
        if candidate <= when:
            candidate += timedelta(days=1)
        when = candidate
    return when


def active_class_count(db) -> int:
    """Classes with a heartbeat in the last 2 minutes count as live."""
    cutoff = (datetime.now().astimezone() - timedelta(minutes=2)).isoformat(timespec="seconds")
    row = db.conn.execute(
        "SELECT COUNT(DISTINCT class_id) c FROM attendance WHERE last_seen >= ?", (cutoff,)
    ).fetchone()
    return row["c"] or 0


def queue_recording(db, *, title, source_path, class_id=None, created_by=None,
                    delay_minutes=None, finished_at=None) -> int:
    settings = db.get_settings()
    if delay_minutes is None:
        delay_minutes = int(settings.get("recording_delay_minutes") or 0)
    finished_at = finished_at or datetime.now().astimezone()
    scheduled = compute_scheduled_at(finished_at, delay_minutes, settings)
    cur = db.execute(
        "INSERT INTO recordings(title,source_path,class_id,status,delay_minutes,"
        "scheduled_at,render_mode,created_at,created_by) VALUES(?,?,?,?,?,?,?,?,?)",
        (title, source_path, class_id, "scheduled", delay_minutes,
         scheduled.isoformat(timespec="seconds"),
         settings.get("recording_render_mode", "copy"), now_iso(), created_by),
    )
    return cur.lastrowid


def next_due_job(db, now=None):
    now = now or datetime.now().astimezone()
    settings = db.get_settings()
    start = (settings.get("recording_offpeak_start") or "").strip()
    end = (settings.get("recording_offpeak_end") or "").strip()
    if start and end and not _time_in_window(now, start, end):
        return None
    if settings.get("recording_only_when_no_class") == "1" and active_class_count(db) > 0:
        return None
    # one at a time: never pick a job while another is rendering
    busy = db.conn.execute(
        "SELECT COUNT(*) c FROM recordings WHERE status='rendering'"
    ).fetchone()["c"]
    if busy:
        return None
    return db.conn.execute(
        "SELECT * FROM recordings WHERE status='scheduled' AND scheduled_at <= ? "
        "ORDER BY scheduled_at, id LIMIT 1",
        (now.isoformat(timespec="seconds"),),
    ).fetchone()


def render_job(db, job, out_dir: str) -> bool:
    os.makedirs(out_dir, exist_ok=True)
    src = job["source_path"]
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    slug = os.path.splitext(os.path.basename(src or "recording"))[0] or f"rec-{job['id']}"
    # Galene stores one file per track (.webm/.mkv); transcoding muxes to
    # .mp4, "copy" mode keeps the original container/extension.
    ext = ".mp4" if (job["render_mode"] or "copy") == "transcode" else (
        os.path.splitext(src or "")[1] or ".webm")
    dst = os.path.join(out_dir, f"{slug}-{stamp}{ext}")
    db.execute("UPDATE recordings SET status='rendering', started_at=? WHERE id=?",
               (now_iso(), job["id"]))
    log_lines = []
    try:
        if not src or not os.path.isfile(src):
            raise RuntimeError(f"فایل ضبط پیدا نشد: {src}")
        mode = job["render_mode"] or "copy"
        if mode == "transcode":
            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg:
                raise RuntimeError("ffmpeg نصب نیست؛ render_mode را روی copy بگذارید یا ffmpeg نصب کنید")
            cmd = [ffmpeg, "-nostdin", "-y", "-i", src,
                   "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                   "-c:a", "aac", "-b:a", "96k", dst]
            nice = shutil.which("nice")
            if nice:
                cmd = [nice, "-n", "10"] + cmd
            log_lines.append("RUN: " + " ".join(cmd))
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=6 * 3600)
            log_lines.append(proc.stdout[-3000:])
            log_lines.append(proc.stderr[-3000:])
            if proc.returncode != 0 or not os.path.isfile(dst):
                raise RuntimeError(f"ffmpeg با کد {proc.returncode} خارج شد")
        else:  # copy / fast remux fallback: zero transcoding cost
            shutil.copyfile(src, dst)
            log_lines.append("copy (no transcode)")
        db.execute(
            "UPDATE recordings SET status='done', output_path=?, finished_at=?, log=? WHERE id=?",
            (dst, now_iso(), "\n".join(log_lines)[-4000:], job["id"]),
        )
        db.log_event("info", "recording", f"رندر ضبط انجام شد: {job['title']}")
        return True
    except Exception as exc:
        log_lines.append(f"ERROR: {exc}")
        db.execute(
            "UPDATE recordings SET status='failed', finished_at=?, log=? WHERE id=?",
            (now_iso(), "\n".join(log_lines)[-4000:], job["id"]),
        )
        db.log_event("error", "recording",
                     f"رندر ضبط ناموفق: {job['title']} — {exc}")
        return False


def run_loop(db_path: str, out_dir: str, once: bool = False, poll: int = 20):
    db = DB(db_path)
    while True:
        job = next_due_job(db)
        if job is not None:
            print(f"[worker] rendering job #{job['id']}: {job['title']}", flush=True)
            render_job(db, job, out_dir)
            print(f"[worker] job #{job['id']} finished", flush=True)
        if once:
            break
        time.sleep(poll)
    db.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description="Delayed recording render worker")
    ap.add_argument("--db", default=os.environ.get("PORTAL_DB", "data/portal.db"))
    ap.add_argument("--out-dir", default=os.environ.get("RECORDINGS_OUT", "data/recordings-out"))
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--poll", type=int, default=20)
    args = ap.parse_args(argv)
    run_loop(args.db, args.out_dir, once=args.once, poll=args.poll)


if __name__ == "__main__":
    main()
