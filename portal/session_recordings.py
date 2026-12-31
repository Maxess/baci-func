"""Session grouping + single-MP4 muxing for Galene raw recordings.

How Galene stores a recording (galene/diskwriter): one multi-track file
per participant connection in ``recordings/<group>/`` named
``<YYYY-MM-DDTHH:MM:SS.mmm>-<username>[-NN].<webm|mkv>`` (audio+video
in the same file; a new file starts when the resolution changes).
Screenshare is another connection of the same user, so it lands as a
later file (often with the ``-NN`` collision suffix) for that username.

This module turns those per-participant files into one lesson video:

* ``parse_galene_recording_name`` — timestamp/username out of a filename
* ``group_session_files`` — cluster files of one class period together
  (gap-based: a new session starts after a quiet gap)
* ``order_tracks`` — teacher camera first, teacher screenshare second,
  then students by join time
* ``build_mux_command`` — one ffmpeg filtergraph: teacher full-frame,
  screenshare PiP (or student tiles strip), all audio mixed
  (teacher full volume, students attenuated)
* ``scan_recordings`` — used by the portal scan button in "mux" mode:
  one queued job per session instead of one per file

The worker always falls back to a plain transcode of the primary track
if the composite filtergraph fails, so a lesson video is produced
either way.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import datetime, timedelta

RECORDING_EXTS = {".webm", ".mkv", ".mp4", ".mov"}
_NAME_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?(?:-(.+))?$")
_CANVAS_W, _CANVAS_H = 1280, 720
_PIP_W, _PIP_H = 640, 360
_TILE_W, _TILE_H = 320, 180


def parse_galene_recording_name(filename: str) -> dict:
    """{'started_at': aware datetime|None, 'username': str, 'counter': int}."""
    base = os.path.basename(filename or "")
    stem, ext = os.path.splitext(base)
    if ext.lower() not in RECORDING_EXTS:
        return {"started_at": None, "username": "", "counter": 0}
    m = _NAME_RE.match(stem)
    if not m:
        return {"started_at": None, "username": "", "counter": 0}
    try:
        started = datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")
        started = started.astimezone()
    except Exception:
        started = None
    username = (m.group(2) or "").strip()
    counter = 0
    tail = re.search(r"-(\d{2})$", username)
    if tail and username[:tail.start()]:
        # Galene appends -01/-02 only on filename collisions (2nd file
        # of the same user second = screenshare or resolution change).
        counter = int(tail.group(1))
        username = username[:tail.start()]
    return {"started_at": started, "username": username, "counter": counter}


def _file_meta(path):
    info = parse_galene_recording_name(path)
    try:
        mtime = datetime.fromtimestamp(os.path.getmtime(path)).astimezone()
    except Exception:
        mtime = info["started_at"]
    return {"path": path, "started_at": info["started_at"] or mtime,
            "mtime": mtime, "username": info["username"],
            "counter": info["counter"]}


def group_session_files(paths, gap_minutes: int = 15):
    """Cluster recording files into sessions by time gap (per group dir).

    The minimum gap is five minutes so a teacher reconnect inside Galene's
    pause window remains one logical lesson even when an administrator has
    configured a shorter ordinary session gap.
    """
    metas = sorted((_file_meta(p) for p in paths),
                   key=lambda m: (m["started_at"] or m["mtime"]))
    gap = timedelta(minutes=max(1, int(gap_minutes or 15), 5))
    sessions, current = [], []
    for meta in metas:
        if current:
            prev = current[-1]["started_at"] or current[-1]["mtime"]
            now = meta["started_at"] or meta["mtime"]
            if prev and now and (now - prev) > gap:
                sessions.append(current)
                current = []
        current.append(meta)
    if current:
        sessions.append(current)
    return sessions


def order_tracks(metas, teacher_username: str = ""):
    """Return {'primary', 'screen', 'students'} metas (any may be None/[]).

    Primary = teacher's earliest file (or earliest overall), screen =
    teacher's next video file (screenshare/resolution-change segment),
    students = everyone else by start time.
    """
    metas = sorted(metas, key=lambda m: (m["started_at"] or m["mtime"]))
    teacher = [m for m in metas if teacher_username and m["username"] == teacher_username]
    primary = teacher[0] if teacher else (metas[0] if metas else None)
    rest = [m for m in metas if m is not primary]
    screen = None
    if teacher_username:
        screen = next((m for m in rest if m["username"] == teacher_username), None)
        if screen is not None:
            rest = [m for m in rest if m is not screen]
    return {"primary": primary, "screen": screen, "students": rest}


def probe_streams(ffprobe_path, path) -> dict:
    """Best-effort stream probe; Galene camera files are A/V, so the
    fallback assumes both (the worker's fallback ladder covers misses)."""
    if ffprobe_path:
        try:
            proc = subprocess.run(
                [ffprobe_path, "-v", "quiet", "-print_format", "json",
                 "-show_streams", path],
                capture_output=True, text=True, timeout=30)
            if proc.returncode == 0:
                data = json.loads(proc.stdout or "{}")
                types = {s.get("codec_type") for s in data.get("streams", [])}
                if types:
                    return {"has_video": "video" in types,
                            "has_audio": "audio" in types}
        except Exception:
            pass
    return {"has_video": True, "has_audio": True}


def _scale_filter(label_in, label_out, w, h):
    return (f"[{label_in}]scale={w}:{h}:force_original_aspect_ratio=increase,"
            f"crop={w}:{h},fps=30,setpts=PTS-STARTPTS[{label_out}]")


def build_mux_command(ffmpeg_path, *, primary, screen, students, probes, dst,
                      preset="medium"):
    """Assemble the composite ffmpeg command.

    Inputs are ordered primary, screen, students... (only files that
    exist). ``probes`` maps path -> {'has_video','has_audio'}.
    Layout: teacher full-frame 1280x720; screenshare PiP bottom-right,
    else up to 4 student tiles (320x180) along the bottom edge.
    Audio: every existing audio track mixed — primary full volume,
    screenshare muted, students at 0.6 — ending with the primary track.
    """
    inputs = [primary] + ([screen] if screen else []) + list(students or [])
    cmd = [ffmpeg_path, "-nostdin", "-loglevel", "error", "-y"]
    for meta in inputs:
        cmd += ["-i", meta["path"]]
    filters = []
    filters.append(_scale_filter("0:v", "v0", _CANVAS_W, _CANVAS_H))
    chain = "v0"
    tiles = ([screen] if screen else list((students or [])[:4]))
    for pos, meta in enumerate(take_tiles(inputs, tiles), start=1):
        idx = inputs.index(meta)
        if not probes.get(meta["path"], {}).get("has_video", True):
            continue
        size_w, size_h = ((_PIP_W, _PIP_H) if screen else (_TILE_W, _TILE_H))
        filters.append(_scale_filter(f"{idx}:v", f"v{idx}", size_w, size_h))
        if screen:
            x, y = f"W-w-16", f"H-h-16"
        else:
            x, y = str((pos - 1) * _TILE_W), str(_CANVAS_H - _TILE_H)
        filters.append(f"[{chain}][v{idx}]overlay=x={x}:y={y}[v{chain}n]")
        chain = f"v{chain}n"
    audio_labels = []
    for idx, meta in enumerate(inputs):
        if not probes.get(meta["path"], {}).get("has_audio", True):
            continue
        if screen is not None and meta is screen:
            weight = 0.0
        elif idx == 0:
            weight = 1.0
        else:
            weight = 0.6
        filters.append(f"[{idx}:a]aresample=48000,volume={weight},"
                       f"asetpts=PTS-STARTPTS[a{idx}]")
        audio_labels.append(f"[a{idx}]")
    if audio_labels:
        filters.append("".join(audio_labels)
                       + f"amix=inputs={len(audio_labels)}:duration=first:"
                         f"dropout_transition=0[aout]")
    cmd += ["-filter_complex", ";".join(filters), "-map", f"[{chain}]"]
    if audio_labels:
        cmd += ["-map", "[aout]"]
    else:
        cmd += ["-an"]
    from portal.recording_worker import optimized_encode_args
    # The filtergraph already renders the 1280x720 canvas; do not add a
    # second -vf alongside -filter_complex.
    cmd += optimized_encode_args(preset, include_video_filter=False) + ["-shortest", dst]
    return cmd


def take_tiles(inputs, tiles):
    out = []
    for t in tiles:
        if t in inputs and t not in out:
            out.append(t)
    return out


def existing_tracks(tracks_json: str):
    try:
        data = json.loads(tracks_json or "[]")
        return [p for p in data if isinstance(p, str) and p]
    except Exception:
        return []


def session_title(group_name: str, metas) -> str:
    # Galene names files in the server's local timezone; show the exact same
    # moment in Tehran/Jalali as "رندر از" and the rest of the UI clock.
    from portal.db import fa_datetime_str
    first = metas[0]["started_at"] if metas else None
    when = fa_datetime_str(first.isoformat()) if first else ""
    label = group_name or "class"
    return f"جلسه {label}" + (f" — {when}" if when else "")


def _class_for_group_dir(db, parent):
    row = db.conn.execute(
        "SELECT * FROM classes WHERE slug=? OR galene_group=? LIMIT 1",
        (parent, parent)).fetchone()
    if row:
        return row
    m = re.match(r"^t(\d+)-(.+)$", parent or "")
    if m:
        return db.conn.execute(
            "SELECT * FROM classes WHERE tenant_id=? AND (slug=? OR galene_group=?) LIMIT 1",
            (int(m.group(1)), m.group(2), m.group(2))).fetchone()
    return None


def scan_recordings(db, root, created_by=None, stable_sec: int = 120,
                    settings=None, only_closed: bool = False,
                    group_name: str = None) -> dict:
    """Queue one render job per session (mux mode) or per file (copy mode).

    Files modified within ``stable_sec`` are skipped (still recording).
    ``settings`` should be the caller's effective (tenant-aware) settings;
    defaults to global settings for worker/CLI callers.  ``only_closed``
    limits the scan to classes whose live period has ended, and
    ``group_name`` limits it to one Galene group.  The worker uses these
    options to retry finalization without picking up an active classroom.
    Returns {'jobs': n, 'files': m}.
    """
    from portal.recording_worker import queue_recording
    settings = settings if settings is not None else db.get_settings()
    mode = settings.get("recording_render_mode") or "copy"
    try:
        gap = int(settings.get("recording_session_gap_minutes") or 15)
    except (TypeError, ValueError):
        gap = 15
    existing = set()
    try:
        for r in db.conn.execute(
                "SELECT source_path, tracks_json FROM recordings").fetchall():
            if r["source_path"]:
                existing.add(r["source_path"])
            existing.update(existing_tracks(r["tracks_json"] if "tracks_json" in r.keys() else ""))
    except Exception:
        try:
            existing = {r["source_path"] for r in
                        db.conn.execute("SELECT source_path FROM recordings").fetchall()}
        except Exception:
            existing = set()
    now = datetime.now().astimezone()
    jobs = files_count = 0
    if not root or not os.path.isdir(root):
        return {"jobs": 0, "files": 0}
    for group in sorted(os.listdir(root)):
        if group_name is not None and group != group_name:
            continue
        group_dir = os.path.join(root, group)
        if not os.path.isdir(group_dir):
            continue
        cls = _class_for_group_dir(db, group)
        if only_closed:
            # An active class must never be rendered underneath its
            # participants.  A non-empty, past live_ends_at is the portal's
            # durable "class ended" marker; the worker retries until the
            # final Galene files pass the stability check above.
            if cls is None or not cls["live_ends_at"]:
                continue
            try:
                ends = datetime.fromisoformat(cls["live_ends_at"])
                if ends.tzinfo is None:
                    ends = ends.astimezone()
                if ends > now:
                    continue
            except (TypeError, ValueError, OverflowError):
                continue
        group_settings = settings
        group_mode = mode
        group_gap = gap
        if cls is not None:
            try:
                tenant_id = int(cls["tenant_id"] or 1) if "tenant_id" in cls.keys() else 1
                tenant_settings = db.get_tenant_settings(tenant_id)
                if tenant_settings:
                    group_settings = {**settings, **tenant_settings}
                    group_mode = group_settings.get("recording_render_mode") or "copy"
                    group_gap = int(group_settings.get("recording_session_gap_minutes") or 15)
            except (TypeError, ValueError):
                pass
        paths = []
        for fn in sorted(os.listdir(group_dir)):
            if os.path.splitext(fn.lower())[1] not in RECORDING_EXTS:
                continue
            full = os.path.join(group_dir, fn)
            if full in existing:
                continue
            try:
                age = (now - datetime.fromtimestamp(os.path.getmtime(full)).astimezone()).total_seconds()
            except Exception:
                continue
            if age < stable_sec:
                continue  # still being written by Galene
            paths.append(full)
        if not paths:
            continue
        if group_mode == "mux":
            sessions = group_session_files(paths, group_gap)
        else:
            sessions = [[_file_meta(p)] for p in paths]
        for metas in sessions:
            if not metas:
                continue
            finished = max((m["mtime"] for m in metas if m["mtime"]), default=None)
            queue_recording(
                db, title=session_title(group, metas),
                source_path=metas[0]["path"],
                tracks=[m["path"] for m in metas] if group_mode == "mux" else None,
                class_id=cls["id"] if cls else None,
                created_by=created_by, finished_at=finished, settings=group_settings)
            jobs += 1
            files_count += len(metas)
    return {"jobs": jobs, "files": files_count}
