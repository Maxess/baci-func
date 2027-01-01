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
import signal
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


def requeue_stale_render(db, out_dir=None) -> int:
    """Requeue jobs left in ``rendering`` by a crashed worker.

    A partial output is not a completed video and must not survive a restart.
    Cancelled rows are cleaned as well, so a cancel followed by a service
    restart cannot leave raw or partial files behind.
    """
    rows = db.conn.execute(
        "SELECT * FROM recordings WHERE status='rendering'"
    ).fetchall()
    for row in rows:
        note = (row["log"] or "") + "\nworker restart: رندر ناتمام دوباره به صف بازگشت"
        # A re-render keeps its previous MP4 in tracks_json for cleanup.  If
        # the worker crashed after claiming the new output, preserve that
        # previous path so the next attempt does not mistake it for a raw
        # video track.
        previous_output = ""
        if out_dir:
            try:
                from portal.session_recordings import existing_tracks
                for path in existing_tracks(row["tracks_json"] or ""):
                    if path == row["output_path"] or not os.path.isfile(path):
                        continue
                    if os.path.splitext(path.lower())[1] == ".mp4" \
                            and os.path.abspath(os.path.dirname(path)) == os.path.abspath(out_dir):
                        previous_output = path
                        break
            except Exception:
                pass
        if row["output_path"]:
            try:
                if os.path.lexists(row["output_path"]) and not os.path.isdir(row["output_path"]):
                    os.remove(row["output_path"])
            except OSError:
                pass
        db.execute(
            "UPDATE recordings SET status='scheduled', scheduled_at=?, "
            "started_at='', output_path=?, log=? WHERE id=? AND status='rendering'",
            (now_iso(), previous_output, note[-4000:], row["id"]),
        )
    for row in db.conn.execute(
            "SELECT * FROM recordings WHERE status='cancelled'").fetchall():
        cleanup_recording_sources(db, row, include_output=True)
        db.execute(
            "UPDATE recordings SET source_path='', tracks_json='[]', output_path='' "
            "WHERE id=? AND status='cancelled'", (row["id"],),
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


# Standard educational lesson profile: 720p max, ~600 kbps H.264 + 64 kbps
# AAC. Bitrate is capped (ABR) so a 45-minute class stays around ~200 MB
# instead of multi-GB raw WebM, while x264 medium keeps quality high.
TARGET_WIDTH = 1280
TARGET_HEIGHT = 720
VIDEO_BITRATE = "600k"
AUDIO_BITRATE = "64k"


def optimized_encode_args(preset: str = "medium", include_video_filter: bool = True):
    """ffmpeg output arguments for a compact, standard 720p/600k MP4.

    ``include_video_filter`` is false for the mux filtergraph: its canvas is
    already 1280x720 and adding ``-vf`` there would be a conflicting filter.
    """
    args = []
    if include_video_filter:
        args += ["-vf", (f"scale={TARGET_WIDTH}:{TARGET_HEIGHT}:"
                         "force_original_aspect_ratio=decrease:force_divisible_by=2")]
    args += [
        "-c:v", "libx264", "-preset", preset, "-threads", "0",
        "-b:v", VIDEO_BITRATE, "-maxrate", VIDEO_BITRATE,
        "-bufsize", "1200k", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", AUDIO_BITRATE, "-ac", "2",
        "-movflags", "+faststart",
    ]
    return args


def _rec_value(rec, key, default=""):
    try:
        return rec[key] if key in rec.keys() else default
    except (KeyError, TypeError):
        return default


def _recording_source_paths(rec):
    from portal.session_recordings import existing_tracks
    paths = []
    source = _rec_value(rec, "source_path")
    if source:
        paths.append(source)
    for path in existing_tracks(_rec_value(rec, "tracks_json")):
        if path not in paths:
            paths.append(path)
    return paths


def _unowned_labeled_session_tracks(db, rec, metadata_paths, extra_paths=None):
    """Return labeled siblings that arrived after this job was queued.

    A legacy job can be queued before the browser's first composite segment
    appears.  Rendering it as a teacher-only transcode would be misleading;
    the caller should fail and let the atomic scanner queue the complete
    session instead.  Explicitly queued tracks are owned and therefore do
    not trigger this guard.
    """
    from portal.session_recordings import (
        RECORDING_EXTS, group_session_files, is_composite_track,
    )
    source_candidates = [_rec_value(rec, "source_path")] + list(metadata_paths or [])
    source = next((p for p in source_candidates if p and
                   os.path.splitext(p.lower())[1] in {".webm", ".mkv", ".mov"} and
                   os.path.isfile(p)), "")
    if not source:
        return []
    folder = os.path.dirname(source) or "."
    settings = db.get_settings() if db is not None else {}
    try:
        if db is not None:
            settings.update(db.get_tenant_settings(
                int(_rec_value(rec, "tenant_id", 1) or 1)))
    except Exception:
        pass
    try:
        gap = int(settings.get("recording_session_gap_minutes") or 15)
    except (TypeError, ValueError):
        gap = 15
    excluded = {os.path.abspath(p) for p in
                [_rec_value(rec, "output_path")] + list(extra_paths or []) if p}
    candidates = [os.path.join(folder, fn) for fn in os.listdir(folder)
                  if os.path.splitext(fn.lower())[1] in RECORDING_EXTS
                  and os.path.abspath(os.path.join(folder, fn)) not in excluded]
    owned = {os.path.abspath(p) for p in source_candidates if p}
    for session in group_session_files(candidates, gap):
        if not any(os.path.abspath(m["path"]) == os.path.abspath(source)
                   for m in session):
            continue
        return [m for m in session
                if os.path.abspath(m["path"]) not in owned and
                (m.get("label") or is_composite_track(m))]
    return []


def cleanup_recording_sources(db, rec, include_output: bool = False, extra_paths=None):
    """Delete a job's raw sources and, when requested, its rendered files.

    Raw files shared with another recording row are protected.  The current
    job's output/partial output is always a removal candidate; an older
    output reused as another job's input remains protected when shared.
    """
    source_paths = _recording_source_paths(rec)
    output_paths = list(extra_paths or [])
    if include_output and _rec_value(rec, "output_path"):
        output_paths.append(_rec_value(rec, "output_path"))

    # Older mux rows may contain only the first raw file.  Include the other
    # files in that same Galene session when they are still on disk.  Do not
    # do this for MP4 output fallback paths (re-rendering uses those).
    source = _rec_value(rec, "source_path")
    protected = set()
    excluded_from_discovery = {
        os.path.abspath(p) for p in
        [_rec_value(rec, "output_path")] + list(extra_paths or []) if p
    }
    if source and os.path.splitext(source.lower())[1] in {".webm", ".mkv", ".mov"} \
            and os.path.isfile(source):
        try:
            from portal.session_recordings import (
                RECORDING_EXTS, group_session_files, is_composite_track,
            )
            folder = os.path.dirname(source)
            settings = db.get_settings()
            try:
                settings.update(db.get_tenant_settings(
                    int(_rec_value(rec, "tenant_id", 1) or 1)))
            except Exception:
                pass
            gap = int(settings.get("recording_session_gap_minutes") or 15)
            candidates = [os.path.join(folder, fn) for fn in os.listdir(folder)
                          if os.path.splitext(fn.lower())[1] in RECORDING_EXTS
                          and os.path.abspath(os.path.join(folder, fn))
                          not in excluded_from_discovery]
            for session in group_session_files(candidates, gap):
                if any(os.path.abspath(t["path"]) == os.path.abspath(source)
                       for t in session):
                    owned = {os.path.abspath(p) for p in source_paths}
                    # A newly arrived labeled track/composite may not have
                    # been scanned into this job yet.  Never let legacy
                    # session discovery delete that unowned timeline (or its
                    # raw siblings) after a successful render.
                    unowned_labeled = any(
                        os.path.abspath(meta["path"]) not in owned and
                        (meta.get("label") or is_composite_track(meta))
                        for meta in session)
                    if unowned_labeled:
                        # Keep the complete session for a later atomic scan;
                        # deleting even the explicitly listed raw sibling
                        # would make that retry less complete.
                        protected.update(os.path.abspath(meta["path"])
                                         for meta in session)
                    else:
                        for meta in session:
                            if meta["path"] not in source_paths:
                                source_paths.append(meta["path"])
                    break
        except Exception:
            # Session discovery is an optimization; cleanup must still use
            # the explicit source_path/tracks_json metadata if it fails.
            pass

    try:
        for row in db.conn.execute(
                "SELECT id, source_path, tracks_json FROM recordings WHERE id != ?",
                (_rec_value(rec, "id", -1),)):
            protected.update(os.path.abspath(p)
                             for p in _recording_source_paths(row) if p)
    except Exception:
        # If metadata cannot be read, fail closed for source files rather
        # than deleting a file that another job may still need.
        protected.update(os.path.abspath(p) for p in source_paths if p)

    removed = []
    seen = set()
    current_output = _rec_value(rec, "output_path")
    current_output_key = os.path.abspath(current_output) if current_output else ""
    for path, is_output in ([(p, False) for p in source_paths]
                            + [(p, True) for p in output_paths]):
        if not path:
            continue
        key = os.path.abspath(path)
        if not is_output and not include_output and key == current_output_key:
            # Never mistake the just-finished MP4 for a raw source when a
            # re-render metadata list happens to contain the same path.
            continue
        if key in seen or (key in protected
                           and not (is_output and key == current_output_key)):
            continue
        seen.add(key)
        try:
            if os.path.lexists(path) and not os.path.isdir(path):
                os.remove(path)
                removed.append(path)
        except OSError:
            # The worker/app will retry cleanup on cancellation or restart;
            # never turn a successful render into a failed one just because
            # a shared file is temporarily busy.
            pass
    return removed


def _job_status(db, job_id):
    if db is None or job_id is None:
        return None
    try:
        row = db.conn.execute(
            "SELECT status FROM recordings WHERE id=?", (job_id,)).fetchone()
        return row["status"] if row else None
    except Exception:
        return None


def _job_cancelled(db, job_id):
    # A missing row is also treated as cancelled: the delete endpoint may
    # have removed it while ffmpeg was running.
    return _job_status(db, job_id) in (None, "cancelled")


def _stop_process(proc):
    """Stop ffmpeg and any child processes, then reap it promptly."""
    if proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    except (OSError, AttributeError):
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=3)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (OSError, AttributeError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        pass


def _run_ffmpeg(cmd, log_lines, db=None, job_id=None):
    """Run ffmpeg and stop it as soon as the DB row is cancelled.

    The portal and worker are separate systemd processes.  The database is
    therefore the cancellation channel; polling is deliberately short so a
    cancel click stops the active encoder within a fraction of a second.
    """
    log_lines.append("RUN: " + " ".join(cmd))
    if db is not None and job_id is not None and _job_cancelled(db, job_id):
        return False, True
    popen_kwargs = {}
    if os.name == "posix":
        # A separate process group lets us stop the complete ffmpeg tree,
        # rather than leaving a child encoder alive after cancellation.
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, **popen_kwargs)
    cancelled = False
    deadline = time.monotonic() + 6 * 3600
    while True:
        if db is not None and job_id is not None and _job_cancelled(db, job_id):
            cancelled = True
            _stop_process(proc)
            out, err = proc.communicate()
            break
        if proc.poll() is not None:
            out, err = proc.communicate()
            # The cancel request may have arrived just as ffmpeg exited.
            cancelled = (db is not None and job_id is not None
                         and _job_cancelled(db, job_id))
            break
        if time.monotonic() >= deadline:
            _stop_process(proc)
            out, err = proc.communicate()
            log_lines.append("ffmpeg timeout after 6 hours")
            break
        try:
            out, err = proc.communicate(timeout=0.25)
            cancelled = (db is not None and job_id is not None
                         and _job_cancelled(db, job_id))
            break
        except subprocess.TimeoutExpired:
            continue
    log_lines.append((out or "")[-3000:])
    log_lines.append((err or "")[-3000:])
    if cancelled:
        log_lines.append("لغو شد: پروسهٔ ffmpeg متوقف گردید")
        return False, True
    return proc.returncode == 0, False


def _transcode_one(db, ffmpeg, src, dst, log_lines, job_id=None, preset="medium"):
    # Full server resources (all CPU threads), compact 720p/600k MP4.
    cmd = [ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-i", src] \
        + optimized_encode_args(preset) + [dst]
    ok, cancelled = _run_ffmpeg(cmd, log_lines, db=db, job_id=job_id)
    if cancelled:
        raise InterruptedError("cancelled")
    if not ok or not os.path.isfile(dst) or os.path.getsize(dst) == 0:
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
    """Render one queued recording into a compact 720p/600k MP4.

    Every mode produces an optimized H.264/AAC MP4 (no raw WebM copies):
    * ``mux``: legacy multi-track session joined into ONE MP4 (teacher
      full-frame, screenshare PiP / student tiles, mixed audio), with recovery
      for older recordings.  A ``classrecording`` composite instead uses its
      own timeline and never falls back to a teacher-only film.
    * ``transcode`` / ``mux`` single track: compact MP4, medium preset.
    * ``copy`` (fast): compact MP4 with ultrafast preset for fastest turnaround.

    Raw Galene source files are removed after a successful render (unless
    still referenced by another job).  Cancellation is checked both before
    and during ffmpeg, and all partial/source/output files are then removed.
    """
    from portal.session_recordings import (
        build_composite_command, build_mux_command, composite_tracks,
        existing_tracks, order_tracks, probe_streams, _file_meta,
    )

    src = _rec_value(job, "source_path")
    previous_output = _rec_value(job, "output_path")
    previous_key = os.path.abspath(previous_output) if previous_output else ""
    metadata_tracks = []
    try:
        metadata_tracks = existing_tracks(_rec_value(job, "tracks_json"))
    except Exception:
        metadata_tracks = []
    # On a re-render the previous MP4 is retained in tracks_json solely so
    # cancel/delete can find it.  It is not an additional video track when
    # raw tracks are available; if it is the only input, use it as fallback.
    tracks = [t for t in metadata_tracks if os.path.isfile(t)
              and (not previous_key or os.path.abspath(t) != previous_key)]
    if not tracks and previous_output and os.path.isfile(previous_output):
        tracks = [previous_output]
    if not tracks and src and os.path.isfile(src) \
            and (not previous_key or os.path.abspath(src) != previous_key):
        tracks = [src]
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    slug = os.path.splitext(os.path.basename(src or "recording"))[0] \
        or f"rec-{job['id']}"
    # The job id prevents two jobs with the same Galene filename from
    # overwriting each other's output when they start in the same second.
    dst = os.path.join(out_dir, f"{slug}-{stamp}-{job['id']}.mp4")
    mode = _rec_value(job, "render_mode", "copy") or "copy"
    track_metas = [_file_meta(t) for t in tracks]
    composed = composite_tracks(track_metas)
    # Keep expectations from the queued metadata, not just from files that
    # still exist.  Otherwise a missing composite segment could make an
    # unlabeled raw camera look like a valid legacy transcode job.
    metadata_paths = list(metadata_tracks)
    if src and src not in metadata_paths:
        metadata_paths.append(src)
    metadata_metas = [_file_meta(t) for t in metadata_paths]
    expected_composites = composite_tracks(metadata_metas)
    present_paths = {m["path"] for m in track_metas}
    missing_composites = [m for m in expected_composites
                          if m["path"] not in present_paths]
    # Galene's diskwriter emits labeled WebM/MKV sources.  An MP4 in the
    # metadata is normally the previous rendered output used for re-render;
    # its generated filename must not be mistaken for a new raw stream.
    labeled_raw_metadata = any(
        str(m.get("label") or "") and
        os.path.splitext(m["path"])[1].lower() != ".mp4"
        for m in metadata_metas)
    log_lines = [f"tracks: {len(tracks)} mode={mode} "
                 f"composite_segments={len(composed)} "
                 f"profile={TARGET_HEIGHT}p/{VIDEO_BITRATE}"]
    # Keep the original metadata for cleanup even if the HTTP cancel endpoint
    # has already cleared the row while this worker is stopping ffmpeg.
    job_data = dict(job)
    job_data["output_path"] = dst

    def cancel_render():
        extras = [dst]
        if previous_output and previous_output != dst:
            extras.append(previous_output)
        removed = cleanup_recording_sources(
            db, job_data, include_output=True, extra_paths=extras)
        note = (f"پروسه متوقف و {len(removed)} فایل مرتبط حذف شد")
        log_lines.append(note)
        db.execute(
            "UPDATE recordings SET status='cancelled', source_path='', "
            "tracks_json='[]', output_path='', finished_at=?, log=? "
            "WHERE id=? AND status='cancelled'",
            (now_iso(), "\n".join(log_lines)[-4000:], job["id"]),
        )
        try:
            db.log_event("info", "recording", f"رندر ضبط لغو شد: {_rec_value(job, 'title')}")
        except Exception:
            pass
        return False

    completed = False
    try:
        os.makedirs(out_dir, exist_ok=True)
        # Claim the job atomically.  If the user cancelled it after the
        # queue scan but before this update, never start a new encoder.
        claimed = db.execute(
            "UPDATE recordings SET status='rendering', started_at=?, output_path=? "
            "WHERE id=? AND status='scheduled'",
            (now_iso(), dst, job["id"]),
        )
        if claimed.rowcount != 1:
            if _job_cancelled(db, job["id"]):
                return cancel_render()
            return False
        if _job_cancelled(db, job["id"]):
            return cancel_render()
        if not tracks:
            raise RuntimeError(f"فایل ضبط پیدا نشد: {src}")
        unowned_labeled = _unowned_labeled_session_tracks(
            db, job_data, metadata_paths, extra_paths=[dst, previous_output])
        if unowned_labeled:
            raise RuntimeError(
                "منابع برچسب‌دار جدید در جلسه ظاهر شده‌اند؛ برای رندر کامل، اسکن مجدد لازم است")
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise RuntimeError("ffmpeg نصب نیست؛ برای رندر ضبط لازم است")
        preset = "ultrafast" if mode == "copy" else "medium"
        if missing_composites:
            raise RuntimeError(
                "یک یا چند قطعهٔ استریم یکپارچه کلاس حذف شده‌اند؛ منابع نگه داشته شدند")
        if composed:
            # The browser has already made the all-source layout and audio
            # mix.  Never replace a failed composite with a teacher-only
            # transcode: that would silently discard the class timeline.
            ffprobe = shutil.which("ffprobe")
            if not ffprobe:
                raise RuntimeError(
                    "ffprobe نصب نیست؛ برای بررسی صدای ضبط یکپارچه لازم است")
            probes = {m["path"]: probe_streams(ffprobe, m["path"], strict=True)
                      for m in composed}
            cmd = build_composite_command(
                ffmpeg, tracks=composed, probes=probes, dst=dst,
                preset=preset)
            ok, cancelled = _run_ffmpeg(cmd, log_lines, db=db, job_id=job["id"])
            if cancelled:
                raise InterruptedError("cancelled")
            if not ok or not os.path.isfile(dst) or os.path.getsize(dst) == 0:
                raise RuntimeError(
                    "رندر استریم یکپارچه کلاس ناموفق بود؛ منابع اصلی نگه داشته شدند")
            output_probe = probe_streams(ffprobe, dst, strict=True)
            if (not output_probe.get("probed") or
                    not output_probe.get("has_video") or
                    not output_probe.get("has_audio")):
                raise RuntimeError(
                    "خروجی composite تصویر یا صدای کلاس را ندارد؛ منابع نگه داشته شدند")
            log_lines.append(
                f"composite timeline: {len(composed)} segment(s); "
                "layout and mixed classroom audio preserved")
        elif expected_composites or labeled_raw_metadata:
            # New Galene files carry their stream label.  If such a recording
            # has no classrecording segment, rendering a raw camera (or the
            # legacy teacher-only mux fallback) would silently omit the
            # whiteboard and possibly the classroom mix.  Keep the sources
            # for a retry rather than claiming a complete class film.
            raise RuntimeError(
                "ضبط جدید بدون استریم یکپارچهٔ کلاس است؛ منابع نگه داشته شدند")
        elif mode == "mux" and len(tracks) > 1:
            ordered = order_tracks(track_metas, _teacher_username(db, job_data))
            primary = ordered["primary"]
            ffprobe = shutil.which("ffprobe")
            probes = {m["path"]: probe_streams(ffprobe, m["path"]) for m in track_metas}
            cmd = build_mux_command(
                ffmpeg, primary=primary, screen=ordered["screen"],
                students=ordered["students"], probes=probes, dst=dst,
                preset="medium")
            mux_ok = False
            try:
                ok, cancelled = _run_ffmpeg(cmd, log_lines, db=db, job_id=job["id"])
                if cancelled:
                    raise InterruptedError("cancelled")
                mux_ok = ok and os.path.isfile(dst) and os.path.getsize(dst) > 0
            except InterruptedError:
                raise
            except Exception as exc:  # noqa: BLE001
                log_lines.append(f"MUX attempt failed: {exc}")
            if _job_cancelled(db, job["id"]):
                raise InterruptedError("cancelled")
            if not mux_ok:
                # Legacy recordings have no browser composite.  Retain the
                # old recovery path only for those files, never for a
                # all-source composite that failed to render.
                log_lines.append("mux ناموفق؛ بازگشت به تبدیل ترک اصلی (دبیر)")
                try:
                    if os.path.lexists(dst):
                        os.remove(dst)
                except OSError:
                    pass
                _transcode_one(db, ffmpeg, primary["path"], dst, log_lines,
                               job_id=job["id"], preset="medium")
            else:
                log_lines.append(
                    f"mux یکپارچه: primary={primary['username'] or '?'} "
                    f"screen={'بله' if ordered['screen'] else 'خیر'} "
                    f"students={len(ordered['students'])}")
        else:
            _transcode_one(db, ffmpeg, tracks[0], dst, log_lines,
                           job_id=job["id"], preset=preset)
        # If Galene finalized a new labeled sibling while ffmpeg was run,
        # do not publish a partial legacy render as a completed class film.
        unowned_labeled = _unowned_labeled_session_tracks(
            db, job_data, metadata_paths, extra_paths=[dst, previous_output])
        if unowned_labeled:
            raise RuntimeError(
                "یک منبع جدید در حین رندر ظاهر شد؛ خروجی ناقص منتشر نشد")
        if _job_cancelled(db, job["id"]):
            raise InterruptedError("cancelled")
        if not os.path.isfile(dst) or os.path.getsize(dst) == 0:
            raise RuntimeError("ffmpeg خروجی خالی ساخت")
        finished = db.execute(
            "UPDATE recordings SET status='done', output_path=?, finished_at=?, log=? "
            "WHERE id=? AND status='rendering'",
            (dst, now_iso(), "\n".join(log_lines)[-4000:], job["id"]),
        )
        if finished.rowcount != 1:
            if _job_cancelled(db, job["id"]):
                raise InterruptedError("cancelled")
            raise RuntimeError("وضعیت رندر تغییر کرد")
        completed = True

        # Remove both raw tracks and the previous rendered version (when this
        # is a re-render), but never the newly completed output.
        extras = [previous_output] if previous_output and previous_output != dst else []
        removed = cleanup_recording_sources(
            db, job_data, include_output=False, extra_paths=extras)
        if removed:
            log_lines.append(f"منابع اولیه/نسخهٔ قبلی حذف شدند: {len(removed)} فایل")
        # Do not leave stale source references behind: they would protect a
        # shared raw file forever and make a later cleanup impossible.
        db.execute(
            "UPDATE recordings SET source_path='', tracks_json='[]', log=? "
            "WHERE id=? AND status='done'",
            ("\n".join(log_lines)[-4000:], job["id"]),
        )
        db.log_event("info", "recording", f"رندر ضبط انجام شد: {_rec_value(job, 'title')}")
        return True
    except InterruptedError:
        return cancel_render()
    except Exception as exc:
        if _job_cancelled(db, job["id"]):
            return cancel_render()
        if completed:
            # The MP4 is already committed as done.  A logging/cleanup error
            # must never delete that completed video or flip it to failed.
            log_lines.append(f"ERROR after completed render: {exc}")
            try:
                db.execute("UPDATE recordings SET log=? WHERE id=? AND status='done'",
                           ("\n".join(log_lines)[-4000:], job["id"]))
            except Exception:
                pass
            return True
        log_lines.append(f"ERROR: {exc}")
        try:
            if os.path.lexists(dst):
                os.remove(dst)
        except OSError:
            pass
        # A failed re-render keeps the previous completed video available.
        restore = previous_output if previous_output and os.path.isfile(previous_output) else ""
        db.execute(
            "UPDATE recordings SET status='failed', output_path=?, finished_at=?, log=? "
            "WHERE id=? AND status='rendering'",
            (restore, now_iso(), "\n".join(log_lines)[-4000:], job["id"]),
        )
        try:
            db.log_event("error", "recording",
                         f"رندر ضبط ناموفق: {_rec_value(job, 'title')} — {exc}")
        except Exception:
            pass
        return False



def refresh_expired_classes(db):
    """Apply the same five-minute teacher-return rule without HTTP traffic.

    The import is local because portal.app imports this worker for queue
    helpers.  By the time run_loop calls this function both modules are
    initialized; keeping the lifecycle rule in one place avoids two
    different auto-close implementations drifting apart.
    """
    from portal.app import refresh_class_live
    rows = db.conn.execute(
        "SELECT * FROM classes WHERE live_ends_at <> ''").fetchall()
    for cls in rows:
        try:
            refresh_class_live(db, cls)
        except Exception as exc:  # noqa: BLE001
            print(f"[worker] class refresh failed for {cls['id']}: {exc}", flush=True)


_recording_stop_succeeded = set()
_recording_stop_last_attempt = {}


def stop_closed_class_recorders(db):
    """Retry the Galene stop request for closed classes after an outage.

    The web request makes a best-effort stop as well.  The worker repeats
    unsuccessful requests without hammering a media service that is down;
    successful class/end pairs are remembered only for this worker process.
    """
    from portal.app import class_is_live
    from portal.galene_sync import stop_class_recording

    rows = db.conn.execute(
        "SELECT * FROM classes WHERE live_ends_at <> ''").fetchall()
    now = time.monotonic()
    closed_keys = set()
    for cls in rows:
        if class_is_live(cls):
            continue
        key = (int(cls["id"]), cls["live_ends_at"])
        closed_keys.add(key)
        if key in _recording_stop_succeeded:
            continue
        if now - _recording_stop_last_attempt.get(key, -30) < 30:
            continue
        _recording_stop_last_attempt[key] = now
        if stop_class_recording(db, cls):
            _recording_stop_succeeded.add(key)
    # A reactivated class gets a new live_ends_at key; discard old entries
    # so a long-running worker does not grow them without bound.
    for key in list(_recording_stop_succeeded):
        if key not in closed_keys:
            _recording_stop_succeeded.discard(key)
    for key in list(_recording_stop_last_attempt):
        if key not in closed_keys:
            _recording_stop_last_attempt.pop(key, None)


def scan_closed_recordings(db, root: str = None) -> dict:
    """Retry render discovery for classes whose live period has ended.

    This is intentionally separate from the normal due-job lookup: a raw
    file may still be open just after a teacher disconnects, and the
    stability check in ``scan_recordings`` keeps it out of the queue until
    Galene has finalized it.
    """
    refresh_expired_classes(db)
    stop_closed_class_recorders(db)
    from portal.session_recordings import scan_recordings
    root = root or os.environ.get(
        "GALENE_RECORDINGS_DIR",
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "galene", "recordings"))
    return scan_recordings(db, root, stable_sec=120, only_closed=True)


def run_loop(db_path: str, out_dir: str, once: bool = False, poll: int = 5):
    db = DB(db_path)
    requeue_stale_render(db, out_dir)
    last_scan = 0.0
    while True:
        now = time.monotonic()
        if now - last_scan >= 30:
            try:
                scan_closed_recordings(db)
            except Exception as exc:  # noqa: BLE001
                # A transient filesystem/DB error must not stop rendering
                # jobs that are already in the queue.
                print(f"[worker] closed-class scan failed: {exc}", flush=True)
            last_scan = now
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
