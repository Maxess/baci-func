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

Legacy recordings can still use the worker's primary-track recovery path.
A browser composite is different: if its filtergraph or probe fails, the
worker preserves the sources and reports the failure instead of silently
producing a teacher-only film.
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
        return {"started_at": None, "username": "", "counter": 0, "label": ""}
    m = _NAME_RE.match(stem)
    if not m:
        return {"started_at": None, "username": "", "counter": 0, "label": ""}
    try:
        started = datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")
        started = started.astimezone()
    except Exception:
        started = None
    username = (m.group(2) or "").strip()
    # New diskwriter files carry the upstream label after '@', for example
    # ``...-teacher-01@classrecording.webm``.  Keep the old parser grammar
    # intact for existing camera/screen files and for usernames containing
    # hyphens.
    label = ""
    if "@" in username:
        username, label = username.rsplit("@", 1)
        username = username.strip()
        label = label.strip()
    counter = 0
    tail = re.search(r"-(\d{2})$", username)
    if tail and username[:tail.start()]:
        # Galene appends -01/-02 only on filename collisions (2nd file
        # of the same user second = screenshare or resolution change).
        counter = int(tail.group(1))
        username = username[:tail.start()]
    return {"started_at": started, "username": username, "counter": counter,
            "label": label}


def _file_meta(path):
    info = parse_galene_recording_name(path)
    try:
        mtime = datetime.fromtimestamp(os.path.getmtime(path)).astimezone()
    except Exception:
        mtime = info["started_at"]
    return {"path": path, "started_at": info["started_at"] or mtime,
            "mtime": mtime, "username": info["username"],
            "counter": info["counter"], "label": info.get("label", "")}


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


def probe_streams(ffprobe_path, path, strict: bool = False) -> dict:
    """Probe a recording's streams.

    Legacy mux rendering keeps its historical best-effort fallback because it
    can still recover by transcoding a primary track.  Composite rendering
    uses ``strict=True``: an unavailable probe is not evidence that audio or
    video exists, and must be retried instead of silently losing a source.
    """
    if ffprobe_path:
        try:
            proc = subprocess.run(
                [ffprobe_path, "-v", "quiet", "-print_format", "json",
                 "-show_streams", "-show_format", path],
                capture_output=True, text=True, timeout=30)
            if proc.returncode == 0:
                data = json.loads(proc.stdout or "{}")
                types = {s.get("codec_type") for s in data.get("streams", [])}
                if types:
                    try:
                        duration = float(data.get("format", {}).get("duration") or 0)
                    except (TypeError, ValueError):
                        duration = 0.0
                    return {"has_video": "video" in types,
                            "has_audio": "audio" in types,
                            "duration": max(0.0, duration),
                            "probed": True}
        except Exception:
            pass
    if strict:
        return {"has_video": False, "has_audio": False, "probed": False,
                "duration": 0.0}
    return {"has_video": True, "has_audio": True, "probed": False}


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


COMPOSITE_LABEL = "classrecording"


def is_composite_track(meta) -> bool:
    """Whether a Galene segment is the browser-rendered class timeline.

    The composite stream already contains the selected layout and the mixed
    classroom audio.  It must not be muxed a second time with the individual
    camera/screen tracks, which would duplicate both picture and sound.
    """
    return str((meta or {}).get("label") or "").lower() == COMPOSITE_LABEL


def composite_tracks(metas):
    """Return composite segments in timeline order (reconnects included)."""
    return sorted((m for m in (metas or []) if is_composite_track(m)),
                  key=lambda m: (m.get("started_at") or m.get("mtime"),
                                 m.get("path") or ""))


def build_composite_command(ffmpeg_path, *, tracks, probes, dst,
                            preset="medium"):
    """Join one or more already-composed class recording segments.

    Each browser segment has its own zero-based timestamps after Galene closes
    it (for example on a reconnect).  Normalizing and concatenating those
    segments preserves the complete class timeline instead of treating later
    segments as unrelated students or screenshares.  Audio is the mix made in
    the browser; individual raw microphone/camera tracks are intentionally not
    added here.
    """
    metas = composite_tracks(tracks)
    if not metas:
        raise ValueError("no class-composite recording tracks")
    cmd = [ffmpeg_path, "-nostdin", "-loglevel", "error", "-y"]
    for meta in metas:
        cmd += ["-i", meta["path"]]
    filters = []
    segment_labels = []
    for idx, meta in enumerate(metas):
        probe = probes.get(meta["path"], {})
        if not probe.get("probed", True):
            raise ValueError(f"could not probe composite segment: {meta['path']}")
        if not probe.get("has_video", False):
            raise ValueError(f"composite segment has no video: {meta['path']}")
        filters.append(
            f"[{idx}:v]scale={_CANVAS_W}:{_CANVAS_H}:"
            "force_original_aspect_ratio=decrease,"
            f"pad={_CANVAS_W}:{_CANVAS_H}:(ow-iw)/2:(oh-ih)/2,"
            f"setsar=1,fps=30,format=yuv420p,setpts=PTS-STARTPTS[v{idx}]"
        )
        segment_labels.append(f"[v{idx}]")
        if probe.get("has_audio", False):
            filters.append(
                f"[{idx}:a]aresample=48000,"
                "aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"asetpts=PTS-STARTPTS[a{idx}]"
            )
        else:
            # Never silently replace a missing classroom mix with silence:
            # that would violate the all-source recording requirement.  The
            # browser master always creates a WebAudio track, so a missing
            # track indicates a partial/failed segment and must be retried.
            raise ValueError(f"composite segment has no classroom audio: {meta['path']}")
        segment_labels.append(f"[a{idx}]")
    filters.append(
        "".join(segment_labels)
        + f"concat=n={len(metas)}:v=1:a=1[vout][aout]"
    )
    cmd += ["-filter_complex", ";".join(filters),
            "-map", "[vout]", "-map", "[aout]"]
    from portal.recording_worker import optimized_encode_args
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


def _upgrade_composite_session(db, session, stable_paths, rows, settings):
    """Expand a raw-only job when its composite segment has arrived.

    A scan can run between Galene starting the raw tracks and the browser's
    first composite segment.  Keep that visible job, but do not let it block
    the complete timeline forever.  Only a single, non-rendering, labeled
    raw-only row is eligible; shared or legacy rows are left for manual retry.
    """
    paths = [m["path"] for m in session]
    path_set = set(paths)
    if any(p not in stable_paths for p in paths):
        return False

    def refs(row):
        values = []
        if row["source_path"]:
            values.append(row["source_path"])
        values.extend(existing_tracks(row["tracks_json"] or ""))
        return list(dict.fromkeys(values))

    candidates = []
    for row in rows:
        row_refs = refs(row)
        if not any(p in path_set for p in row_refs):
            continue
        if row["status"] not in ("scheduled", "failed") or row["output_path"]:
            continue
        if any(is_composite_track(_file_meta(p)) for p in row_refs):
            continue
        # Never discard a legacy/other-session input while expanding a job.
        if any(p not in path_set for p in row_refs
               if os.path.splitext(p)[1].lower() in RECORDING_EXTS):
            continue
        # A session can contain an old unlabeled sibling alongside newly
        # labeled Galene tracks.  It is still eligible when at least one
        # reference identifies the new labeled workflow; a wholly legacy
        # row remains manual-only.
        if not any(_file_meta(p).get("label") for p in row_refs if p in path_set):
            continue
        candidates.append(row)
    if len(candidates) != 1:
        return False
    candidate = candidates[0]
    # Another row owning any input would make cleanup/retry unsafe.
    for row in rows:
        if row["id"] == candidate["id"]:
            continue
        if any(p in path_set for p in refs(row)):
            return False

    from portal.recording_worker import compute_scheduled_at
    finished = max((m["mtime"] for m in session if m["mtime"]),
                   default=datetime.now().astimezone())
    try:
        delay = int(settings.get("recording_delay_minutes") or 0)
    except (TypeError, ValueError):
        delay = 0
    scheduled = compute_scheduled_at(finished, delay, settings)
    note = ((candidate["log"] or "") +
            "\ncomposite segment arrived; complete class timeline queued").strip()
    cur = db.execute(
        "UPDATE recordings SET status='scheduled', source_path=?, tracks_json=?, "
        "scheduled_at=?, started_at='', finished_at='', output_path='', log=? "
        "WHERE id=? AND status IN ('scheduled','failed')",
        (paths[0], json.dumps(paths, ensure_ascii=False),
         scheduled.isoformat(timespec="seconds"), note, candidate["id"]),
    )
    return cur.rowcount == 1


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
    Composite sessions are kept atomic, including their raw siblings, and a
    raw-only labeled job can be upgraded when its composite arrives.  Returns
    {'jobs': n, 'files': m}.
    """
    from portal.recording_worker import queue_recording
    settings = settings if settings is not None else db.get_settings()
    mode = settings.get("recording_render_mode") or "copy"
    try:
        gap = int(settings.get("recording_session_gap_minutes") or 15)
    except (TypeError, ValueError):
        gap = 15
    existing = set()
    recording_rows = []
    try:
        recording_rows = db.conn.execute(
            "SELECT id, source_path, tracks_json, status, output_path, log FROM recordings"
        ).fetchall()
        for r in recording_rows:
            if r["source_path"]:
                existing.add(r["source_path"])
            existing.update(existing_tracks(r["tracks_json"] if "tracks_json" in r.keys() else ""))
    except Exception:
        recording_rows = []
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
        all_paths = []
        stable_paths = set()
        for fn in sorted(os.listdir(group_dir)):
            if os.path.splitext(fn.lower())[1] not in RECORDING_EXTS:
                continue
            full = os.path.join(group_dir, fn)
            all_paths.append(full)
            try:
                age = (now - datetime.fromtimestamp(os.path.getmtime(full)).astimezone()).total_seconds()
            except Exception:
                continue
            if age < stable_sec:
                continue  # still being written by Galene
            stable_paths.add(full)
            if full in existing:
                continue
            paths.append(full)
        if not paths:
            continue
        # Build sessions from *all* files, including files whose mtime is not
        # stable yet.  A composite session must never be queued without one of
        # its raw siblings: otherwise a successful render could delete the
        # only copy of a camera/screen track that was still being finalized.
        sessions = []
        for session in group_session_files(all_paths, group_gap):
            session_paths = [m["path"] for m in session]
            new_paths = [p for p in session_paths if p in paths]
            if not new_paths:
                continue
            session_has_composite = any(
                is_composite_track(m) for m in session)
            if session_has_composite:
                # Existing rows own their tracks.  A raw-only row can be
                # expanded when the composite arrives; otherwise do not create
                # a second job for just the new siblings.
                if any(p in existing for p in session_paths):
                    if _upgrade_composite_session(
                            db, session, stable_paths, recording_rows, group_settings):
                        jobs += 1
                        files_count += sum(p not in existing for p in session_paths)
                    continue
                # Wait for every sibling to become stable.  The next scan can
                # then queue the complete timeline in one job.
                if any(p not in paths for p in session_paths):
                    continue
                sessions.append(session)
            elif any(m.get("label") for m in session):
                # A labeled raw-only session is queued as one visible job so
                # the worker can report the missing composite instead of
                # silently transcoding a camera.  Keep it atomic: a later
                # composite can then upgrade this one row.
                if any(p in existing for p in session_paths):
                    continue
                if any(p not in paths for p in session_paths):
                    continue
                sessions.append([m for m in session if m["path"] in new_paths])
            elif group_mode == "mux":
                sessions.append([m for m in session if m["path"] in new_paths])
            else:
                sessions.extend([m] for m in session if m["path"] in new_paths)
        for metas in sessions:
            if not metas:
                continue
            finished = max((m["mtime"] for m in metas if m["mtime"]), default=None)
            queue_recording(
                db, title=session_title(group, metas),
                source_path=metas[0]["path"],
                tracks=[m["path"] for m in metas] if (
                    group_mode == "mux" or any(is_composite_track(m) or m.get("label")
                                               for m in metas)) else None,
                class_id=cls["id"] if cls else None,
                created_by=created_by, finished_at=finished, settings=group_settings)
            jobs += 1
            files_count += len(metas)
    return {"jobs": jobs, "files": files_count}
