"""Delayed recording render queue — immediate, full-speed render after Delay.

Recordings made in Galene become a job scheduled at::

    scheduled_at = finished_at + recording_delay_minutes

As soon as that Delay passes, the worker renders the job at full server
resources (all CPU threads, normal scheduling priority, no off-peak or
live-class gate) so the lesson video is ready at the earliest opportunity.
One job runs at a time; a job left in ``rendering`` by a crashed worker is
automatically requeued on startup so the queue can never get stuck.

Run:  python3 -m portal.recording_worker [--db data/portal.db] [--once]
In production run it as its own systemd service (deploy/systemd/).
"""
from __future__ import annotations

import argparse
import json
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


def compute_scheduled_at(finished_at: datetime, delay_minutes: int, settings: dict = None) -> datetime:
    """Delay after the class; after that the job is due immediately.

    ``settings`` is accepted for backwards compatibility with older callers
    and stored off-peak settings; it no longer defers rendering.
    """
    return finished_at + timedelta(minutes=max(0, int(delay_minutes or 0)))


def requeue_stale_render(db) -> int:
    """Requeue any 'rendering' job left behind by a previous worker process.

    There is only one worker, so at startup every 'rendering' row belongs to
    a dead/crashed run. Resetting it to 'scheduled' makes it render at once
    instead of staying in the queue forever.
    """
    rows = db.conn.execute(
        "SELECT id, log FROM recordings WHERE status='rendering'"
    ).fetchall()
    for row in rows:
        note = (row["log"] or "") + "\nworker restart: رندر ناتمام دوباره به صف بازگشت"
        db.execute(
            "UPDATE recordings SET status='scheduled', scheduled_at=?, "
            "started_at='', log=? WHERE id=?",
            (now_iso(), note[-4000:], row["id"]),
        )
    return len(rows)


def queue_recording(db, *, title, source_path, class_id=None, created_by=None,
                    delay_minutes=None, finished_at=None, tracks=None,
                    tenant_id=None, settings=None) -> int:
    # Callers in the HTTP layer pass effective_settings(db, user) so the
    # school's own render mode / delay (tenant_settings) actually applies.
    settings = settings if settings is not None else db.get_settings()
    if delay_minutes is None:
        delay_minutes = int(settings.get("recording_delay_minutes") or 0)
    finished_at = finished_at or datetime.now().astimezone()
    scheduled = compute_scheduled_at(finished_at, delay_minutes, settings)
    tracks = [t for t in (tracks or []) if t]
    if tracks and not source_path:
        source_path = tracks[0]
    if tenant_id is None:
        tenant_id = 1
        try:
            if class_id:
                row = db.conn.execute(
                    "SELECT tenant_id FROM classes WHERE id=?", (class_id,)).fetchone()
                if row and "tenant_id" in row.keys():
                    tenant_id = int(row["tenant_id"] or 1)
            elif created_by:
                row = db.conn.execute(
                    "SELECT tenant_id FROM users WHERE id=?", (created_by,)).fetchone()
                if row and "tenant_id" in row.keys():
                    tenant_id = int(row["tenant_id"] or 1)
        except Exception:
            tenant_id = 1
    cur = db.execute(
        "INSERT INTO recordings(title,source_path,class_id,status,delay_minutes,"
        "scheduled_at,render_mode,created_at,created_by,tenant_id,tracks_json) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (title, source_path, class_id, "scheduled", delay_minutes,
         scheduled.isoformat(timespec="seconds"),
         settings.get("recording_render_mode", "mux"), now_iso(), created_by,
         int(tenant_id or 1), json.dumps(tracks, ensure_ascii=False)),
    )
    return cur.lastrowid


def next_due_job(db, now=None):
    """Return the oldest due job, regardless of off-peak window or live class."""
    now = now or datetime.now().astimezone()
    # one at a time: never pick a job while another is rendering
    busy = db.conn.execute(
        "SELECT COUNT(*) c FROM recordings WHERE status='rendering'"
    ).fetchone()["c"]
    if busy:
        return None
    rows = db.conn.execute(
        "SELECT * FROM recordings WHERE status='scheduled' "
        "ORDER BY scheduled_at, id"
    ).fetchall()
    for row in rows:
        due = parse_dt(row["scheduled_at"])
        # Unparseable/empty scheduled_at is treated as due immediately so a
        # bad timestamp can never strand a recording in the queue.
        if due is None or due <= now:
            return row
    return None


def _run_ffmpeg(cmd, log_lines) -> bool:
    log_lines.append("RUN: " + " ".join(cmd))
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=6 * 3600)
    log_lines.append(proc.stdout[-3000:])
    log_lines.append(proc.stderr[-3000:])
    return proc.returncode == 0


def _transcode_one(db, ffmpeg, src, dst, log_lines) -> bool:
    # Full server resources: all CPU threads, ultrafast preset, no nice/ionice.
    cmd = [ffmpeg, "-nostdin", "-y", "-i", src,
           "-c:v", "libx264", "-preset", "ultrafast", "-threads", "0", "-crf", "23",
           "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", dst]
    if not _run_ffmpeg(cmd, log_lines) or not os.path.isfile(dst) \
            or os.path.getsize(dst) == 0:
        raise RuntimeError("ffmpeg تبدیل ناموفق بود")
    return True


def _teacher_username(db, job):
    try:
        if not job["class_id"]:
            return ""
        row = db.conn.execute(
            "SELECT u.username FROM classes c JOIN users u ON u.id=c.teacher_id "
            "WHERE c.id=?", (job["class_id"],)).fetchone()
        return row["username"] if row else ""
    except Exception:
        return ""


def render_job(db, job, out_dir: str) -> bool:
    """Render one queued recording.

    Single-file jobs keep the legacy behaviour (copy fast-remux or plain
    transcode). Multi-track session jobs in ``mux`` mode are composited
    into ONE mp4 (teacher full-frame, screenshare PiP / student tiles,
    mixed audio) with an automatic fallback to transcoding the primary
    (teacher) track alone — a playable lesson video either way.
    """
    from portal.session_recordings import (
        build_mux_command, existing_tracks, order_tracks, probe_streams,
        _file_meta,
    )
    os.makedirs(out_dir, exist_ok=True)
    src = job["source_path"]
    tracks = []
    try:
        tracks = [t for t in existing_tracks(
            job["tracks_json"] if "tracks_json" in job.keys() else "")
            if os.path.isfile(t)]
    except Exception:
        tracks = []
    if not tracks and src and os.path.isfile(src):
        tracks = [src]
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    slug = os.path.splitext(os.path.basename(src or "recording"))[0] \
        or f"rec-{job['id']}"
    mode = job["render_mode"] or "copy"
    log_lines = [f"tracks: {len(tracks)} mode={mode}"]
    # Only transcode/mux produce MP4. 'copy' copies the raw bytes of one
    # file and must keep its real extension (a .webm copied to .mp4 is NOT
    # a playable MP4).
    wants_mp4 = mode in ("transcode", "mux")
    ext = ".mp4" if wants_mp4 else (os.path.splitext(src or "")[1] or ".webm")
    dst = os.path.join(out_dir, f"{slug}-{stamp}{ext}")
    db.execute("UPDATE recordings SET status='rendering', started_at=? WHERE id=?",
               (now_iso(), job["id"]))
    try:
        if not tracks:
            raise RuntimeError(f"فایل ضبط پیدا نشد: {src}")
        ffmpeg = shutil.which("ffmpeg")
        if mode == "mux" and len(tracks) > 1:
            if not ffmpeg:
                raise RuntimeError("ffmpeg نصب نیست؛ render_mode را روی copy بگذارید یا ffmpeg نصب کنید")
            metas = [_file_meta(t) for t in tracks]
            ordered = order_tracks(metas, _teacher_username(db, job))
            primary = ordered["primary"]
            ffprobe = shutil.which("ffprobe")
            probes = {m["path"]: probe_streams(ffprobe, m["path"]) for m in metas}
            cmd = build_mux_command(
                ffmpeg, primary=primary, screen=ordered["screen"],
                students=ordered["students"], probes=probes, dst=dst)
            mux_ok = False
            try:
                mux_ok = _run_ffmpeg(cmd, log_lines) \
                    and os.path.isfile(dst) and os.path.getsize(dst) > 0
            except Exception as exc:  # noqa: BLE001
                log_lines.append(f"MUX attempt failed: {exc}")
            if not mux_ok:
                log_lines.append("mux ناموفق؛ بازگشت به تبدیل ترک اصلی (دبیر)")
                if os.path.isfile(dst):
                    os.remove(dst)
                _transcode_one(db, ffmpeg, primary["path"], dst, log_lines)
            else:
                log_lines.append(
                    f"mux یکپارچه: primary={primary['username'] or '?'} "
                    f"screen={'بله' if ordered['screen'] else 'خیر'} "
                    f"students={len(ordered['students'])}")
        elif mode == "transcode" or (mode == "mux" and len(tracks) == 1):
            if not ffmpeg:
                raise RuntimeError("ffmpeg نصب نیست؛ render_mode را روی copy بگذارید یا ffmpeg نصب کنید")
            _transcode_one(db, ffmpeg, tracks[0], dst, log_lines)
        else:  # copy / fast remux fallback: zero transcoding cost
            shutil.copyfile(tracks[0], dst)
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

def run_loop(db_path: str, out_dir: str, once: bool = False, poll: int = 5):
    db = DB(db_path)
    requeue_stale_render(db)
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
    ap.add_argument("--poll", type=int, default=5)
    args = ap.parse_args(argv)
    run_loop(args.db, args.out_dir, once=args.once, poll=args.poll)


if __name__ == "__main__":
    main()
