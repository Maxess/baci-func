/* Integrated live classroom (school portal UI).
 *
 * This is our own classroom interface: video tiles, participants, chat,
 * screen sharing, recording and moderation controls, all branded by the
 * portal. Galene is used ONLY as the media/chat transport underneath,
 * through the protocol client in galene-protocol.js (ServerConnection).
 * Users never see a Galene page, logo or login form.
 */
(function () {
'use strict';

function meta(name) {
    var el = document.querySelector('meta[name="' + name + '"]');
    return el ? (el.getAttribute('content') || '') : '';
}

var CLASS_ID = meta('class-id');
var GROUP = decodeURIComponent(meta('galene-group') || '');
var BASE = (meta('galene-base') || '').replace(/\/+$/, '');
var USERNAME = decodeURIComponent(meta('galene-username') || '');

if (!CLASS_ID || !GROUP || !BASE || typeof ServerConnection === 'undefined') {
    return;
}

function $(id) { return document.getElementById(id); }

var elStatus = $('liveStatus');
var elError = $('liveError');
var elErrorText = $('liveErrorText');
var elGrid = $('videoGrid');
var elCaption = $('captionBar');
var elParticipants = $('participants');
var elChatBox = $('chatBox');
var elChatInput = $('chatInput');
var elChatDestWrap = $('chatDestWrap');
var elChatDestName = $('chatDestName');
var elFileInput = $('fileInput');
var elCamera = $('btnCamera');
var elMic = $('btnMic');
var elScreen = $('btnScreen');
var elRecord = $('btnRecord');   // optional (teacher/admin only)
var elRaise = $('btnRaise');

var sc = null;                   // ServerConnection (Galene protocol)
var joined = false;
var intentionalClose = false;
var reconnectTimer = null;
var reconnectAttempts = 0;

var myCamera = null;             // upstream Stream, label 'camera'
var myScreen = null;             // upstream Stream, label 'screenshare'
var recording = false;
var recordingUserIds = {};
var recordingPending = null;       // {want, timer, own}; cleared by confirmation, error, timeout or cleanup
var classRecordingSuppressed = false; // prevents restart while a failed start is being unrecorded
var recordActionSent = false;          // this client owns a confirmed/pending Galene record request
var canRecord = false;
var resumeRecordingOnJoin = false; // reconnect within Galene's five-minute grace window
var restoreCameraOnJoin = false;
var restoreCameraAudioOnly = false;
var raised = false;

// Galene's disk recorder is a system client, not a class participant.  Keep
// one predicate for both the attendee list and the record button so a stale
// pseudo-user can never make either one disagree with the server.
function isRecordingUser(user) {
    return !!user && String(user.username || '').toUpperCase() === 'RECORDING';
}
function isSystemUser(user) {
    return !!user && (user.permissions || []).indexOf('system') >= 0;
}
function syncRecordingState(conn, deferStart) {
    var wasRecording = recording;
    recordingUserIds = {};
    Object.keys((conn && conn.users) || {}).forEach(function (id) {
        if (isRecordingUser(conn.users[id])) recordingUserIds[id] = true;
    });
    recording = Object.keys(recordingUserIds).length > 0;
    // A RECORDING user event can belong to another manager.  Do not turn
    // that into ownership of an unrecord request; only this client's own
    // record action sets the marker.  A confirmed stop clears it.
    if (!recordingPending && !recording) recordActionSent = false;
    if (!recording && !recordingPending) classRecordingSuppressed = false;
    if (!deferStart && !recordingPending && !classRecordingSuppressed && joined && sc && wasRecording !== recording) {
        if (recording && canRecord && wbIsManager()) startClassRecording().catch(function () { });
        else if (!recording) stopClassRecording();
    }
}

function clearRecordingPending() {
    if (recordingPending && recordingPending.timer) {
        clearTimeout(recordingPending.timer);
    }
    recordingPending = null;
}

function confirmRecordingPending() {
    // A RECORDING event from another manager is not confirmation of this
    // client's request.  The request is marked own only immediately after
    // this browser sends its own group action.
    if (!recordingPending || !recordingPending.own) return;
    var want = recordingPending.want;
    if (recording !== want) {
        failRecordingPending(want ? 'وضعیت RECORDING با درخواست شروع مطابقت ندارد.'
                                  : 'وضعیت RECORDING با درخواست توقف مطابقت ندارد.');
        return;
    }
    clearRecordingPending();
    if (!want) recordActionSent = false;
    // Show a confirmation only after Galene's RECORDING user event has
    // established the requested state.  Camera/screen user events never
    // call this function.
    if (want) startClassRecording().catch(function (e) {
        console.error('Could not start class composite recording', e);
    });
    else stopClassRecording();
    addSystem(want ? 'ضبط کلاس شروع شد؛ چیدمان همهٔ منابع در ویدیو ثبت می‌شود.'
                   : 'ضبط کلاس متوقف شد. فایل ضبط پس از رندر در بخش «ضبط‌ها» آماده می‌شود.');
}

function failRecordingPending(message) {
    if (!recordingPending) return false;
    // Reconcile while the pending marker is still present: a rejected
    // unrecord must not erase ownership of the still-active record request.
    if (sc) syncRecordingState(sc, true);
    clearRecordingPending();
    if (!recording) recordActionSent = false;
    // If an unrecord request was rejected, the teacher is still recording:
    // keep the composed master alive.  If start was rejected, do not leave
    // an unrecorded canvas stream publishing in the classroom.
    if (recording) startClassRecording().catch(function () { });
    else stopClassRecording();
    addSystem('درخواست ضبط انجام نشد: ' + String(message || 'پاسخ سرور دریافت نشد.'));
    refreshControlStates();
    return true;
}

var privateDest = '';            // Galene user id for private chat
var privateDestName = '';
var pendingFileDest = '';
var captionTimer = null;

var tiles = {};                  // key -> {tile, video, avatar}
var joinTimes = {};              // Galene user id -> first-seen time (attendance)
var presenceMap = (typeof window !== 'undefined' && window.__presenceMap) || {};
function presenceMinutes(username) {
    var m = presenceMap[username];
    if (!m || !m.presence_seconds) return '';
    var mins = Math.round(m.presence_seconds / 60);
    return mins > 0 ? (mins + ' دقیقه حضور') : '';
}
function fullNameFor(username) {
    var n = (window.__names || {})[username];
    if (n) return n;
    var m = presenceMap[username];
    return (m && m.name) ? m.name : (username || '');
}

var classEjected = false;
document.addEventListener('portal-presence', function (e) {
    var d = (e && e.detail) || {};
    (d.members || []).forEach(function (m) {
        presenceMap[m.username] = m;
        var tile = document.querySelector('.tile[data-username="' + m.username + '"] .tile-speaker');
        if (tile) tile.textContent = m.name || fullNameFor(m.username);
    });
    document.querySelectorAll('[data-dur-for]').forEach(function (el) {
        var t = presenceMinutes(el.getAttribute('data-dur-for'));
        el.textContent = t;
        el.hidden = !t;
    });
    // The teacher ended the class (or has been gone > 5 minutes): eject.
    if (typeof d.class_active === 'boolean' && !d.can_manage && !d.class_active && !classEjected) {
        classEjected = true;
        var ov = document.createElement('div');
        ov.className = 'class-ended';
        ov.innerHTML = '<div class="class-ended-card"><h3>کلاس به پایان رسید</h3>'
            + '<p class="muted">دبیر کلاس را خاتمه داد یا بیش از ۵ دقیقه در کلاس حضور نداشت.</p></div>';
        document.body.appendChild(ov);
        setTimeout(function () { location.href = '/dashboard'; }, 2200);
    }
});
var diagStage = 'status';        // last connection stage, for error hints

/* ------------------------------------------------------------------ */
/* small helpers                                                       */
/* ------------------------------------------------------------------ */

/* ---- inline SVG icon set (stroke style, currentColor) ---- */
var ICONS = {
    mic: '<path d="M12 1a3 3 0 0 0-3 3v8a3 3 0 0 0 6 0V4a3 3 0 0 0-3-3z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/><line x1="12" y1="19" x2="12" y2="23"/><line x1="8" y1="23" x2="16" y2="23"/>',
    micoff: '<path d="M1 1l22 22"/><path d="M9 9v3a3 3 0 0 0 5.12 2.12M15 9.34V4a3 3 0 0 0-5.94-.6"/><path d="M17 16.95A7 7 0 0 1 5 12v-2m14 0v2a7 7 0 0 1-.11 1.23"/><line x1="12" y1="19" x2="12" y2="23"/><line x1="8" y1="23" x2="16" y2="23"/>',
    video: '<polygon points="23 7 16 12 23 17 23 7"/><rect x="1" y="5" width="15" height="14" rx="2"/>',
    videooff: '<path d="M16 16v1a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2h2m5.66 0H14a2 2 0 0 1 2 2v3.34l1 1L23 7v10"/><line x1="1" y1="1" x2="23" y2="23"/>',
    screen: '<rect x="2" y="3" width="20" height="14" rx="2"/><path d="M12 13.5v-4m0 0L10.2 11.3M12 9.5l1.8 1.8"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/>',
    record: '<circle cx="12" cy="12" r="6.5" fill="currentColor" stroke="none"/>',
    stop: '<rect x="6" y="6" width="12" height="12" rx="2" fill="currentColor" stroke="none"/>',
    hand: '<path d="M14 9V5a3 3 0 0 0-3-3l-4 9v11h11.28a2 2 0 0 0 2-1.7l1.38-9a2 2 0 0 0-2-2.3z"/><path d="M7 22H4a2 2 0 0 1-2-2v-7a2 2 0 0 1 2-2h3"/>',
    leave: '<path d="M22 16.92v3a2 2 0 0 1-2.18 2 19.79 19.79 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6A19.79 19.79 0 0 1 2.12 4.18 2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72c.13.96.36 1.9.7 2.81a2 2 0 0 1-.45 2.11L8.09 9.91a16 16 0 0 0 6 6l1.27-1.27a2 2 0 0 1 2.11-.45c.91.34 1.85.57 2.81.7A2 2 0 0 1 22 16.92z" transform="rotate(135 12 12)"/>',
    chat: '<path d="M21 11.5a8.38 8.38 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.38 8.38 0 0 1-3.8-.9L3 21l1.9-5.7a8.38 8.38 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.38 8.38 0 0 1 3.8-.9h.5a8.48 8.48 0 0 1 8 8v.5z"/>',
    file: '<path d="M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l8.57-8.57A4 4 0 1 1 18 8.84l-8.59 8.57a2 2 0 0 1-2.83-2.83l8.49-8.48"/>',
    send: '<line x1="22" y1="2" x2="11" y2="13"/><polygon points="22 2 15 22 11 13 2 9 22 2"/>',
    warn: '<path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/>',
    kick: '<path d="M16 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="8.5" cy="7" r="4"/><line x1="18" y1="8" x2="23" y2="13"/><line x1="23" y1="8" x2="18" y2="13"/>',
    trash: '<polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/>',
    pen: '<path d="M12 20h9"/><path d="M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/>',
    mouse: '<path d="M4 3l7.5 18 2.4-7.4L21 11z"/><path d="M13.5 12.6L20 19"/>',
    image: '<rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><polyline points="21 15 16 10 5 21"/>',
    users: '<path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/>',
    eraser: '<path d="m7 21-4.3-4.3c-1-1-1-2.5 0-3.4l9.6-9.6c1-1 2.5-1 3.4 0l5.6 5.6c1 1 1 2.5 0 3.4L13 21"/><path d="M22 21H7"/><path d="m5 11 9 9"/>',
    laser: '<circle cx="12" cy="12" r="7"/><line x1="12" y1="1" x2="12" y2="5"/><line x1="12" y1="19" x2="12" y2="23"/><line x1="1" y1="12" x2="5" y2="12"/><line x1="19" y1="12" x2="23" y2="12"/><circle cx="12" cy="12" r="1.4" fill="currentColor" stroke="none"/>',
    plus: '<line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/>',
    minus: '<line x1="5" y1="12" x2="19" y2="12"/>',
    frame: '<path d="M8 3H5a2 2 0 0 0-2 2v3m18 0V5a2 2 0 0 0-2-2h-3m0 18h3a2 2 0 0 0 2-2v-3M3 16v3a2 2 0 0 0 2 2h3"/>'
};

function icon(name, size) {
    return '<svg class="ic" width="' + (size || 20) + '" height="' + (size || 20) +
        '" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"' +
        ' stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
        (ICONS[name] || '') + '</svg>';
}

function mkIconBtn(iconName, title, fn, danger) {
    var b = document.createElement('button');
    b.type = 'button';
    b.className = 'icon-btn' + (danger ? ' danger' : '');
    b.title = title;
    b.setAttribute('aria-label', title);
    b.innerHTML = icon(iconName, 17);
    b.addEventListener('click', function (ev) {
        ev.preventDefault();
        fn();
    });
    return b;
}

/* speaking indicator: highlight the tile of whoever is talking */
var audioCtx = null;

function watchSpeaking(entry, stream) {
    try {
        if (!stream.getAudioTracks().length) return;
        var AC = window.AudioContext || window.webkitAudioContext;
        if (!AC) return;
        if (!audioCtx) audioCtx = new AC();
        if (audioCtx.state === 'suspended') audioCtx.resume().catch(function () { });
        var src = audioCtx.createMediaStreamSource(stream);
        var an = audioCtx.createAnalyser();
        an.fftSize = 256;
        src.connect(an);
        var data = new Uint8Array(an.frequencyBinCount);
        var iv = setInterval(function () {
            if (!document.body.contains(entry.tile)) {
                clearInterval(iv);
                try { src.disconnect(); } catch (e) { }
                entry.tile.classList.remove('speaking');
                return;
            }
            an.getByteTimeDomainData(data);
            var sum = 0;
            for (var i = 0; i < data.length; i++) {
                var v = (data[i] - 128) / 128;
                sum += v * v;
            }
            var lvl = Math.sqrt(sum / data.length);
            entry.tile.classList.toggle('speaking', lvl > 0.02);
        }, 120);
    } catch (e) { }
}

document.addEventListener('pointerdown', function () {
    if (audioCtx && audioCtx.state === 'suspended') {
        audioCtx.resume().catch(function () { });
    }
});

/* side-panel tabs + chat unread badge */
var activeTab = 'participants';
var chatUnread = 0;

function switchTab(name) {
    activeTab = name;
    var tp = $('tabParticipants'), tc = $('tabChat');
    var bp = $('tabBtnParticipants'), bc = $('tabBtnChat');
    if (!tp || !tc) return;
    tp.hidden = name !== 'participants';
    tc.hidden = name !== 'chat';
    if (bp) bp.classList.toggle('active', name === 'participants');
    if (bc) bc.classList.toggle('active', name === 'chat');
    if (name === 'chat') {
        chatUnread = 0;
        var badge = $('chatUnread');
        if (badge) badge.hidden = true;
        elChatBox.scrollTop = elChatBox.scrollHeight;
    }
}

function bumpUnread() {
    chatUnread++;
    var badge = $('chatUnread');
    if (badge) {
        badge.hidden = false;
        badge.textContent = chatUnread;
    }
}



function setStatus(text, kind) {
    if (!elStatus) return;
    elStatus.textContent = text;
    var pill = elStatus.parentElement;
    if (pill && pill.className.indexOf('status-pill') === 0) {
        pill.className = 'status-pill ' + (kind || 'wait');
    }
}

function showError(text) {
    if (!elError) return;
    elErrorText.textContent = text;
    elError.hidden = false;
}

function hideError() {
    if (elError) elError.hidden = true;
}

function fmtTime(d) {
    if (!d) return '';
    try {
        return new Date(d).toLocaleTimeString('fa-IR', {hour: '2-digit', minute: '2-digit'});
    } catch (e) {
        return '';
    }
}

function mkBtn(label, title, fn, extraClass) {
    var b = document.createElement('button');
    b.type = 'button';
    b.className = 'btn small secondary' + (extraClass ? ' ' + extraClass : '');
    b.textContent = label;
    if (title) b.title = title;
    b.addEventListener('click', function (ev) {
        ev.preventDefault();
        fn();
    });
    return b;
}

function addBubble(opts) {
    var row = document.createElement('div');
    row.className = 'bubble' + (opts.mine ? ' mine' : '') + (opts.priv ? ' priv' : '') +
        (opts.sys ? ' sys' : '');
    if (!opts.sys) {
        var head = document.createElement('div');
        head.className = 'bubble-head';
        var bav = document.createElement('span');
        bav.className = 'bavatar';
        bav.textContent = (opts.who || '؟').trim().charAt(0) || '؟';
        head.appendChild(bav);
        var who = document.createElement('b');
        who.textContent = opts.who || '';
        head.appendChild(who);
        if (opts.tag) {
            var tg = document.createElement('span');
            tg.className = 'badge';
            tg.textContent = opts.tag;
            head.appendChild(tg);
        }
        var tm = document.createElement('span');
        tm.className = 'muted';
        tm.textContent = fmtTime(opts.time || new Date());
        head.appendChild(tm);
        row.appendChild(head);
    }
    if (opts.text) {
        var body = document.createElement('div');
        body.className = 'bubble-text';
        body.textContent = opts.text;
        row.appendChild(body);
    }
    if (opts.node) row.appendChild(opts.node);
    elChatBox.appendChild(row);
    while (elChatBox.children.length > 250) {
        elChatBox.removeChild(elChatBox.firstChild);
    }
    elChatBox.scrollTop = elChatBox.scrollHeight;
    return row;
}

function addSystem(text) {
    if (text) addBubble({sys: true, text: text});
}

/* ------------------------------------------------------------------ */
/* video tiles                                                         */
/* ------------------------------------------------------------------ */

function makeTile(key, label, kind) {
    var tile = document.createElement('div');
    tile.className = 'tile' + (kind === 'screenshare' ? ' tile-screen' : '');
    tile.id = 'tile-' + key.replace(/[^a-zA-Z0-9_-]/g, '-');

    var v = document.createElement('video');
    v.autoplay = true;
    v.playsInline = true;
    tile.appendChild(v);

    var lab = document.createElement('span');
    lab.className = 'tile-label';
    lab.textContent = fullNameFor(label);
    tile.appendChild(lab);

    var spk = document.createElement('span');
    spk.className = 'tile-speaker';
    spk.textContent = fullNameFor(label);
    tile.appendChild(spk);
    tile.setAttribute('data-username', label);

    elGrid.appendChild(tile);
    var entry = {tile: tile, video: v, label: lab, speaker: spk,
                 key: key, kind: kind || 'camera', username: label || ''};
    tiles[key] = entry;
    return entry;
}

function removeTile(key) {
    var t = tiles[key];
    if (!t) return;
    try { t.video.srcObject = null; } catch (e) { }
    t.tile.remove();
    delete tiles[key];
    noteRecordingMediaChanged();
}

function trackLive(t) {
    return !!t && t.readyState === 'live' && !t.muted && t.enabled !== false;
}

function updateTileVis(entry) {
    if (!entry || !entry.tile) return;
    var ms = entry.video ? entry.video.srcObject : null;
    if (!ms) return;
    if (entry.tile.classList.contains('tile-screen')) {
        entry.tile.classList.remove('tile-hidden');
        return;
    }
    var vids = ms.getVideoTracks(), auds = ms.getAudioTracks();
    var visible = vids.length ? vids.some(trackLive) : auds.some(trackLive);
    entry.tile.classList.toggle('tile-hidden', !visible);
}

function attach(entry, stream) {
    if (!stream) return;
    if (entry.video.srcObject !== stream) entry.video.srcObject = stream;
    var p = entry.video.play();
    if (p && p.catch) p.catch(function () { });
    var audioOnly = stream.getVideoTracks().length === 0;
    entry.tile.classList.toggle('audio-only', audioOnly);
    updateTileVis(entry);
    if (entry._src !== stream) {
        entry._src = stream;
        watchSpeaking(entry, stream);
    }
    noteRecordingMediaChanged();
}

/* ------------------------------------------------------------------ */
/* connection lifecycle                                                */
/* ------------------------------------------------------------------ */

function cleanupLocalStreams() {
    stopClassRecording({preserve: true});
    [myCamera, myScreen].forEach(function (s) {
        if (!s) return;
        try { s.stream.getTracks().forEach(function (t) { t.stop(); }); } catch (e) { }
        try { s.close(); } catch (e) { }
    });
    myCamera = null;
    myScreen = null;
    removeTile('up:camera');
    removeTile('up:screenshare');
    noteRecordingMediaChanged();
}

function noteRecordingDisconnect() {
    // The composed upstream belongs to this WebSocket.  Release it even
    // when a start is still pending; otherwise reconnect can mistake the
    // dead upstream for a successfully restored one.
    stopClassRecording({preserve: true});
    if (!recording || !canRecord || intentionalClose) return;
    resumeRecordingOnJoin = true;
    if (myCamera) {
        restoreCameraOnJoin = true;
        var videoTracks = myCamera.stream ? myCamera.stream.getVideoTracks() : [];
        restoreCameraAudioOnly = videoTracks.length === 0 ||
            !videoTracks.some(function (track) { return track.enabled; });
    }
}

function cleanupConnection() {
    if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; }
    var old = sc;
    if (old) noteRecordingDisconnect();
    // noteRecordingDisconnect released the composed master; recreate it
    // after a reconnect instead of leaving a dead canvas/audio track in class.
    sc = null;                     // stale onclose handlers check identity
    joined = false;
    clearRecordingPending();
    recording = false;
    recordingUserIds = {};
    if (old) { try { old.close(); } catch (e) { } }
    Object.keys(tiles).forEach(function (k) {
        if (k.indexOf('down:') === 0) removeTile(k);
    });
    renderParticipants();
    refreshControlStates();
}

function scheduleReconnect() {
    if (intentionalClose) return;
    if (reconnectTimer) return;
    reconnectAttempts++;
    if (reconnectAttempts > 6) {
        setStatus('اتصال برقرار نشد', 'off');
        var hint = diagStage === 'ws'
            ? 'مرورگر به سرور رسانه وصل نشد (احتمالاً allowOrigin در کانفیگ Galene)'
            : diagStage === 'join'
                ? 'اتصال برقرار شد ولی ورود رد شد (توکن/مجوز گروه)'
                : 'پاسخ سرور رسانه دریافت نشد (وجود اتاق کلاس و آدرس رسانه بررسی شود)';
        console.error('[classroom] failed at stage:', diagStage);
        showError('اتصال به کلاس آنلاین برقرار نشد (' + hint + '). لطفاً «تلاش دوباره» را بزنید یا کمی بعد صفحه را بازنشانی کنید.');
        return;
    }
    var delay = Math.min(2000 * reconnectAttempts, 10000);
    setStatus('اتصال قطع شد؛ تلاش مجدد…', 'wait');
    reconnectTimer = setTimeout(function () {
        reconnectTimer = null;
        connectOnce().catch(function (e) {
            console.error(e);
            scheduleReconnect();
        });
    }, delay);
}

async function fetchToken() {
    var r = await fetch('/api/classes/' + CLASS_ID + '/galene-token', {
        method: 'POST',
        credentials: 'same-origin',
    });
    if (!r.ok) throw new Error('token ' + r.status);
    var j = await r.json();
    return j.token;
}

async function connectOnce() {
    hideError();
    setStatus('در حال اتصال به کلاس…', 'wait');

    // Galene's .status sends no CORS header, so the portal fetches
    // it server-side (same-origin) and hands back the endpoint.
    var r = await fetch('/api/classes/' + CLASS_ID + '/galene-status', {credentials: 'same-origin'});
    if (r.status === 404) {
        setStatus('اتاق کلاس یافت نشد', 'off');
        showError('اتاق این کلاس هنوز روی سرور رسانه ساخته نشده است. مدیر پورتال از صفحه‌ی کلاس «همگام‌سازی اتاق» را بزند، سپس «تلاش دوباره» را امتحان کنید.');
        return;
    }
    if (!r.ok) throw new Error('status ' + r.status);
    var status = await r.json();
    if (!status.endpoint) throw new Error('no endpoint');
    diagStage = 'ws';

    var conn = new ServerConnection();
    sc = conn;

    conn.onconnected = async function () {
        diagStage = 'join';
        try {
            var token = await fetchToken();
            await conn.join(GROUP, USERNAME, {type: 'token', token: token});
        } catch (e) {
            console.error(e);
            showError('دریافت مجوز ورود به کلاس ممکن نشد. اگر تازه وارد شده‌اید چند ثانیه صبر و «تلاش دوباره» را امتحان کنید.');
        }
    };
    conn.onjoined = onJoined;
    conn.onuser = function (id, kind) {
        if (sc !== conn) return;
        var u = conn.users[id];
        var wasRecordingUser = !!recordingUserIds[id];
        var isRecording = isRecordingUser(u);
        if (kind === 'delete') {
            // The protocol has already removed users[id].  Also remove it
            // explicitly if a server/client kept a stale RECORDING entry;
            // recordingUserIds remembers it from the preceding add event.
            if (wasRecordingUser) delete conn.users[id];
            delete recordingUserIds[id];
            delete joinTimes[id];
        } else if (isRecording) {
            recordingUserIds[id] = true;
        } else if (!isSystemUser(u) && !joinTimes[id]) {
            joinTimes[id] = Date.now();
        }
        // Camera, microphone and screen-share updates also emit user events.
        // They must not reset the record button: only reconcile when the
        // recording pseudo-user itself was added, changed or removed.
        if (isRecording || wasRecordingUser) syncRecordingState(conn);
        if (isRecording || wasRecordingUser) confirmRecordingPending();
        renderParticipants();
        refreshControlStates();
    };
    conn.onchat = function () {
        if (sc !== conn) return;
        onChat.apply(conn, arguments);
    };
    conn.onusermessage = function () {
        if (sc !== conn) return;
        onUserMessage.apply(conn, arguments);
    };
    conn.ondownstream = function (s) { if (sc === conn) onDownStream(s); };
    conn.onfiletransfer = function (f) { if (sc === conn) onFileTransfer(f); };
    conn.ondisconnect = function () {
        if (sc === conn) noteRecordingDisconnect();
    };
    conn.onleave = function () {
        if (sc === conn) noteRecordingDisconnect();
    };
    conn.onclose = function () {
        if (sc !== conn) return;   // stale connection, ignore
        noteRecordingDisconnect();
        sc = null;                     // stale handlers must not send on this socket
        joined = false;
        clearRecordingPending();
        recording = false;
        recordingUserIds = {};
        renderParticipants();
        refreshControlStates();
        if (!intentionalClose) scheduleReconnect();
    };
    conn.onerror = function (e) { console.error(e); };

    conn.connect(status.endpoint);
}

function onJoined(kind, group, perms, status, data, error, message) {
    var conn = this;
    switch (kind) {
    case 'join':
    case 'change':
        diagStage = 'joined';
        joined = true;
        reconnectAttempts = 0;
        startQualityLoop();
        hideError();
        setStatus('متصل هستید', 'on');
        canRecord = (perms || []).indexOf('record') >= 0;
        // The explicit restore path below waits for the replacement camera
        // before creating the composite; do not also auto-start from sync.
        syncRecordingState(conn, true);
        var resumeAfterComposite = resumeRecordingOnJoin && canRecord;
        var cameraRestorePromise = null;
        resumeRecordingOnJoin = false;
        if (!resumeAfterComposite && recordingPending &&
                recording === recordingPending.want) {
            confirmRecordingPending();
        }
        try { conn.request({'': ['audio', 'video']}); } catch (e) { }
        if (status && status.locked) {
            addSystem('این کلاس قفل است؛ در حال حاضر فقط می‌توانید ببینید و بشنوید.');
        }
        if (elRecord) {
            elRecord.hidden = !canRecord;
        }
        if (restoreCameraOnJoin) {
            var audioOnly = restoreCameraAudioOnly;
            restoreCameraOnJoin = false;
            restoreCameraAudioOnly = false;
            cameraRestorePromise = startUpstream('camera', {
                audioOnly: audioOnly, replace: true,
            });
        }
        renderParticipants();
        refreshControlStates();
        wbOnJoined();
        if (recording && canRecord && wbIsManager()) {
            Promise.resolve(cameraRestorePromise).then(function () {
                return startClassRecording();
            }).then(function (ok) {
                if (ok && recording && recordingPending &&
                        recordingPending.own && recordingPending.want) {
                    confirmRecordingPending();
                }
                if (ok && resumeAfterComposite && recording) {
                    // The recorder survives a media disconnect.  Resume it
                    // only after the replacement composite offer is accepted;
                    // otherwise raw tracks can resume before their timeline.
                    try { conn.groupAction('resume-record'); } catch (e) { }
                }
            }).catch(function (e) {
                console.error('Could not restore class recording after reconnect', e);
                if (recording) failClassCompositeStart(
                    'بازگشت منابع پس از reconnect ناموفق بود؛ ضبط متوقف شد.');
            });
        } else if (cameraRestorePromise) {
            cameraRestorePromise.catch(function (e) {
                console.error('Could not restore camera after reconnect', e);
            });
        }
        break;
    case 'fail': {
        stopClassRecording({preserve: true});
        joined = false;
        clearRecordingPending();
        recording = false;
        recordingUserIds = {};
        var msg = message ? String(message) : 'ورود به کلاس انجام نشد.';
        if (/not authorised|not authorized|unauthor/i.test(msg)) {
            msg = 'مجوز ورود قبول نشد. چند ثانیه صبر کنید و «تلاش دوباره» را بزنید؛ اگر ادامه داشت، از مدیر مدرسه بخواهید تنظیمات سرور کلاس را بررسی کند.';
        } else if (error === 'need-username') {
            msg = 'نام کاربری شناخته نشد؛ لطفاً صفحه را بازنشانی کنید.';
        }
        showError(msg);
        setStatus('اتصال برقرار نشد', 'off');
        try { conn.close(); } catch (e) { }
        refreshControlStates();
        break;
    }
    case 'leave':
        noteRecordingDisconnect();
        joined = false;
        clearRecordingPending();
        recording = false;
        recordingUserIds = {};
        setStatus('از کلاس خارج شدید', 'off');
        renderParticipants();
        refreshControlStates();
        break;
    case 'redirect':
        if (message) window.location.href = String(message);
        break;
    default:
        break;
    }
}

/* ------------------------------------------------------------------ */
/* chat                                                                */
/* ------------------------------------------------------------------ */

function onChat(msgId, sourceId, dest, username, time, privileged, history, kind, message) {
    if (kind === 'caption') {
        showCaption(String(message));
        return;
    }
    var mine = !!(sc && sourceId === sc.id);
    var tag = '';
    if (dest) tag = mine ? ('خصوصی ← ' + dest) : 'پیام خصوصی';
    addBubble({
        who: fullNameFor(username) || '—',
        text: String(message),
        mine: mine,
        priv: !!dest,
        tag: tag,
        time: time,
    });
    if (activeTab !== 'chat' && !mine) bumpUnread();
}

function showCaption(text) {
    elCaption.textContent = text;
    elCaption.hidden = false;
    clearTimeout(captionTimer);
    captionTimer = setTimeout(function () { elCaption.hidden = true; }, 4500);
}

/* Class access (v14): class-wide switches x per-user grants; managers
   are exempt. Server stores the truth; Galene messages update it live. */
var __accRoot = window.__access || {};
var ACC_USER = Object.assign({mic: true, camera: true, chat: true, raise: true},
                             __accRoot.user || {});
var ACC = Object.assign({}, ACC_USER);

function accGlobal() {
    return Object.assign({mic: true, camera: true, chat: true, raise: true},
                         __accRoot.global || {});
}

function recomputeEffective() {
    var g = accGlobal();
    ['mic', 'camera', 'chat', 'raise'].forEach(function (k) {
        ACC[k] = !!(g[k] && ACC_USER[k]);
    });
}

function accessForUser(username, key) {
    var users = (__accRoot.users || {})[username] || {};
    if (key in users) return !!users[key];
    return !!accGlobal()[key];
}

function applyAccess() {
    var mgr = wbIsManager();
    ['mic', 'camera', 'chat', 'raise'].forEach(function (k) {
        var el = document.querySelector('.acc-state[data-acc-stat="' + k + '"]');
        if (el) el.textContent = (mgr || ACC[k]) ? 'مجاز' : 'غیرمجاز';
        var sw = document.querySelector('.acc-switch[data-acc-key="' + k + '"]');
        if (sw && document.activeElement !== sw) sw.checked = !!accGlobal()[k];
    });
    if (elChatInput) {
        elChatInput.disabled = !mgr && !ACC.chat;
        elChatInput.placeholder = (!mgr && !ACC.chat) ? 'گفت‌وگو غیرفعال است' : 'متن پیام…';
    }
    var sendBtn = $('chatSend');
    if (sendBtn) sendBtn.disabled = !mgr && !ACC.chat;
    if (myCamera && !mgr) {
        if (!ACC.mic) myCamera.stream.getAudioTracks().forEach(function (t) { t.enabled = false; });
        if (!ACC.camera) myCamera.stream.getVideoTracks().forEach(function (t) { t.enabled = false; });
        var _ownTile = tiles['up:camera'];
        if (_ownTile) updateTileVis(_ownTile);
    }
    refreshControlStates();

}
recomputeEffective();
applyAccess();

function postAccess(payload) {
    return fetch('/api/classes/' + CLASS_ID + '/access', {
        method: 'POST', credentials: 'same-origin',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(payload),
    }).then(function (r) { return r.ok ? r.json() : null; }).catch(function () { return null; });
}

function setGlobalAccess(key, value) {
    return postAccess({scope: 'global', key: key, value: value}).then(function (d) {
        if (!d) { addSystem('تغییر تنظیم دسترسی انجام نشد.'); applyAccess(); return; }
        __accRoot.global = Object.assign({}, __accRoot.global || {}, d.global || {});
        recomputeEffective();
        applyAccess();
        var patch = {};
        patch[key] = !!value;
        try { sc.userMessage('accessall', '', patch); } catch (e) { }
    });
}

/* Connection quality (v15): measured on this device from RTC stats of
   the downstream peer connections; only the 0-4 level is shared with
   the class through Galene — no work or storage on the portal server. */
var USER_Q = {};
var qualityPcs = {};
var myQualityLevel = -1;
var qualityTimerStarted = false;

function updateAntenna(username) {
    if (!username) return;
    var lvl = USER_Q[username] || 0;
    document.querySelectorAll('.antenna[data-quality-for]').forEach(function (el) {
        if (el.getAttribute('data-quality-for') === username) {
            el.setAttribute('data-lvl', String(lvl));
        }
    });
}

async function computeQualityLevel() {
    var keys = Object.keys(qualityPcs);
    if (!keys.length) return 0;
    var loss = 0, rtt = 0, jit = 0, seen = false;
    for (var i = 0; i < keys.length; i++) {
        var pc = qualityPcs[keys[i]];
        if (!pc || typeof pc.getStats !== 'function') continue;
        try {
            var stats = await pc.getStats();
            stats.forEach(function (r) {
                if (r.type === 'inbound-rtp' && (r.kind === 'audio' || r.kind === 'video')) {
                    var tot = (r.packetsReceived || 0) + (r.packetsLost || 0);
                    if (tot > 20) { seen = true; loss = Math.max(loss, (r.packetsLost || 0) / tot * 100); }
                    if (r.jitter != null) jit = Math.max(jit, r.jitter * 1000);
                }
                if (r.type === 'candidate-pair' && r.nominated && r.currentRoundTripTime != null) {
                    rtt = Math.max(rtt, r.currentRoundTripTime * 1000);
                }
            });
        } catch (e) { }
    }
    if (!seen && !rtt) return 0;
    if (loss < 1 && rtt < 200 && jit < 50) return 4;
    if (loss < 3 && rtt < 400) return 3;
    if (loss < 8 && rtt < 800) return 2;
    return 1;
}

function startQualityLoop() {
    if (qualityTimerStarted) return;
    qualityTimerStarted = true;
    setInterval(async function () {
        if (!joined || !sc) return;
        var lvl = await computeQualityLevel();
        if (lvl !== myQualityLevel) {
            myQualityLevel = lvl;
            var me = sc.username || '';
            if (me) { USER_Q[me] = lvl; updateAntenna(me); }
            try { sc.userMessage('quality', '', lvl); } catch (e) { }
        }
    }, 10000);
}

function sendChat() {
    var text = elChatInput.value.trim();
    if (!text || !sc || !joined) return;
    if (!wbIsManager() && !ACC.chat) { addSystem('گفت‌وگو در این کلاس برای شما غیرفعال است.'); return; }
    try {
        sc.chat('', privateDest || '', text);
    } catch (e) {
        addSystem('ارسال پیام ممکن نشد.');
        return;
    }
    elChatInput.value = '';
}

function setPrivateDest(id, name) {
    privateDest = id || '';
    privateDestName = name || '';
    if (privateDest) {
        elChatDestName.textContent = privateDestName;
        elChatDestWrap.hidden = false;
    } else {
        elChatDestWrap.hidden = true;
    }
    elChatInput.focus();
}

/* ------------------------------------------------------------------ */
/* user messages (warnings, kicks, ...)                                */
/* ------------------------------------------------------------------ */

function onUserMessage(sourceId, dest, username, time, privileged, kind, error, message) {
    switch (kind) {
    case 'kicked':
        intentionalClose = true;
        addSystem('شما توسط مدیر جلسه از کلاس خارج شدید.');
        setStatus('از کلاس اخراج شدید', 'off');
        cleanupLocalStreams();
        joined = false;
        if (sc) { try { sc.close(); } catch (e) { } }
        renderParticipants();
        refreshControlStates();
        break;
    case 'mute':
        addSystem('مدیر جلسه صدای شما را قطع کرد. برای صحبت دوباره میکروفون را روشن کنید.');
        if (myCamera) {
            myCamera.stream.getAudioTracks().forEach(function (t) { t.enabled = false; });
        }
        refreshControlStates();
        break;
    case 'clearchat':
        elChatBox.textContent = '';
        break;
    case 'error':
        // A record/unrecord error is the server's rejection of the
        // optimistic request.  Roll back to the authoritative user list
        // instead of leaving a false "recording" button on screen.
        if (failRecordingPending(message)) break;
        if (message) addSystem(String(message));
        break;
    case 'warning':
    case 'info':
        if (message) addSystem(String(message));
        break;
    case 'wb':
        wbHandle(message, privileged, sourceId);
        break;
    case 'quality':
        if (message == null) break;
        var _qun = (sc.users && sc.users[sourceId]) ? sc.users[sourceId].username : '';
        if (_qun) {
            USER_Q[_qun] = Math.max(0, Math.min(4, parseInt(message, 10) || 0));
            updateAntenna(_qun);
        }
        break;
    case 'accessall':
        if ((privileged || sourceId === sc.id) && message && typeof message === 'object') {
            __accRoot.global = Object.assign({}, __accRoot.global || {}, message);
            recomputeEffective();
            applyAccess();
            addSystem('تنظیمات دسترسی کلاس تغییر کرد.');
        }
        break;
    case 'access':
        if ((privileged || sourceId === sc.id) && message && typeof message === 'object') {
            ['mic', 'camera', 'chat', 'raise'].forEach(function (k) {
                if (k in message) ACC_USER[k] = !!message[k];
            });
            recomputeEffective();
            applyAccess();
            addSystem('دسترسی شما به امکانات کلاس تغییر کرد.');
        }
        break;
    default:
        break;
    }
}

/* ------------------------------------------------------------------ */
/* participants list + moderation                                      */
/* ------------------------------------------------------------------ */

function renderParticipants() {
    var box = elParticipants;
    box.textContent = '';
    var countEl = $('partCount');

    if (!sc || !sc.users || !Object.keys(sc.users).length) {
        if (countEl) countEl.hidden = true;
        var p = document.createElement('p');
        p.className = 'muted';
        p.textContent = joined ? 'هنوز شرکت‌کننده دیگری نیست.' : 'در حال اتصال…';
        box.appendChild(p);
        return;
    }

    // Galene's recorder is a system pseudo-user ("RECORDING"), not a person.
    // Filter every system client so RECORDING can never be counted as a
    // participant, even if a server keeps its delete event pending.
    var ids = Object.keys(sc.users).filter(function (id) {
        var u = sc.users[id];
        return u && !isRecordingUser(u) && !isSystemUser(u);
    });
    if (countEl) {
        countEl.hidden = false;
        countEl.textContent = ids.length;
    }
    var amOp = (sc.permissions || []).indexOf('op') >= 0;

    ids.forEach(function (id) {
        var u = sc.users[id];
        var isMe = (id === sc.id);
        if (!joinTimes[id]) joinTimes[id] = Date.now();

        var row = document.createElement('div');
        row.className = 'user-row';

        var dispName = fullNameFor(u.username);
        var av = document.createElement('span');
        av.className = 'uavatar';
        av.textContent = (dispName || '؟').trim().charAt(0) || '؟';
        row.appendChild(av);

        var info = document.createElement('div');
        info.className = 'uinfo';
        var nameLine = document.createElement('div');
        nameLine.className = 'uname-line';
        var name = document.createElement('b');
        name.textContent = dispName || u.username || '—';
        nameLine.appendChild(name);
        function badge(text, cls) {
            var s = document.createElement('span');
            s.className = 'ubadge ' + cls;
            s.textContent = text;
            nameLine.appendChild(s);
        }
        if (isMe) badge('شما', 'me');
        if ((u.permissions || []).indexOf('op') >= 0) badge('مدیر جلسه', 'op');
        if (u.data && u.data.raisehand) badge('دست بلند', 'hand');
        var dur = document.createElement('span');
        dur.className = 'u-dur';
        dur.setAttribute('data-dur-for', u.username || '');
        dur.textContent = presenceMinutes(u.username);
        dur.hidden = !dur.textContent;
        nameLine.appendChild(dur);
        var ant = document.createElement('span');
        ant.className = 'antenna';
        ant.setAttribute('data-quality-for', u.username || '');
        ant.setAttribute('data-lvl', String(USER_Q[u.username] || 0));
        ant.title = 'کیفیت اتصال اینترنت';
        ant.setAttribute('aria-label', 'کیفیت اتصال');
        ant.innerHTML = '<i></i><i></i><i></i><i></i>';
        nameLine.appendChild(ant);
        info.appendChild(nameLine);
        var sub = document.createElement('div');
        sub.className = 'muted usub';
        sub.textContent = 'از ساعت ' + fmtTime(new Date(joinTimes[id]));
        info.appendChild(sub);
        row.appendChild(info);

        var actions = document.createElement('div');
        actions.className = 'uactions';

        if (!isMe) {
            actions.appendChild(mkIconBtn('chat', 'پیام خصوصی', function () {
                setPrivateDest(id, dispName);
                switchTab('chat');
            }));
        }
        if (amOp && !isMe) {
            [['mic', 'mic', 'میکروفون'], ['camera', 'video', 'دوربین'],
             ['chat', 'chat', 'گفت‌وگو'], ['raise', 'hand', 'دست بلند']].forEach(function (spec) {
                var k = spec[0], granted = accessForUser(u.username, k);
                var tb = mkIconBtn(spec[1], spec[2] + (granted ? ': فعال' : ': غیرفعال'), function () {
                    var nv = tb.classList.contains('on') ? 0 : 1;
                    postAccess({scope: 'user', username: u.username, key: k, value: nv}).then(function (d) {
                        if (!d || !d.access) { addSystem('تغییر دسترسی انجام نشد.'); return; }
                        __accRoot.users = __accRoot.users || {};
                        __accRoot.users[u.username] = d.access;
                        tb.classList.toggle('on', !!nv);
                        tb.setAttribute('aria-pressed', nv ? 'true' : 'false');
                        tb.title = spec[2] + (nv ? ': فعال' : ': غیرفعال');
                        var patch = {};
                        patch[k] = !!nv;
                        try { sc.userMessage('access', id, patch); } catch (e) { }
                    });
                });
                tb.classList.add('acc-toggle');
                if (granted) tb.classList.add('on');
                tb.setAttribute('aria-pressed', granted ? 'true' : 'false');
                actions.appendChild(tb);
            });
            actions.appendChild(mkIconBtn('kick', 'اخراج از کلاس', function () {
                if (window.confirm('«' + dispName + '» از کلاس اخراج شود؟')) {
                    try { sc.userAction('kick', id); } catch (e) { }
                }
            }, true));
        }
        if (actions.children.length) row.appendChild(actions);
        box.appendChild(row);
    });
}


/* ------------------------------------------------------------------ */
/* downstream streams                                                  */
/* ------------------------------------------------------------------ */

function onDownStream(s) {
    // The teacher's composed recording is an upstream master, not another
    // participant tile or an input to its own audio graph (feedback loop).
    if (s.label === 'classrecording') return;
    if (s.pc && s.username) qualityPcs[s.username] = s.pc;
    var key = 'down:' + s.localId;
    var entry = tiles[key];
    if (!entry) {
        entry = makeTile(key, s.username || 'شرکت‌کننده',
                         s.label === 'screenshare' ? 'screenshare' : '');
    } else if (s.username) {
        entry.label.textContent = fullNameFor(s.username);
        entry.tile.setAttribute('data-username', s.username);
        entry.speaker.textContent = fullNameFor(s.username);
    }
    entry.username = s.username || entry.username || '';
    entry.kind = s.label || 'camera';
    entry.streamId = s.id || '';
    entry.localId = s.localId || key;
    s.onclose = function (replace) {
        if (s.label === 'screenshare') {
            if (remoteScreenTile === entry.tile) {
                remoteScreenStream = null;
                remoteScreenTile = null;
            }
            entry.tile.classList.remove('tile-board-mirror');
            syncBoardVideoRemote();
        }
        if (s.username) delete qualityPcs[s.username];
        if (!replace) removeTile(key);
    };
    s.onerror = function (e) { console.error(e); };
    s.ondowntrack = function (track, transceiver, stream) {
        attach(entry, stream);
        if (s.label === 'screenshare') {
            remoteScreenStream = stream || s.stream || null;
            remoteScreenTile = entry.tile;
            syncBoardVideoRemote();
        }
        if (track) {
            var _up = function () { updateTileVis(entry); };
            track.onmute = _up;
            track.onunmute = _up;
            setTimeout(_up, 300);
        }
    };
    s.onstatus = function (state) {
        entry.tile.classList.toggle('media-failed', state === 'failed');
    };
    if (s.stream) attach(entry, s.stream);
    if (s.label === 'screenshare') {
        remoteScreenStream = s.stream || remoteScreenStream || null;
        remoteScreenTile = entry.tile;
        syncBoardVideoRemote();
    }
    if (s.label === 'screenshare' && !entry.__fsWired) {
        entry.__fsWired = true;
        entry.tile.classList.add('tile-screen');
        entry.tile.title = 'برای مشاهدهٔ تمام‌صفحه کلیک کنید';
        entry.tile.addEventListener('click', function () {
            var el = entry.video || entry.tile;
            if (document.fullscreenElement) { document.exitFullscreen(); }
            else if (el.requestFullscreen) { el.requestFullscreen().catch(function () { }); }
        });
    }
}

/* ------------------------------------------------------------------ */
/* upstream: camera / mic / screen                                     */
/* ------------------------------------------------------------------ */

async function startUpstream(kind, opts) {
    opts = opts || {};
    if (!sc || !joined) return null;
    if (kind === 'camera' && myCamera && !opts.replace) return myCamera;
    if (kind === 'screenshare' && myScreen && !opts.replace) return myScreen;
    if (!opts.stream && (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia)) {
        showError('این مرورگر از دوربین/میکروفون پشتیبانی نمی‌کند یا صفحه روی HTTPS امن نیست.');
        return null;
    }

    var ms;
    try {
        if (opts.stream) {
            ms = opts.stream;   // caller-provided (e.g. local video file)
        } else if (kind === 'camera') {
            ms = await navigator.mediaDevices.getUserMedia(
                opts.audioOnly ? {audio: true} : {audio: true, video: true});
        } else {
            ms = await navigator.mediaDevices.getDisplayMedia({video: true});
        }
    } catch (e) {
        addSystem('دسترسی به ' + (kind === 'camera' ? 'دوربین/میکروفون' : 'صفحه‌نمایش') +
                  ' داده نشد. برای ارسال تصویر/صدا باید اجازه بدهید.');
        return null;
    }

    var s = sc.newUpStream(kind);
    s.label = kind;
    s.setStream(ms);

    var label = kind === 'camera' ? fullNameFor(USERNAME) : fullNameFor(USERNAME) + ' (اشتراک صفحه)';
    var entry = null;
    if (!opts.noTile) {
        entry = makeTile('up:' + kind, label, kind);
        entry.username = USERNAME;
        entry.kind = kind;
        entry.streamId = s.id || '';
        entry.localId = 'up:' + kind;
        if (kind === 'camera') entry.tile.classList.add('local-tile');
    }

    function addTrack(t) {
        t.onended = function () { stopUpstream(kind); };
        try {
            s.pc.addTransceiver(t, {direction: 'sendonly', streams: [ms]});
        } catch (e) { }
    }
    ms.onaddtrack = function (e) { addTrack(e.track); };
    ms.getTracks().forEach(addTrack);

    if (entry) { entry.video.muted = true; attach(entry, ms); }

    s.onclose = function () {
        try { ms.getTracks().forEach(function (t) { t.stop(); }); } catch (e) { }
        if (kind === 'camera') myCamera = null; else myScreen = null;
        removeTile('up:' + kind);
        refreshControlStates();
    };
    s.onerror = function (e) { console.error(e); };

    if (kind === 'camera') myCamera = s; else myScreen = s;
    noteRecordingMediaChanged();
    if (kind === 'screenshare' && !opts.noTile) syncBoardVideoRemote();
    refreshControlStates();
    return s;
}

function stopUpstream(kind) {
    var s = kind === 'camera' ? myCamera : myScreen;
    if (!s) return;
    try { s.stream.getTracks().forEach(function (t) { t.stop(); }); } catch (e) { }
    try { s.close(); } catch (e) { }
    if (kind === 'camera') myCamera = null; else myScreen = null;
    removeTile('up:' + kind);
    noteRecordingMediaChanged();
    if (kind === 'screenshare') {
        clearPresentPreview();
        syncBoardVideoRemote();
    }
    refreshControlStates();
}

/* Local video presentation (v14): the teacher's file plays on their own
   device and its frames are published as a screenshare stream — the
   file is never uploaded to or stored on the server. */
var presentVideoEl = null;
var boardVideoRemote = false, remoteScreenStream = null, remoteScreenTile = null;
var remoteMirrorEl = null, mirroredScreenTile = null;

function syncBoardVideoRemote() {
    var layer = $('boardVideoLayer');
    if (!layer) return;
    // A locally presented video already owns this layer. Otherwise mirror
    // the active screenshare stream directly; do not wait for a separate
    // whiteboard "vid" flag (normal getDisplayMedia does not send one).
    if (presentVideoEl) return;
    var localEntry = tiles['up:screenshare'];
    var stream = remoteScreenStream || (myScreen && myScreen.stream) || null;
    var sourceTile = remoteScreenStream ? remoteScreenTile :
        (localEntry ? localEntry.tile : null);
    var hasVideo = !!(stream && stream.getVideoTracks && stream.getVideoTracks().length);
    if (mirroredScreenTile && mirroredScreenTile !== sourceTile) {
        mirroredScreenTile.classList.remove('tile-board-mirror');
    }
    if (sourceTile) sourceTile.classList.toggle('tile-board-mirror', hasVideo);
    mirroredScreenTile = hasVideo ? sourceTile : null;
    if (hasVideo) {
        if (!remoteMirrorEl || remoteMirrorEl.parentNode !== layer) {
            remoteMirrorEl = document.createElement('video');
            remoteMirrorEl.className = 'board-video-el';
            remoteMirrorEl.muted = true;
            remoteMirrorEl.playsInline = true;
            remoteMirrorEl.autoplay = true;
            layer.innerHTML = '';
            layer.appendChild(remoteMirrorEl);
        }
        if (remoteMirrorEl.srcObject !== stream) {
            remoteMirrorEl.srcObject = stream;
            remoteMirrorEl.play().catch(function () { });
        }
        layer.hidden = false;
    } else {
        if (remoteMirrorEl) {
            try { remoteMirrorEl.pause(); } catch (e) { }
            remoteMirrorEl = null;
        }
        layer.innerHTML = '';
        layer.hidden = true;
    }
}

function wbBgVideo() {
    var bg = $('boardBg');
    return bg ? bg.querySelector('video') : null;
}

function bvTarget() {
    return presentVideoEl || wbBgVideo();
}

function bvFmt(sec) {
    if (!isFinite(sec) || sec < 0) sec = 0;
    var m = Math.floor(sec / 60), ss = Math.floor(sec % 60);
    return m + ':' + (ss < 10 ? '0' : '') + ss;
}

function bvSync() {
    var v = bvTarget(), ctr = $('boardVideoControls');
    if (!v || !ctr) return;
    var seek = $('bvSeek'), time = $('bvTime'), play = $('bvPlay');
    if (seek && v.duration) seek.value = String(Math.round(v.currentTime / v.duration * 1000));
    if (time) time.textContent = bvFmt(v.currentTime) + ' / ' + bvFmt(v.duration || 0);
    if (play) play.textContent = v.paused ? '\u25B6' : '\u275A\u275A';
}

function bvShowControls() {
    var ctr = $('boardVideoControls');
    if (ctr) ctr.hidden = false;
}

function bvWire(v) {
    if (!v) return;
    if (!v.__bvWired) {
        v.__bvWired = true;
        v.addEventListener('timeupdate', bvSync);
        v.addEventListener('play', bvSync);
        v.addEventListener('pause', bvSync);
        v.addEventListener('loadedmetadata', bvSync);
    }
    bvShowControls();
    bvSync();
}

// captureStream() does not include the element's audio in every browser.
// Add a WebAudio destination when necessary so a presented lesson keeps its
// sound in the recording as well as on the teacher's own screen.
function capturePresentStream(v) {
    var ms = v.captureStream();
    if (ms.getAudioTracks().length) return ms;
    var AudioContext = window.AudioContext || window.webkitAudioContext;
    if (!AudioContext) return ms;
    try {
        var ctx = new AudioContext();
        var source = ctx.createMediaElementSource(v);
        var destination = ctx.createMediaStreamDestination();
        source.connect(destination);
        source.connect(ctx.destination);
        destination.stream.getAudioTracks().forEach(function (track) {
            ms.addTrack(track);
        });
        v.__presentAudio = {context: ctx, source: source, destination: destination};
        if (ctx.state === 'suspended') ctx.resume().catch(function () { });
    } catch (e) {
        // Video capture still works if WebAudio is unavailable or this
        // element has already been connected to an audio graph.
        console.warn('Could not capture presented video audio', e);
    }
    return ms;
}

function disposePresentAudio(v) {
    var audio = v && v.__presentAudio;
    if (!audio) return;
    try { audio.source.disconnect(); } catch (e) { }
    try { audio.destination.disconnect(); } catch (e) { }
    try { audio.context.close(); } catch (e) { }
    v.__presentAudio = null;
}

function clearPresentPreview() {
    if (presentVideoEl) {
        try { presentVideoEl.pause(); } catch (e) { }
        disposePresentAudio(presentVideoEl);
        try { URL.revokeObjectURL(presentVideoEl.src); } catch (e) { }
        presentVideoEl = null;
    }
    var layer = $('boardVideoLayer');
    if (layer) { layer.hidden = true; layer.innerHTML = ''; }
    var ctr = $('boardVideoControls');
    if (ctr && !wbBgVideo()) ctr.hidden = true;
}

function stopPresentVideo() {
    clearPresentPreview();
    wbSend({t: 'vid', on: 0});
    if (myScreen) stopUpstream('screenshare');
    refreshControlStates();
}

async function presentVideoFile(file) {
    if (!joined || !sc) { addSystem('ابتدا وارد کلاس شوید.'); return false; }
    var layer = $('boardVideoLayer');
    var pv = document.createElement('video');
    pv.src = URL.createObjectURL(file);
    pv.playsInline = true;
    pv.className = 'board-video-el';
    if (layer) { layer.hidden = false; layer.innerHTML = ''; layer.appendChild(pv); }
    try { await pv.play(); } catch (e) { }
    if (!pv.captureStream) {
        addSystem('استریم محلی فایل در این مرورگر پشتیبانی نمی‌شود؛ فایل روی سرور بارگذاری می‌شود.');
        clearPresentPreview();
        return false;
    }
    var ms = capturePresentStream(pv);
    if (!ms.getVideoTracks().length) { clearPresentPreview(); return false; }

    // Keep the old media stream alive until the replacement offer is
    // negotiated, but release the previous preview's audio graph and URL.
    clearPresentPreview();
    presentVideoEl = pv;
    pv.onended = function () { stopPresentVideo(); };
    var up = await startUpstream('screenshare', {
        stream: ms, noTile: true, replace: !!myScreen,
    });
    if (!up) { clearPresentPreview(); return false; }
    bvWire(pv);
    wbSend({t: 'vid', on: 1});
    addSystem('فایل ویدیویی روی تخته در حال ارائهٔ جریانی است (مستقیم از دستگاه شما، بدون ذخیره روی سرور).');
    return true;
}
async function toggleCamera() {
    if (!joined || !sc) return;
    if (!wbIsManager() && !ACC.camera) {
        var _cvOn = !!(myCamera && myCamera.stream.getVideoTracks().some(function (t) { return t.enabled; }));
        if (!_cvOn) { addSystem('دوربین شما در این کلاس غیرفعال است.'); return; }
    }
    if (myCamera) {
        var hasVideo = myCamera.stream.getVideoTracks().length > 0;
        stopUpstream('camera');
        if (hasVideo) return;          // was on -> now off
    }
    await startUpstream('camera', {});
}

async function toggleMic() {
    if (!joined || !sc) return;
    if (!wbIsManager() && !ACC.mic) {
        var _at = myCamera ? myCamera.stream.getAudioTracks() : [];
        var _on = _at.some(function (t) { return t.enabled; });
        if (!_on) { addSystem('میکروفون شما در این کلاس غیرفعال است.'); return; }
    }
    if (myCamera) {
        var tracks = myCamera.stream.getAudioTracks();
        if (tracks.length) {
            var turningOn = !tracks[0].enabled;
            var videoLive = myCamera.stream.getVideoTracks().some(function (t) { return t.enabled; });
            if (!turningOn && !videoLive) {
                // the mic was the only thing publishing: close the
                // stream so this user's frame disappears for everyone
                stopUpstream('camera');
                refreshControlStates();
                return;
            }
            tracks.forEach(function (t) { t.enabled = turningOn; });
            refreshControlStates();
            return;
        }
    }
    await startUpstream('camera', {audioOnly: true});
}

async function toggleScreen() {
    if (!joined || !sc) return;
    if (presentVideoEl) { stopPresentVideo(); return; }
    if (myScreen) {
        stopUpstream('screenshare');
        return;
    }
    if (navigator.mediaDevices && !navigator.mediaDevices.getDisplayMedia) {
        addSystem('اشتراک صفحه در این مرورگر پشتیبانی نمی‌شود.');
        return;
    }
    await startUpstream('screenshare', {});
}

function sendRecordingGroupAction() {
    if (!sc) return;
    var action = recording ? 'record' : 'unrecord';
    // Keep the original call shape for protocol compatibility and older
    // classroom instrumentation; action is used for ownership bookkeeping.
    sc.groupAction(recording ? 'record' : 'unrecord');
    if (recordingPending && recordingPending.want === recording) {
        recordingPending.own = true;
    }
    // Only a record request made by this browser gives it permission to
    // clean up a group recording after a composite failure.  Keep that
    // ownership through a pending unrecord; it is cleared only when the
    // authoritative stopped state arrives (or the stop is known to fail).
    if (action === 'record') recordActionSent = true;
}

function toggleRecord() {
    if (!joined || !sc || recordingPending) return;
    // Optimistically update the icon, but do not claim success in chat.
    // The RECORDING user event confirms the operation; camera/screen
    // events do not reconcile or cancel this pending request.
    recording = !recording;
    var want = recording;
    recordingPending = {want: want, timer: null, own: false};
    recordingPending.timer = setTimeout(function () {
        if (!recordingPending || recordingPending.want !== want) return;
        failRecordingPending(want ? 'تأیید شروع ضبط دریافت نشد.'
                                  : 'تأیید توقف ضبط دریافت نشد.');
    }, want ? 20000 : 5000);
    try {
        if (want) {
            // Establish the composed upstream before asking Galene to record.
            // Otherwise the raw camera/screen files can contain a prefix for
            // which no whiteboard-composite segment exists.
            recordActionSent = false;
            startClassRecording().then(function (ok) {
                if (ok && recording && recordingPending && recordingPending.want) {
                    sendRecordingGroupAction();
                }
            }).catch(function (e) {
                console.error('Could not start class composite recording', e);
            });
        } else {
            // Close the composite first so its final segment is flushed;
            // the server-side unrecord then closes the other raw tracks.
            stopClassRecording();
            sendRecordingGroupAction();
        }
    } catch (e) {
        clearRecordingPending();
        recording = !want;
        if (want) {
            recordActionSent = false;
            stopClassRecording();
        }
        else if (recording) startClassRecording().catch(function () { });
        addSystem('شروع/توقف ضبط ممکن نشد.');
        refreshControlStates();
        return;
    }
    refreshControlStates();
}

function toggleRaise() {
    if (!joined || !sc) return;
    if (!wbIsManager() && !ACC.raise && !raised) {
        addSystem('دست بلند کردن در این کلاس غیرفعال است.'); return;
    }
    raised = !raised;
    try {
        sc.userAction('setdata', sc.id, {raisehand: raised ? true : null});
    } catch (e) {
        raised = !raised;
    }
    refreshControlStates();
}

function refreshControlStates() {
    var dis = !joined;
    [elCamera, elMic, elScreen, elRaise].forEach(function (b) {
        if (b) b.disabled = dis;
    });
    if (elRecord) elRecord.disabled = dis || !!recordingPending;
    if (elRecordingSources) {
        elRecordingSources.disabled = dis || !canRecord;
        elRecordingSources.hidden = !canRecord;
    }

    var camVideo = !!(myCamera &&
        myCamera.stream.getVideoTracks().some(function (t) { return t.enabled; }));
    if (elCamera) {
        elCamera.classList.toggle('is-off', !dis && !camVideo);
        elCamera.classList.toggle('active', camVideo);
        elCamera.innerHTML = icon(camVideo ? 'video' : 'videooff', 22);
        elCamera.setAttribute('data-label', 'دوربین');
        elCamera.title = camVideo ? 'خاموش کردن دوربین' : 'روشن کردن دوربین';
    }
    var micOn = !!(myCamera &&
        myCamera.stream.getAudioTracks().some(function (t) { return t.enabled; }));
    if (elMic) {
        elMic.classList.toggle('is-off', !dis && !micOn);
        elMic.classList.toggle('active', micOn);
        elMic.innerHTML = icon(micOn ? 'mic' : 'micoff', 22);
        elMic.setAttribute('data-label', 'میکروفون');
        elMic.title = micOn ? 'بی‌صدا کردن میکروفون' : 'روشن کردن میکروفون';
    }
    if (elScreen) {
        elScreen.classList.toggle('active', !!myScreen);
        elScreen.innerHTML = icon('screen', 22);
        elScreen.setAttribute('data-label', 'اشتراک صفحه');
        elScreen.title = myScreen ? 'توقف اشتراک صفحه' : 'اشتراک صفحه';
    }
    if (elRecord) {
        var recordLabel = recordingPending
            ? (recordingPending.want ? 'در حال شروع ضبط…' : 'در حال توقف ضبط…')
            : (recording ? 'در حال ضبط' : 'ضبط');
        elRecord.classList.toggle('rec-on', recording);
        elRecord.innerHTML = icon(recording ? 'stop' : 'record', 20);
        elRecord.setAttribute('data-label', recordLabel);
        elRecord.title = recordingPending ? recordLabel
            : (recording ? 'توقف ضبط' : 'شروع ضبط');
    }
    if (!wbIsManager()) {
        if (elCamera && !ACC.camera && !camVideo) elCamera.disabled = true;
        if (elMic && !ACC.mic && !micOn) elMic.disabled = true;
        if (elRaise && !ACC.raise && !raised) elRaise.disabled = true;
    }
    if (elRaise) {
        elRaise.classList.toggle('active', raised);
        elRaise.innerHTML = icon('hand', 22);
        elRaise.setAttribute('data-label', 'دست بلند');
        elRaise.title = raised ? 'پایین آوردن دست' : 'دست بلند';
    }
}


/* ------------------------------------------------------------------ */
/* file transfer                                                       */
/* ------------------------------------------------------------------ */

function onFileTransfer(f) {
    var node = document.createElement('div');
    node.className = 'file-offer';

    var line = document.createElement('div');
    line.textContent = f.up
        ? ('ارسال فایل «' + f.name + '» به ' + fullNameFor(f.username))
        : ('فایل از ' + fullNameFor(f.username) + ' : «' + f.name + '»');
    node.appendChild(line);

    var status = document.createElement('div');
    status.className = 'muted';
    node.appendChild(status);

    var actions = document.createElement('div');
    actions.className = 'flex';
    actions.style.marginTop = '6px';
    if (!f.up) {
        actions.appendChild(mkBtn('دریافت فایل', '', function () { f.receive(); }));
        actions.appendChild(mkBtn('رد کردن', '', function () { f.cancel(); }));
    } else {
        actions.appendChild(mkBtn('لغو ارسال', '', function () { f.cancel(); }));
    }
    node.appendChild(actions);

    f.onevent = function (state, data) {
        switch (state) {
        case 'inviting':
            status.textContent = 'در انتظار پذیرش گیرنده…';
            break;
        case 'connecting':
            status.textContent = 'در حال اتصال…';
            break;
        case 'connected':
            status.textContent = f.up ? 'در حال ارسال…' : 'در حال دریافت…';
            break;
        case 'done':
            actions.textContent = '';
            if (!f.up) {
                status.textContent = 'دریافت شد:';
                var a = document.createElement('a');
                a.href = URL.createObjectURL(data);
                a.download = f.name;
                a.textContent = f.name;
                node.appendChild(a);
            } else {
                status.textContent = 'ارسال شد ✓';
            }
            break;
        case 'cancelled':
            actions.textContent = '';
            status.textContent = 'لغو شد' + (data ? ' — ' + data : '');
            break;
        default:
            break;
        }
    };

    addBubble({who: fullNameFor(f.username) || 'فایل', mine: !!f.up, node: node, time: new Date()});
}

/* ------------------------------------------------------------------ */
/* interactive whiteboard — realtime over the Galene protocol          */
/*                                                                     */
/* Strokes travel to the whole class instantly as Galene userMessages  */
/* (kind 'wb'); the portal only persists them so late joiners and      */
/* reloads get a snapshot, and serves as a fallback transport while    */
/* the media connection is down. Attendance join-times below come      */
/* from Galene presence events, not polling.                           */
/* ------------------------------------------------------------------ */

var wbCanvas = null, wbHost = null, wbCtx = null;
var WB_SPACE = 'baci-board-16x9-v1';
var WB_LOGICAL_W = 1600, WB_LOGICAL_H = 900;
var WB_BITMAP_W = 1920, WB_BITMAP_H = 1080;
var wbStrokes = [];          // finalized strokes (snapshot + Galene + own)
var wbLive = {};             // id -> in-progress stroke received from peers
var wbDead = {};             // ids invalidated by a clear
var wbFp = {};               // fingerprint set for snapshot dedupe
var wbDrawing = null;        // own in-progress stroke
var wbLastSeq = -1, wbBgVersion = -1, wbStrokeGen = -1;
var wbReconcileTimer = null;

function wbFingerprint(s) {
    if (!s || !s.points || !s.points.length) return '';
    var f = s.points[0], l = s.points[s.points.length - 1];
    return (s.erase ? 'E|' : '') + (s.color || '') + '|' + (s.width || 3) + '|' + s.points.length +
           '|' + f[0] + ',' + f[1] + '|' + l[0] + ',' + l[1];
}

function wbUid() {
    return USERNAME + '-' + Date.now().toString(36) + '-' +
           Math.random().toString(36).slice(2, 8);
}

function wbSend(obj) {
    if (sc && joined) {
        try { sc.userMessage('wb', '', obj); } catch (e) { }
    }
}

function wbHandle(msg, privileged, sourceId) {
    if (!msg || typeof msg !== 'object') return;
    var own = !!(sc && sourceId === sc.id);
    switch (msg.t) {
    case 'vid':
        boardVideoRemote = !!msg.on;
        syncBoardVideoRemote();
        break;
    case 'cancel':
        if (msg.id) { delete wbLive[msg.id]; wbScheduleRender(); }
        break;
    case 'part': {
        if (own || !msg.id || wbDead[msg.id] ||
            !Array.isArray(msg.pts) || !msg.pts.length) return;
        var cur = wbLive[msg.id];
        if (!cur) {
            cur = wbLive[msg.id] = {id: msg.id, color: msg.color || '#dc2626',
                                    width: msg.width || 3, erase: msg.erase ? 1 : 0, points: []};
        }
        msg.pts.forEach(function (p) { cur.points.push(p); });
        wbScheduleRender();
        break;
    }
    case 'stroke': {
        if (!msg.id || wbDead[msg.id] ||
            !Array.isArray(msg.points) || msg.points.length < 2) return;
        delete wbLive[msg.id];
        if (own) return;                     // already applied locally
        var st = {id: msg.id, color: msg.color, width: msg.width, erase: msg.erase ? 1 : 0, points: msg.points};
        var fp = wbFingerprint(st);
        if (fp && wbFp[fp]) return;          // already in the snapshot
        wbStrokes.push(st);
        if (fp) wbFp[fp] = true;
        wbScheduleRender();
        break;
    }
    case 'erase': {
        var eids = msg.ids || [], eseqs = msg.seqs || [];
        wbStrokes = wbStrokes.filter(function (s) {
            return !(eids.indexOf(s.id) >= 0 || (s.seq && eseqs.indexOf(s.seq) >= 0));
        });
        eids.forEach(function (id) { wbDead[id] = true; });
        wbScheduleRender();
        break;
    }
    case 'laser':
        if (!own && typeof msg.x === 'number' && typeof msg.y === 'number') {
            wbLaserAddLocal(msg.id || 'x', [msg.x, msg.y]); wbLaserRender(); wbLaserShow([msg.x, msg.y]);
        }
        break;
    case 'clear':
        if (privileged || own) wbClearLocal();
        break;
    case 'bg':
        if (privileged || own) wbLoadSnapshot();
        break;
    case 'view':
        if (!own && msg.view) wbApplyView(msg.view, 0);
        break;
    default:
        break;
    }
}

function wbClearLocal() {
    Object.keys(wbLive).forEach(function (id) { wbDead[id] = true; });
    wbStrokes.forEach(function (s) { if (s.id) wbDead[s.id] = true; });
    wbStrokes = [];
    wbLive = {};
    wbFp = {};
    wbStrokeGen = -1;
    wbLastSeq = -1;
    wbRender();
}

function wbApplySnapshot(d) {
    if (!d) return;
    if (typeof d.view_version === 'number') wbViewVersion = d.view_version;
    if (d.view) wbApplyView(d.view, d.view_version);
    if (!d.changed) { wbViewReady = true; return; }
    if (d.full) {
        wbStrokes = (d.strokes || []).map(function (s) {
            return {seq: s.seq, uid: s.uid || '', id: s.uid || ('srv-' + s.seq),
                    color: s.color, width: s.width, erase: s.erase || 0, points: s.points};
        });
        wbFp = {};
        wbStrokes.forEach(function (s) {
            var fp = wbFingerprint(s);
            if (fp) wbFp[fp] = true;
        });
        wbLive = {};
        var bg = $('boardBg');
        if (bg && d.background_html !== undefined) {
            bg.innerHTML = d.background_html;
            wbRenderPdfs();
            var _bv = bg.querySelector('video');
            if (_bv) { _bv.removeAttribute('controls'); bvWire(_bv); }
            else if (!presentVideoEl) { var _ctr = $('boardVideoControls'); if (_ctr) _ctr.hidden = true; }
        }
        if (d.background_book_id !== undefined) wbBgId = d.background_book_id || null;
        if (typeof d.bg_page === 'number') { wbPage = d.bg_page; wbPageLabelUpdate(); }
        if (typeof d.bg_pages === 'number' && d.bg_pages > 0) {
            wbBgPages = d.bg_pages;
            if (wbPage > wbBgPages) wbPage = wbBgPages;
            wbPageLabelUpdate();
        } else if (d.background_kind !== 'pdf') { wbBgPages = null; }
        var _isPdf = (d.background_kind === 'pdf');
        var _pg = $('wbPageGroup'); if (_pg) _pg.hidden = !_isPdf;
        var _pill = $('boardPageLabel'); if (_pill) _pill.hidden = !_isPdf;
    } else {
        (d.strokes || []).forEach(function (s) {
            var fp = wbFingerprint(s);
            if (fp && wbFp[fp]) return;
            wbStrokes.push({seq: s.seq, uid: s.uid || '', id: s.uid || ('srv-' + s.seq), color: s.color, width: s.width, erase: s.erase || 0, points: s.points});
            if (fp) wbFp[fp] = true;
        });
    }
    wbLastSeq = d.last_seq;
    wbBgVersion = d.bg_version;
    wbStrokeGen = d.stroke_gen;
    // Do not publish the default page/zoom before the real shared snapshot
    // (and its PDF page) has arrived.
    wbViewReady = true;
    wbRender();
}

function wbFetch(params) {
    var url = '/api/classes/' + CLASS_ID + '/whiteboard' + (params || '');
    return fetch(url, {credentials: 'same-origin'})
        .then(function (r) { return r.json(); });
}

function wbLoadSnapshot() {
    return wbFetch('').then(wbApplySnapshot).catch(function () { });
}

function wbReconcile() {
    var q = '?since_seq=' + wbLastSeq + '&bg_version=' + wbBgVersion +
            '&stroke_gen=' + wbStrokeGen + '&view_version=' + wbViewVersion;
    return wbFetch(q).then(wbApplySnapshot).catch(function () { });
}

function wbOnJoined() {
    wbLoadSnapshot();
    if (!wbReconcileTimer) {
        wbReconcileTimer = setInterval(function () {
            if (joined) wbReconcile();
        }, 30000);
    }
}

function wbDrawStroke(s) {
    if (!s.points || !s.points.length) return;
    var ctx = wbCtx;
    ctx.globalCompositeOperation = s.erase ? 'destination-out' : 'source-over';
    ctx.strokeStyle = s.color || '#dc2626';
    ctx.lineWidth = (s.width || 3) * Math.max(1, wbCanvas.width / 1000);
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';
    var pts = s.points.map(function (p) {
        return [p[0] / 1000 * wbCanvas.width, p[1] / 1000 * wbCanvas.height];
    });
    ctx.beginPath();
    if (pts.length < 3) {
        ctx.moveTo(pts[0][0], pts[0][1]);
        for (var i = 1; i < pts.length; i++) ctx.lineTo(pts[i][0], pts[i][1]);
    } else {
        ctx.moveTo(pts[0][0], pts[0][1]);
        for (var j = 1; j < pts.length - 1; j++) {
            var mx = (pts[j][0] + pts[j + 1][0]) / 2, my = (pts[j][1] + pts[j + 1][1]) / 2;
            ctx.quadraticCurveTo(pts[j][0], pts[j][1], mx, my);
        }
        ctx.lineTo(pts[pts.length - 1][0], pts[pts.length - 1][1]);
    }
    ctx.stroke();
    ctx.globalCompositeOperation = 'source-over';
}

var wbRenderQueued = false;
function wbScheduleRender() {
    if (wbRenderQueued) return;
    wbRenderQueued = true;
    var raf = window.requestAnimationFrame || function (fn) {
        return window.setTimeout(fn, 16);
    };
    raf(function () {
        wbRenderQueued = false;
        wbRender();
    });
}

function wbRender() {
    if (!wbCanvas || !wbCtx || !wbHost) return;
    var inner = $('boardInner');
    if (wbCanvas.width !== WB_BITMAP_W || wbCanvas.height !== WB_BITMAP_H) {
        wbCanvas.width = WB_BITMAP_W;
        wbCanvas.height = WB_BITMAP_H;
    }
    if (inner) {
        // Keep the logical board's origin locked to the board viewport itself.
        // Do not set inset:auto after left/top: the inset shorthand would erase
        // those offsets and let RTL static-position rules choose the origin.
        inner.style.position = 'absolute';
        inner.style.width = WB_LOGICAL_W + 'px';
        inner.style.height = WB_LOGICAL_H + 'px';
        inner.style.setProperty('inset', '0 auto auto 0', 'important');
        inner.style.transformOrigin = '0 0';
    }
    // The input canvas is the same logical 16:9 surface as the PDF and ink.
    // Explicit dimensions avoid percentage sizing against an unexpected
    // containing block when a classroom has side panels in its flex layout.
    wbCanvas.style.setProperty('position', 'absolute', 'important');
    wbCanvas.style.setProperty('inset', '0 auto auto 0', 'important');
    wbCanvas.style.setProperty('width', WB_LOGICAL_W + 'px', 'important');
    wbCanvas.style.setProperty('height', WB_LOGICAL_H + 'px', 'important');
    wbZoomClamp();
    wbApplyZoom();
    wbCtx.clearRect(0, 0, WB_BITMAP_W, WB_BITMAP_H);
    wbStrokes.forEach(wbDrawStroke);
    Object.keys(wbLive).forEach(function (id) { wbDrawStroke(wbLive[id]); });
    if (wbDrawing) wbDrawStroke(wbDrawing);
    wbLaserRender();
}

function wbPos(e) {
    var r = wbCanvas.getBoundingClientRect();
    return [Math.round((e.clientX - r.left) / r.width * 1000),
            Math.round((e.clientY - r.top) / r.height * 1000)];
}

function wbPersist(stroke) {
    return fetch('/api/classes/' + CLASS_ID + '/whiteboard/stroke', {
        method: 'POST',
        credentials: 'same-origin',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({color: stroke.color, width: stroke.width, points: stroke.points}),
    }).then(function (r) { return r.json(); }).catch(function () { return null; });
}

var wbTool = 'pen';
// s is a device-independent zoom multiplier over the shared 16:9 fit.
var WB_ZOOM_MIN = 0.8, WB_ZOOM_MAX = 4;
var wbZoom = {s: 1, tx: 0, ty: 0};
var wbLaserTimer = null, wbLastLaserSend = 0;

function faDigits(n) {
    return String(n).replace(/\d/g, function (d) { return '۰۱۲۳۴۵۶۷۸۹'[d]; });
}

function wbLaserShow(p) {
    var el = $('wbLaser');
    if (!el) return;
    el.hidden = false;
    el.style.left = (p[0] / 10) + '%';
    el.style.top = (p[1] / 10) + '%';
    if (wbLaserTimer) clearTimeout(wbLaserTimer);
    wbLaserTimer = setTimeout(wbLaserHide, 1600);
}

function wbLaserHide() {
    var el = $('wbLaser');
    if (el) el.hidden = true;
}

var wbLaserStrokes = [], wbLaserCur = null;

function wbLaserSend(p) {
    var now = Date.now();
    if (now - wbLastLaserSend < 50) return;
    wbLastLaserSend = now;
    wbSend({t: 'laser', id: wbLaserCur ? wbLaserCur.id : '', x: p[0], y: p[1]});
}

function wbLaserAddLocal(id, p) {
    var st = null;
    for (var i = 0; i < wbLaserStrokes.length; i++) {
        if (wbLaserStrokes[i].id === id) { st = wbLaserStrokes[i]; break; }
    }
    if (!st) { st = {id: id, pts: []}; wbLaserStrokes.push(st); }
    st.pts.push([p[0], p[1], Date.now()]);
    if (st.pts.length > 500) st.pts.shift();
    return st;
}

function wbLaserRender() {
    var lc = $('wbLaserCanvas');
    if (!lc || !wbCanvas || !wbCanvas.width) return;
    if (lc.width !== wbCanvas.width || lc.height !== wbCanvas.height) {
        lc.width = wbCanvas.width; lc.height = wbCanvas.height;
    }
    var now = Date.now();
    var alive = false;
    wbLaserStrokes = wbLaserStrokes.filter(function (st) {
        st.pts = st.pts.filter(function (q) { return now - q[2] <= 2000; });
        if (st.pts.length) alive = true;
        return st.pts.length > 0;
    });
    lc.hidden = !alive;
    if (!alive) return;
    var ctx = lc.getContext('2d');
    ctx.clearRect(0, 0, lc.width, lc.height);
    ctx.strokeStyle = '#ef4444';
    ctx.lineWidth = Math.max(2, 4 * (lc.width / 1000));
    ctx.lineCap = 'round'; ctx.lineJoin = 'round';
    ctx.shadowColor = 'rgba(239,68,68,.8)';
    ctx.shadowBlur = Math.max(2, lc.width / 200);
    wbLaserStrokes.forEach(function (st) {
        // points expire oldest-first, so the stroke unwinds gradually
        // from its first pixel to its last (v18)
        var run = [];
        var flush = function () {
            if (run.length >= 2) {
                ctx.beginPath();
                ctx.moveTo(run[0][0] / 1000 * lc.width, run[0][1] / 1000 * lc.height);
                for (var i = 1; i < run.length; i++) {
                    ctx.lineTo(run[i][0] / 1000 * lc.width, run[i][1] / 1000 * lc.height);
                }
                ctx.stroke();
            } else if (run.length === 1) {
                ctx.beginPath();
                ctx.arc(run[0][0] / 1000 * lc.width, run[0][1] / 1000 * lc.height,
                        Math.max(1.5, lc.width / 400), 0, 6.2832);
                ctx.fillStyle = '#ef4444';
                ctx.fill();
            }
            run = [];
        };
        for (var i = 0; i < st.pts.length; i++) {
            var q = st.pts[i];
            if (run.length && Math.hypot(q[0] - run[run.length - 1][0], q[1] - run[run.length - 1][1]) > 60) flush();
            run.push(q);
        }
        flush();
    });
}
setInterval(function () { if (wbLaserStrokes.length) wbLaserRender(); }, 120);

function wbFitMetrics() {
    if (!wbHost) return null;
    // clientWidth/clientHeight are local to boardWrap (excluding its border).
    // Never measure from window/screen coordinates: the classroom uses
    // adjacent flex columns for participants, stage and chat.
    var width = wbHost.clientWidth, height = wbHost.clientHeight;
    if (!width || !height) return null;
    var fit = Math.min(width / WB_LOGICAL_W, height / WB_LOGICAL_H);
    return {
        width: width,
        height: height,
        fit: fit
    };
}

function wbApplyZoom() {
    var inner = $('boardInner');
    var m = wbFitMetrics();
    if (!inner || !m) return;
    var total = m.fit * wbZoom.s;
    var scaledWidth = WB_LOGICAL_W * total, scaledHeight = WB_LOGICAL_H * total;
    // Re-center the fitted board at every zoom level before applying pan.
    var x = (m.width - scaledWidth) / 2 + wbZoom.tx;
    var y = (m.height - scaledHeight) / 2 + wbZoom.ty;
    inner.style.transformOrigin = '0 0';
    inner.style.transform = 'translate(' + x + 'px,' + y + 'px) scale(' + total + ')';
    var lab = $('wbZoomLabel');
    if (lab) lab.textContent = faDigits(Math.round(wbZoom.s * 100)) + '٪';
    var zoomIn = $('wbZoomIn'), zoomOut = $('wbZoomOut');
    if (zoomIn) zoomIn.disabled = wbZoom.s >= WB_ZOOM_MAX - 0.001;
    if (zoomOut) zoomOut.disabled = wbZoom.s <= WB_ZOOM_MIN + 0.001;
    wbScheduleViewPost();
}

/* Shared board view (v12): the teacher's zoom/pan/PDF page is posted to
   the server and broadcast, so students see exactly the teacher's board. */
var wbViewVersion = -1, wbViewTimer = null, wbViewMine = 0, wbPage = 1, wbBgId = null;
var wbBgPages = null, wbViewReady = false;

function wbIsManager() {
    var w = $('boardWrap');
    return !!(w && w.dataset && w.dataset.canManage === '1');
}

function wbPageLabelUpdate() {
    var txt = wbBgPages ? (faDigits(wbPage) + ' / ' + faDigits(wbBgPages)) : String(wbPage);
    var l = $('wbPageLabel');
    if (l) l.textContent = txt;
    var f = $('boardPageLabel');
    if (f) f.textContent = wbBgPages ? (wbPage + ' / ' + wbBgPages) : String(wbPage);
    var pn = $('wbPageNext'), pp = $('wbPagePrev');
    if (pn) pn.disabled = !!(wbBgPages && wbPage >= wbBgPages);
    if (pp) pp.disabled = wbPage <= 1;
}

var pdfDocs = {};

function wbFitPdfPage(img) {
    if (!img || !img.naturalWidth || !img.naturalHeight) return;
    var frame = img.closest('.pdf-page-frame');
    if (!frame) return;
    // clientWidth/clientHeight are layout dimensions, unaffected by boardInner's zoom transform.
    var w = frame.clientWidth, h = frame.clientHeight;
    if (!w || !h) return;
    var scale = Math.min(w / img.naturalWidth, h / img.naturalHeight);
    if (!isFinite(scale) || scale <= 0) return;
    var width = Math.max(1, Math.round(img.naturalWidth * scale));
    var height = Math.max(1, Math.round(img.naturalHeight * scale));
    img.style.setProperty('position', 'absolute', 'important');
    img.style.setProperty('left', Math.round((w - width) / 2) + 'px', 'important');
    img.style.setProperty('top', Math.round((h - height) / 2) + 'px', 'important');
    img.style.setProperty('right', 'auto', 'important');
    img.style.setProperty('bottom', 'auto', 'important');
    img.style.setProperty('width', width + 'px', 'important');
    img.style.setProperty('height', height + 'px', 'important');
    img.style.setProperty('min-width', '0', 'important');
    img.style.setProperty('min-height', '0', 'important');
    img.style.setProperty('max-width', 'none', 'important');
    img.style.setProperty('max-height', 'none', 'important');
    img.style.setProperty('object-fit', 'fill', 'important');
}

var wbPdfFrameObserver = null;
function wbObservePdfFrames() {
    if (!window.ResizeObserver) return;
    if (!wbPdfFrameObserver) {
        wbPdfFrameObserver = new ResizeObserver(function (entries) {
            entries.forEach(function (entry) {
                var img = entry.target.querySelector('.pdf-page-img');
                if (img) wbFitPdfPage(img);
            });
        });
    }
    document.querySelectorAll('.pdf-page-frame').forEach(function (frame) {
        if (frame.__wbPdfObserved) return;
        frame.__wbPdfObserved = true;
        wbPdfFrameObserver.observe(frame);
    });
}

function wbRenderPdfs() {
    /* Rendered PNG pages are the universal PDF surface. Never point an
       <img> at the raw PDF URL: an image element cannot render PDF bytes. */
    document.querySelectorAll('.pdf-page-img').forEach(function (img) {
        if (img.__pdfEventsBound) return;
        img.__pdfEventsBound = true;

        function clearError() {
            var host = img.closest('.board-bg');
            var note = host && host.querySelector('.pdf-page-error');
            if (note) note.remove();
        }
        function showError() {
            var host = img.closest('.board-bg');
            if (!host) return;
            var note = host.querySelector('.pdf-page-error');
            if (!note) {
                note = document.createElement('div');
                note.className = 'pdf-page-error';
                note.setAttribute('role', 'status');
                note.textContent = 'بارگذاری صفحهٔ PDF انجام نشد؛ اتصال یا سرویس نمایش فایل را بررسی کنید.';
                host.appendChild(note);
            }
        }
        img.addEventListener('load', function () {
            clearError();
            wbFitPdfPage(img);
        });
        img.addEventListener('error', function () {
            if (!img.__pdfRetryCount) {
                img.__pdfRetryCount = 1;
                var src = img.getAttribute('src') || img.src;
                img.setAttribute('src', src + (src.indexOf('?') >= 0 ? '&' : '?') +
                    'retry=' + Date.now());
                return;
            }
            showError();
        });
        if (img.complete && img.naturalWidth) wbFitPdfPage(img);
        if (img.complete && !img.naturalWidth) {
            img.dispatchEvent(new Event('error'));
        }
    });
    wbObservePdfFrames();
}

function wbReloadBgForPage() {
    var bg = $('boardBg');
    if (!bg) return;
    var img = bg.querySelector('.pdf-page-img');
    if (img) {
        var bid = img.getAttribute('data-book');
        if (bid) {
            img.__pdfRetryCount = 0;
            var note = bg.querySelector('.pdf-page-error');
            if (note) note.remove();
            img.src = '/files/books/' + bid + '/page/' + wbPage;
        }
        return;
    }
    var ifr = bg.querySelector('iframe');
    if (!ifr) return;
    var src = (ifr.getAttribute('src') || '').split('#')[0];
    ifr.setAttribute('src', src + '#page=' + wbPage + '&view=Fit');
}

function wbScheduleViewPost() {
    if (!wbIsManager() || !wbViewReady) return;
    if (wbViewTimer) clearTimeout(wbViewTimer);
    wbViewTimer = setTimeout(wbPostView, 350);
}

function wbPostView() {
    if (!wbIsManager() || !wbHost) return;
    var width = wbHost.clientWidth, height = wbHost.clientHeight;
    if (!width || !height) return;
    var view = {space: WB_SPACE, s: wbZoom.s,
                txr: wbZoom.tx / width, tyr: wbZoom.ty / height,
                page: wbPage, ts: Date.now()};
    wbViewMine = view.ts;
    wbSend({t: 'view', view: view});
    fetch('/api/classes/' + CLASS_ID + '/whiteboard/view', {
        method: 'POST', credentials: 'same-origin',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({space: view.space, s: view.s, txr: view.txr, tyr: view.tyr, page: view.page}),
    }).then(function (resp) { return resp.ok ? resp.json() : null; }).then(function (d) {
        if (d && typeof d.view_version === 'number') wbViewVersion = d.view_version;
    }).catch(function () { });
}

function wbApplyView(view, version) {
    if (typeof version === 'number' && version > 0) wbViewVersion = version;
    // Older clients saved zoom against their own screen dimensions. Never
    // apply those device-specific transforms to the fixed shared canvas.
    if (!view || view.space !== WB_SPACE || !wbHost) return;
    if (view.ts && view.ts === wbViewMine) return;
    var width = wbHost.clientWidth, height = wbHost.clientHeight;
    if (!width || !height) return;
    wbZoom.s = Math.min(WB_ZOOM_MAX, Math.max(WB_ZOOM_MIN, parseFloat(view.s) || 1));
    wbZoom.tx = (parseFloat(view.txr) || 0) * width;
    wbZoom.ty = (parseFloat(view.tyr) || 0) * height;
    wbZoomClamp();
    wbApplyZoom();
    var pg = parseInt(view.page, 10) || 0;
    if (pg >= 1 && pg !== wbPage) {
        wbPage = pg;
        wbPageLabelUpdate();
        wbReloadBgForPage();
    }
}

function wbPageStep(d) {
    wbPage = Math.max(1, wbPage + d);
    if (wbBgPages) wbPage = Math.min(wbBgPages, wbPage);
    wbPageLabelUpdate();
    wbReloadBgForPage();
    wbPostView();
}

function wbZoomClamp() {
    var m = wbFitMetrics();
    if (!m) return;
    wbZoom.s = Math.min(WB_ZOOM_MAX, Math.max(WB_ZOOM_MIN, wbZoom.s || 1));
    var dw = WB_LOGICAL_W * m.fit * wbZoom.s;
    var dh = WB_LOGICAL_H * m.fit * wbZoom.s;
    // Pan is relative to the centered origin at this scale. Clamp it so
    // the board can reach each edge but cannot drift beyond the viewport.
    var baseX = (m.width - dw) / 2, baseY = (m.height - dh) / 2;
    wbZoom.tx = dw > m.width
        ? Math.min(-baseX, Math.max(baseX, wbZoom.tx)) : 0;
    wbZoom.ty = dh > m.height
        ? Math.min(-baseY, Math.max(baseY, wbZoom.ty)) : 0;
}

function wbZoomStep(factor, cx, cy) {
    var m = wbFitMetrics();
    if (!m) return;
    // Pointer coordinates are viewport-relative; convert them to boardWrap's
    // local coordinate space while keeping all scaling based on client size.
    var rect = wbHost.getBoundingClientRect();
    if (cx == null) { cx = rect.left + m.width / 2; cy = rect.top + m.height / 2; }
    var ns = Math.min(WB_ZOOM_MAX, Math.max(WB_ZOOM_MIN, wbZoom.s * factor));
    var ratio = ns / wbZoom.s;
    var px = cx - rect.left, py = cy - rect.top;
    var oldWidth = WB_LOGICAL_W * m.fit * wbZoom.s;
    var oldHeight = WB_LOGICAL_H * m.fit * wbZoom.s;
    var originX = (m.width - oldWidth) / 2 + wbZoom.tx;
    var originY = (m.height - oldHeight) / 2 + wbZoom.ty;
    var newW = WB_LOGICAL_W * m.fit * ns;
    var newH = WB_LOGICAL_H * m.fit * ns;
    var baseX = (m.width - newW) / 2;
    var baseY = (m.height - newH) / 2;
    // Preserve the exact board point beneath the zoom focal point.
    wbZoom.tx = px - (px - originX) * ratio - baseX;
    wbZoom.ty = py - (py - originY) * ratio - baseY;
    wbZoom.s = ns;
    wbZoomClamp();
    wbApplyZoom();
}

function wbZoomReset() {
    wbZoom = {s: 1, tx: 0, ty: 0};
    wbZoomClamp();
    wbApplyZoom();
}

var wbLastErase = 0;

function wbSegDist(px, py, a, b) {
    var dx = b[0] - a[0], dy = b[1] - a[1];
    var len2 = dx * dx + dy * dy;
    var t = len2 ? Math.max(0, Math.min(1, ((px - a[0]) * dx + (py - a[1]) * dy) / len2)) : 0;
    return Math.hypot(px - (a[0] + t * dx), py - (a[1] + t * dy));
}

function wbStrokeHit(s, x, y, radius) {
    if (!s.points || !s.points.length) return false;
    var pts = s.points.map(function (p) {
        return [p[0] / 1000 * wbCanvas.width, p[1] / 1000 * wbCanvas.height];
    });
    var pad = radius + ((s.width || 3) / 2);
    if (pts.length === 1) return Math.hypot(pts[0][0] - x, pts[0][1] - y) <= pad;
    for (var i = 0; i < pts.length - 1; i++) {
        if (wbSegDist(x, y, pts[i], pts[i + 1]) <= pad) return true;
    }
    return false;
}

function wbEraseAt(e) {
    var now = Date.now();
    if (now - wbLastErase < 40) return;
    wbLastErase = now;
    var rect = wbCanvas.getBoundingClientRect();
    if (!rect.width) return;
    var px = (e.clientX - rect.left) * (wbCanvas.width / rect.width);
    var py = (e.clientY - rect.top) * (wbCanvas.height / rect.height);
    var width = parseInt(($('brushSize') || {}).value || '4', 10);
    var radius = Math.max(18, width * 3 + 10);
    var hitIds = [], hitSeqs = [];
    wbStrokes = wbStrokes.filter(function (s) {
        if (wbStrokeHit(s, px, py, radius)) {
            if (s.id) { hitIds.push(s.id); wbDead[s.id] = true; }
            if (s.seq) hitSeqs.push(s.seq);
            return false;
        }
        return true;
    });
    if (hitIds.length || hitSeqs.length) {
        wbSend({t: 'erase', ids: hitIds, seqs: hitSeqs});
        fetch('/api/classes/' + CLASS_ID + '/whiteboard/erase', {
            method: 'POST', credentials: 'same-origin',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({seqs: hitSeqs, uids: hitIds}),
        }).catch(function () { });
        wbRender();
    }
}

function wbInit() {
    wbCanvas = $('boardCanvas');
    wbHost = $('boardWrap');
    if (!wbCanvas || !wbHost) return;
    wbCtx = wbCanvas.getContext('2d');
    var canDraw = wbHost.getAttribute('data-can-draw') === '1';
    // Initialize the same 1600x900 logical board before wiring pointer input.
    wbRender();

    if (canDraw) {
        var penBtn = $('wbToolPen'), eraseBtn = $('wbToolErase'),
            laserBtn = $('wbToolLaser'), handBtn = $('wbToolHand');
        if (penBtn && !penBtn.querySelector('svg')) penBtn.insertAdjacentHTML('afterbegin', icon('pen', 19));
        if (eraseBtn && !eraseBtn.querySelector('svg')) eraseBtn.insertAdjacentHTML('afterbegin', icon('eraser', 19));
        if (laserBtn && !laserBtn.querySelector('svg')) laserBtn.insertAdjacentHTML('afterbegin', icon('laser', 19));
        if (handBtn && !handBtn.querySelector('svg')) handBtn.insertAdjacentHTML('afterbegin', icon('mouse', 19));
        var zi = $('wbZoomIn'), zo = $('wbZoomOut'), zr = $('wbZoomReset'), cbIcon = $('clearBoard');
        if (zi && !zi.querySelector('svg')) zi.insertAdjacentHTML('afterbegin', icon('plus', 18));
        if (zo && !zo.querySelector('svg')) zo.insertAdjacentHTML('afterbegin', icon('minus', 18));
        if (zr && !zr.querySelector('svg')) zr.insertAdjacentHTML('afterbegin', icon('frame', 18));
        if (cbIcon && !cbIcon.querySelector('svg')) cbIcon.insertAdjacentHTML('afterbegin', icon('trash', 18));

        function wbToolCursor(t) {
            return t === 'laser' ? 'none' : (t === 'erase' ? 'cell' : (t === 'hand' ? 'grab' : 'crosshair'));
        }
        function setTool(t) {
            wbTool = t;
            [[handBtn, 'hand'], [penBtn, 'pen'], [eraseBtn, 'erase'], [laserBtn, 'laser']].forEach(function (pair) {
                if (!pair[0]) return;
                var active = t === pair[1];
                pair[0].classList.toggle('active', active);
                pair[0].setAttribute('aria-pressed', active ? 'true' : 'false');
            });
            wbCanvas.style.pointerEvents = 'auto';
            wbCanvas.style.cursor = wbToolCursor(t);
        }
        if (handBtn) handBtn.addEventListener('click', function () { setTool('hand'); });
        if (penBtn) penBtn.addEventListener('click', function () { setTool('pen'); });
        if (eraseBtn) eraseBtn.addEventListener('click', function () { setTool('erase'); });
        if (laserBtn) laserBtn.addEventListener('click', function () { setTool('laser'); });
        if (zi) zi.addEventListener('click', function () { wbZoomStep(1.25); });
        if (zo) zo.addEventListener('click', function () { wbZoomStep(1 / 1.25); });
        if (zr) zr.addEventListener('click', function () { wbZoomReset(); });
        var pgPrev = $('wbPagePrev'), pgNext = $('wbPageNext');
        if (pgPrev) pgPrev.addEventListener('click', function () { wbPageStep(-1); });
        if (pgNext) pgNext.addEventListener('click', function () { wbPageStep(1); });
        wbPageLabelUpdate();
        setTool('pen');
        wbApplyZoom();
        wbRenderPdfs();

        var ptrs = {}, pinch = null;

        var panDrag = null, spaceDown = false;
        document.addEventListener('keydown', function (e) {
            var tag = ((e.target || {}).tagName || '').toUpperCase();
            if (/INPUT|TEXTAREA|SELECT/.test(tag) || e.ctrlKey || e.metaKey || e.altKey) return;
            if (e.code === 'Space') { spaceDown = true; return; }
            var key = (e.key || '').toLowerCase();
            if (key === 'h') setTool('hand');
            else if (key === 'p') setTool('pen');
            else if (key === 'e') setTool('erase');
            else if (key === 'l') setTool('laser');
        });
        document.addEventListener('keyup', function (e) { if (e.code === 'Space') spaceDown = false; });

        wbCanvas.addEventListener('pointerdown', function (e) {
            if (e.pointerType === 'touch') e.preventDefault();
            try { wbCanvas.setPointerCapture(e.pointerId); } catch (err) { }
            if ((e.pointerType === 'mouse' && e.button === 1) || spaceDown ||
                (wbTool === 'hand' && e.pointerType === 'mouse')) {
                panDrag = {id: e.pointerId, x: e.clientX, y: e.clientY};
                wbCanvas.style.cursor = 'grabbing';
                e.preventDefault();
                return;
            }
            ptrs[e.pointerId] = {x: e.clientX, y: e.clientY};
            var ids = Object.keys(ptrs);
            if (ids.length === 2) {
                if (wbDrawing) { wbSend({t: 'cancel', id: wbDrawing.id}); wbDrawing = null; }
                wbLaserCur = null;
                var a = ptrs[ids[0]], b = ptrs[ids[1]];
                pinch = {d: Math.hypot(a.x - b.x, a.y - b.y), cx: (a.x + b.x) / 2, cy: (a.y + b.y) / 2};
                panDrag = null;
                wbRender();
                return;
            }
            if (ids.length > 1) return;
            // A first touch can pan in hand mode; a second touch switches
            // the same pointers to the shared pinch-and-pan gesture below.
            if (wbTool === 'hand') {
                panDrag = {id: e.pointerId, x: e.clientX, y: e.clientY};
                wbCanvas.style.cursor = 'grabbing';
                return;
            }
            var p = wbPos(e);
            if (wbTool === 'laser') {
                wbLaserCur = wbLaserAddLocal(wbUid(), [p[0], p[1]]);
                wbLaserShow(p); wbLaserSend(p); wbLaserRender();
                return;
            }
            if (wbTool === 'erase') { wbEraseAt(e); return; }
            if (wbTool !== 'pen') return;
            var width = parseInt(($('brushSize') || {}).value || '4', 10);
            wbDrawing = {id: wbUid(),
                         color: (($('brushColor') || {}).value || '#facc15'),
                         width: width,
                         erase: 0,
                         points: [p], _sent: 0, _lastPart: 0};
            wbRender();
        });

        wbCanvas.addEventListener('pointermove', function (e) {
            if (e.pointerType === 'touch') e.preventDefault();
            if (panDrag && e.pointerId === panDrag.id) {
                // Keep the pointer map current so a second touch can take over
                // without a jump when it starts a pinch gesture.
                if (ptrs[e.pointerId]) ptrs[e.pointerId] = {x: e.clientX, y: e.clientY};
                wbZoom.tx += e.clientX - panDrag.x;
                wbZoom.ty += e.clientY - panDrag.y;
                panDrag.x = e.clientX; panDrag.y = e.clientY;
                wbZoomClamp(); wbApplyZoom();
                return;
            }
            if (ptrs[e.pointerId]) ptrs[e.pointerId] = {x: e.clientX, y: e.clientY};
            var ids = Object.keys(ptrs);
            if (pinch && ids.length >= 2) {
                var a = ptrs[ids[0]], b = ptrs[ids[1]];
                var d = Math.hypot(a.x - b.x, a.y - b.y);
                var cx = (a.x + b.x) / 2, cy = (a.y + b.y) / 2;
                if (pinch.d > 0 && d > 0) wbZoomStep(d / pinch.d, pinch.cx, pinch.cy);
                wbZoom.tx += cx - pinch.cx;
                wbZoom.ty += cy - pinch.cy;
                wbZoomClamp();
                wbApplyZoom();
                pinch = {d: d, cx: cx, cy: cy};
                return;
            }
            if (wbTool === 'laser') {
                var lp = wbPos(e);
                wbLaserShow(lp);
                if ((e.buttons || e.pointerType === 'touch' || e.pointerType === 'pen') && wbLaserCur) {
                    wbLaserAddLocal(wbLaserCur.id, lp);
                    wbLaserSend(lp);
                    wbLaserRender();
                }
                return;
            }
            if (wbTool === 'erase') {
                if (e.buttons || e.pointerType === 'touch' || e.pointerType === 'pen') wbEraseAt(e);
                return;
            }
            if (!wbDrawing) return;
            var evts = (e.getCoalescedEvents ? e.getCoalescedEvents() : [e]);
            var changed = false;
            for (var ei = 0; ei < evts.length; ei++) {
                var pp = wbPos(evts[ei]);
                var last = wbDrawing.points[wbDrawing.points.length - 1];
                if (last && last[0] === pp[0] && last[1] === pp[1]) continue;
                wbDrawing.points.push(pp);
                if (wbDrawing.points.length > 900) wbDrawing.points.shift();
                changed = true;
            }
            if (!changed) return;
            wbRender();
            var now = Date.now();
            if (joined && now - wbDrawing._lastPart >= 33) {
                var pts = wbDrawing.points.slice(wbDrawing._sent);
                if (pts.length) {
                    wbSend({t: 'part', id: wbDrawing.id, color: wbDrawing.color,
                            width: wbDrawing.width, erase: wbDrawing.erase, pts: pts});
                    wbDrawing._sent = wbDrawing.points.length;
                    wbDrawing._lastPart = now;
                }
            }
        });

        function wbPointerEnd(e) {
            if (panDrag && e.pointerId === panDrag.id) {
                panDrag = null;
                wbCanvas.style.cursor = wbToolCursor(wbTool);
            }
            wbLaserCur = null;
            delete ptrs[e.pointerId];
            if (Object.keys(ptrs).length < 2) pinch = null;
            if (!wbDrawing) { wbRender(); return; }
            if (wbDrawing.points.length < 2) {
                wbDrawing = null;
                wbRender();
                return;
            }
            var done = wbDrawing;
            wbDrawing = null;
            var fin = {id: done.id, color: done.color, width: done.width,
                       erase: done.erase || 0, points: done.points.slice()};
            if (joined) {
                wbStrokes.push(fin);
                var fp = wbFingerprint(fin);
                if (fp) wbFp[fp] = true;
                wbSend({t: 'stroke', id: fin.id, color: fin.color,
                        width: fin.width, erase: fin.erase, points: fin.points});
                wbPersist(fin).then(function (res) {
                    if (res && res.seq) { fin.seq = res.seq; if (res.seq > wbLastSeq) wbLastSeq = res.seq; }
                });
            } else {
                wbPersist(fin).then(function (res) {
                    if (res && res.seq) {
                        fin.seq = res.seq;
                        wbStrokes.push(fin);
                        var fp2 = wbFingerprint(fin);
                        if (fp2) wbFp[fp2] = true;
                        if (res.seq > wbLastSeq) wbLastSeq = res.seq;
                    }
                    wbRender();
                });
            }
            wbRender();
        }
        wbCanvas.addEventListener('pointerup', wbPointerEnd);
        wbCanvas.addEventListener('pointercancel', wbPointerEnd);

        wbCanvas.addEventListener('wheel', function (e) {
            if (!e.ctrlKey) return;
            e.preventDefault();
            wbZoomStep(e.deltaY < 0 ? 1.12 : 1 / 1.12, e.clientX, e.clientY);
        }, {passive: false});
        wbCanvas.addEventListener('dblclick', function () { wbZoomReset(); });

        var fsBtn = $('wbFullscreen');
        if (fsBtn) fsBtn.addEventListener('click', function () {
            var sec = document.querySelector('.board-section') || wbHost;
            if (document.fullscreenElement) { document.exitFullscreen(); }
            else if (sec && sec.requestFullscreen) { sec.requestFullscreen().catch(function () { }); }
        });
        document.addEventListener('fullscreenchange', function () {
            setTimeout(function () { wbRender(); wbRenderPdfs(); }, 80);
        });
        var clearBtn = $('clearBoard');
        if (clearBtn) {
            clearBtn.addEventListener('click', function () {
                if (!window.confirm('همه نوشته‌های تخته پاک شود؟')) return;
                fetch('/api/classes/' + CLASS_ID + '/whiteboard/clear',
                      {method: 'POST', credentials: 'same-origin'})
                    .then(function () {
                        wbClearLocal();
                        wbSend({t: 'clear'});
                    });
            });
        }

        var bgBtn = $('setBackground');
        var bgSel = $('backgroundBook');
        if (bgBtn && bgSel) {
            bgBtn.addEventListener('click', function () {
                fetch('/api/classes/' + CLASS_ID + '/whiteboard/background', {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({book_id: bgSel.value || null}),
                }).then(function () {
                    wbBgVersion = -1;
                    return wbLoadSnapshot();
                }).then(function () { wbSend({t: 'bg'}); });
            });
        }

        var pfBtn = $('presentFileBtn'), pfPanel = $('boardFilesPanel');
        var pfBackdrop = $('boardFilesBackdrop'), pfClose = $('boardFilesClose');
        function pfSet(open) {
            if (!pfPanel) return;
            pfPanel.hidden = !open;
            if (pfBackdrop) pfBackdrop.hidden = !open;
            if (pfBtn) pfBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
        }
        if (pfBtn && pfPanel) {
            pfBtn.addEventListener('click', function () { pfSet(!!pfPanel.hidden); });
        }
        if (pfBackdrop) pfBackdrop.addEventListener('click', function () { pfSet(false); });
        if (pfClose) pfClose.addEventListener('click', function () { pfSet(false); });

        var bvPlay = $('bvPlay'), bvSeek = $('bvSeek'), bvStop = $('bvStop');
        if (bvPlay) bvPlay.addEventListener('click', function () {
            var v = bvTarget(); if (!v) return;
            if (v.paused) { v.play().catch(function () { }); } else v.pause();
            setTimeout(bvSync, 30);
        });
        if (bvSeek) bvSeek.addEventListener('input', function () {
            var v = bvTarget(); if (!v || !v.duration) return;
            v.currentTime = v.duration * (parseInt(bvSeek.value || '0', 10) / 1000);
            bvSync();
        });
        if (bvStop) bvStop.addEventListener('click', function () {
            if (presentVideoEl) stopPresentVideo();
            else { var v = bvTarget(); if (v) v.pause(); }
        });

        var delFileBtn = $('deleteBoardFileBtn');
        if (delFileBtn && bgSel) delFileBtn.addEventListener('click', function () {
            var bid = bgSel.value;
            if (!bid) { window.alert('ابتدا فایلی را از فهرست انتخاب کنید'); return; }
            if (!window.confirm('فایل انتخاب‌شده از روی سرور حذف شود؟')) return;
            fetch('/api/classes/' + CLASS_ID + '/books/' + bid + '/delete', {
                method: 'POST', credentials: 'same-origin',
            }).then(function (r) { return r.json(); }).then(function (d) {
                if (!d || !d.ok) { window.alert('حذف فایل انجام نشد'); return; }
                var opt = bgSel.querySelector('option[value="' + bid + '"]');
                if (opt) opt.remove();
                bgSel.value = '';
                wbBgVersion = -1;
                wbLoadSnapshot().then(function () { wbSend({t: 'bg'}); });
            }).catch(function () { window.alert('خطا در حذف فایل'); });
        });

        var upInput = $('boardUpload'), upBtn = $('boardUploadBtn');
        function uploadBoardFile(file) {
            upBtn.disabled = true;
            var fd = new FormData();
            fd.append('file', file);
            fetch('/api/classes/' + CLASS_ID + '/whiteboard/upload', {
                method: 'POST', credentials: 'same-origin', body: fd,
            }).then(function (r) { return r.json(); }).then(function (d) {
                upBtn.disabled = false;
                if (!d || !d.ok) { window.alert('بارگذاری فایل انجام نشد'); return; }
                if (bgSel) {
                    var opt = document.createElement('option');
                    opt.value = d.book_id;
                    opt.textContent = d.title;
                    bgSel.appendChild(opt);
                    bgSel.value = d.book_id;
                }
                wbBgVersion = -1;
                wbLoadSnapshot().then(function () { wbSend({t: 'bg'}); });
            }).catch(function () {
                upBtn.disabled = false;
                window.alert('خطا در بارگذاری فایل');
            });
        }
        if (upInput && upBtn) {
            upBtn.addEventListener('click', function () {
                var file = upInput.files && upInput.files[0];
                if (!file) { window.alert('ابتدا یک فایل (تصویر، PDF یا ویدیو) انتخاب کنید'); return; }
                var isVideo = (file.type || '').indexOf('video/') === 0 ||
                    /\.(mp4|webm|mov|mkv)$/i.test(file.name || '');
                if (isVideo) {
                    presentVideoFile(file).then(function (ok) {
                        if (!ok) uploadBoardFile(file);  // unsupported browser: server upload fallback
                    });
                    return;
                }
                uploadBoardFile(file);
            });
        }
    } else {
        // Read-only users may navigate the board locally, but never create strokes.
        wbCanvas.style.pointerEvents = 'auto';
        wbCanvas.style.touchAction = 'none';
        var viewPointers = Object.create(null), viewPinch = null, viewDrag = null;
        var viewZoomIn = $('wbZoomIn'), viewZoomOut = $('wbZoomOut'), viewZoomReset = $('wbZoomReset');
        if (viewZoomIn) viewZoomIn.addEventListener('click', function () { wbZoomStep(1.25); });
        if (viewZoomOut) viewZoomOut.addEventListener('click', function () { wbZoomStep(1 / 1.25); });
        if (viewZoomReset) viewZoomReset.addEventListener('click', function () { wbZoomReset(); });

        wbCanvas.addEventListener('pointerdown', function (e) {
            if (e.pointerType === 'touch') e.preventDefault();
            try { wbCanvas.setPointerCapture(e.pointerId); } catch (err) { }
            viewPointers[e.pointerId] = {x: e.clientX, y: e.clientY};
            var ids = Object.keys(viewPointers);
            if (ids.length >= 2) {
                var p1 = viewPointers[ids[0]], p2 = viewPointers[ids[1]];
                viewPinch = {d: Math.hypot(p1.x - p2.x, p1.y - p2.y),
                             cx: (p1.x + p2.x) / 2, cy: (p1.y + p2.y) / 2};
                viewDrag = null;
            } else {
                viewDrag = {id: e.pointerId, x: e.clientX, y: e.clientY};
            }
        }, {passive: false});

        wbCanvas.addEventListener('pointermove', function (e) {
            if (!viewPointers[e.pointerId]) return;
            if (e.pointerType === 'touch') e.preventDefault();
            viewPointers[e.pointerId] = {x: e.clientX, y: e.clientY};
            var ids = Object.keys(viewPointers);
            if (viewPinch && ids.length >= 2) {
                var p1 = viewPointers[ids[0]], p2 = viewPointers[ids[1]];
                var distance = Math.hypot(p1.x - p2.x, p1.y - p2.y);
                var centerX = (p1.x + p2.x) / 2, centerY = (p1.y + p2.y) / 2;
                if (viewPinch.d > 0 && distance > 0) {
                    // Zoom around the previous midpoint, then translate it
                    // to the new midpoint so content stays under both fingers.
                    wbZoomStep(distance / viewPinch.d, viewPinch.cx, viewPinch.cy);
                }
                wbZoom.tx += centerX - viewPinch.cx;
                wbZoom.ty += centerY - viewPinch.cy;
                wbZoomClamp();
                wbApplyZoom();
                viewPinch = {d: distance, cx: centerX, cy: centerY};
                return;
            }
            if (viewDrag && viewDrag.id === e.pointerId && wbZoom.s > 1.005) {
                wbZoom.tx += e.clientX - viewDrag.x;
                wbZoom.ty += e.clientY - viewDrag.y;
                viewDrag.x = e.clientX;
                viewDrag.y = e.clientY;
                wbZoomClamp();
                wbApplyZoom();
            }
        }, {passive: false});

        function wbViewerPointerEnd(e) {
            delete viewPointers[e.pointerId];
            if (viewDrag && viewDrag.id === e.pointerId) viewDrag = null;
            if (Object.keys(viewPointers).length < 2) viewPinch = null;
        }
        wbCanvas.addEventListener('pointerup', wbViewerPointerEnd);
        wbCanvas.addEventListener('pointercancel', wbViewerPointerEnd);
    }

    window.addEventListener('resize', function () {
        wbRender();
        wbRenderPdfs();
        document.querySelectorAll('.pdf-page-img').forEach(wbFitPdfPage);
    });
    window.addEventListener('orientationchange', function () {
        setTimeout(function () {
            wbRender();
            wbRenderPdfs();
            document.querySelectorAll('.pdf-page-img').forEach(wbFitPdfPage);
        }, 80);
    });
    document.addEventListener('visibilitychange', function () {
        if (!document.hidden && !joined) wbReconcile();
    });

    wbLoadSnapshot();
    // Fallback polling runs only while the Galene channel is down;
    // once joined, the 30s reconcile keeps us honest.
    setInterval(function () {
        if (!joined) wbReconcile();
    }, 10000);
}


/* ------------------------------------------------------------------ */
/* all-source recording compositor bridge                              */
/* ------------------------------------------------------------------ */

var classRecordingController = null;

function getClassRecordingController() {
    if (classRecordingController) return classRecordingController;
    if (typeof BaciClassRecording === 'undefined') return null;
    try {
        classRecordingController = BaciClassRecording.create({
            sc: function () { return sc; },
            joined: function () { return joined; },
            canRecord: function () { return canRecord; },
            manager: wbIsManager,
            username: function () { return USERNAME; },
            fullName: fullNameFor,
            tiles: function () { return tiles; },
            myCamera: function () { return myCamera; },
            myScreen: function () { return myScreen; },
            whiteboard: function () {
                return {
                    canvas: wbCanvas,
                    background: $('boardBg'),
                    videoLayer: $('boardVideoLayer'),
                    laserCanvas: $('wbLaserCanvas'),
                    laser: $('wbLaser'),
                    presentVideo: presentVideoEl,
                    remoteMirror: remoteMirrorEl,
                };
            },
            error: addSystem,
            upstreamFailed: function (message) {
                if (recording) failClassCompositeStart(message);
            },
        });
    } catch (e) {
        console.error('Could not initialize class recording compositor', e);
        classRecordingController = null;
    }
    return classRecordingController;
}

function startClassRecording() {
    if (!joined || !sc || !canRecord || !wbIsManager()) return Promise.resolve(false);
    classRecordingSuppressed = false;
    var controller = getClassRecordingController();
    if (!controller) {
        failClassCompositeStart('ماژول ضبط یکپارچه در این مرورگر بارگذاری نشد.');
        return Promise.resolve(false);
    }
    function startFailed(e) {
        console.error('Could not start class composite recording', e);
        if (recording || (recordingPending && recordingPending.want)) {
            failClassCompositeStart('شروع ضبط یکپارچه ناموفق بود؛ ضبط متوقف شد.');
        }
        return false;
    }
    try {
        return Promise.resolve(controller.start()).then(function (ok) {
            if (!ok && (recording || (recordingPending && recordingPending.want))) {
                failClassCompositeStart(
                    'مرورگر نتوانست استریم یکپارچهٔ کلاس را بسازد؛ ضبط متوقف شد.');
            }
            return ok;
        }).catch(startFailed);
    } catch (e) {
        return Promise.resolve(startFailed(e));
    }
}

function stopClassRecording(options) {
    if (classRecordingController) classRecordingController.stop(options || {});
}

function noteRecordingMediaChanged() {
    if (classRecordingController) classRecordingController.mediaChanged();
}

function refreshRecordingSourcesPanel() {
    if (classRecordingController) classRecordingController.refreshPanel();
}

function openRecordingSourcesPanel() {
    var controller = getClassRecordingController();
    if (controller) controller.openPanel();
    else addSystem('پنل منابع ضبط در این مرورگر در دسترس نیست.');
}

function failClassCompositeStart(message) {
    classRecordingSuppressed = true;
    var serverMayBeRecording = recordActionSent;
    // Do not leave a server-side raw recording running when this browser
    // could not produce the required all-source master and it owns the
    // record request.  A RECORDING user event alone is not ownership: another
    // manager may have started that recording, and must not be unrecorded.
    if (recordingPending && recordingPending.want) clearRecordingPending();
    recording = false;
    if (serverMayBeRecording && sc) {
        try { sc.groupAction('unrecord'); } catch (e) { }
    } else {
        recordActionSent = false;
    }
    stopClassRecording();
    addSystem(message);
    refreshControlStates();
}

/* ------------------------------------------------------------------ */
/* wiring + start                                                      */
/* ------------------------------------------------------------------ */

/* Stage-head burger (mobile classroom): opens the nav modal. */
(function () {
    var m = $('navModal');
    function openM() { if (m) m.hidden = false; }
    function closeM() { if (m) m.hidden = true; }
    var b = $('stageBurger');
    if (b) b.addEventListener('click', function (e) {
        e.stopPropagation();
        if (m) { if (m.hidden) openM(); else closeM(); }
    });
    var cx = $('navModalClose');
    if (cx) cx.addEventListener('click', closeM);
    if (m) m.addEventListener('click', function (e) { if (e.target === m) closeM(); });
    document.addEventListener('keydown', function (e) { if (e.key === 'Escape') closeM(); });
    document.querySelectorAll('.acc-switch[data-acc-key]').forEach(function (sw) {
        sw.addEventListener('change', function () {
            setGlobalAccess(sw.getAttribute('data-acc-key'), sw.checked ? 1 : 0);
        });
    });
})();

elCamera.addEventListener('click', function () { toggleCamera(); });
elMic.addEventListener('click', function () { toggleMic(); });
if (elScreen) elScreen.addEventListener('click', function () { toggleScreen(); });
elRaise.addEventListener('click', toggleRaise);
if (elRecord) elRecord.addEventListener('click', toggleRecord);
var elRecordingSources = $('btnRecordingSources');
if (elRecordingSources) elRecordingSources.addEventListener('click', openRecordingSourcesPanel);

$('chatSend').innerHTML = icon('send', 20);
[['btnCamera', 'دوربین'], ['btnMic', 'میکروفون'], ['btnScreen', 'اشتراک صفحه'],
 ['btnRecord', 'ضبط'], ['btnRaise', 'دست بلند']].forEach(function (pair) {
    var b = $(pair[0]);
    if (b) b.setAttribute('data-label', pair[1]);
});
var leaveBtnEl = $('btnLeave');
if (leaveBtnEl) leaveBtnEl.innerHTML = icon('leave', 20);
var tabBpEl = $('tabBtnParticipants'), tabBcEl = $('tabBtnChat');
if (tabBpEl) {
    tabBpEl.insertAdjacentHTML('afterbegin', icon('users', 17));
    tabBpEl.addEventListener('click', function () { switchTab('participants'); });
}
if (tabBcEl) {
    tabBcEl.insertAdjacentHTML('afterbegin', icon('chat', 17));
    tabBcEl.addEventListener('click', function () { switchTab('chat'); });
}
$('chatSend').addEventListener('click', sendChat);
elChatInput.addEventListener('keydown', function (e) {
    if (e.key === 'Enter') {
        e.preventDefault();
        sendChat();
    }
});
$('chatDestClear').addEventListener('click', function () { setPrivateDest('', ''); });

elFileInput.addEventListener('change', function () {
    var file = elFileInput.files && elFileInput.files[0];
    if (file && sc && joined && pendingFileDest) {
        try {
            sc.sendFile(pendingFileDest, file);
        } catch (e) {
            addSystem('ارسال فایل ممکن نشد.');
        }
    }
    pendingFileDest = '';
});

var btnReconnect = $('btnReconnect');
if (btnReconnect) {
    btnReconnect.addEventListener('click', function () {
        intentionalClose = false;
        reconnectAttempts = 0;
        cleanupConnection();
        connectOnce().catch(function (e) {
            console.error(e);
            scheduleReconnect();
        });
    });
}

var btnLeave = $('btnLeave');
function leaveRoomNow() {
    intentionalClose = true;
    resumeRecordingOnJoin = false;
    restoreCameraOnJoin = false;
    restoreCameraAudioOnly = false;
    cleanupLocalStreams();
    if (sc) {
        try { sc.leave(GROUP); } catch (e) { }
        try { sc.close(); } catch (e) { }
    }
}
if (btnLeave) {
    btnLeave.addEventListener('click', function (e) {
        if (btnLeave.getAttribute('data-manage') === '1') {
            e.preventDefault();
            var modal = $('leaveModal');
            if (modal) modal.hidden = false;
            return;
        }
        leaveRoomNow();
        location.href = '/dashboard';
    });
}
var stageLeaveBtn = $('stageLeaveBtn');
if (stageLeaveBtn) {
    stageLeaveBtn.addEventListener('click', function (e) {
        e.preventDefault();
        leaveRoomNow();
        location.href = '/dashboard';
    });
}
var leaveSelfBtn = $('leaveSelfBtn'), leaveAllBtn = $('leaveAllBtn'), leaveCancelBtn = $('leaveCancelBtn');
if (leaveSelfBtn) leaveSelfBtn.addEventListener('click', function () {
    leaveRoomNow();
    location.href = '/classes/' + CLASS_ID;
});
if (leaveAllBtn) leaveAllBtn.addEventListener('click', function () {
    this.disabled = true;
    fetch('/api/classes/' + CLASS_ID + '/end', {method: 'POST', credentials: 'same-origin'})
        .then(function () { leaveRoomNow(); location.href = '/classes/' + CLASS_ID; })
        .catch(function () { leaveRoomNow(); location.href = '/classes/' + CLASS_ID; });
});
if (leaveCancelBtn) leaveCancelBtn.addEventListener('click', function () {
    var m = $('leaveModal');
    if (m) m.hidden = true;
});
var periodSel = $('periodSelect'), startPeriodBtn = $('btnStartPeriod'), endClassBtn = $('btnEndClass');
function startPeriod(p) {
    fetch('/api/classes/' + CLASS_ID + '/activate', {method: 'POST', credentials: 'same-origin',
        headers: {'Content-Type': 'application/json'}, body: JSON.stringify({period: p || 0})})
        .then(function () { location.reload(); })
        .catch(function () { location.reload(); });
}
if (periodSel) periodSel.addEventListener('change', function () {
    startPeriod(parseInt(periodSel.value, 10) || 0);
});
if (startPeriodBtn) startPeriodBtn.addEventListener('click', function () {
    startPeriod(periodSel ? (parseInt(periodSel.value, 10) || 0) : 0);
});
if (endClassBtn) endClassBtn.addEventListener('click', function () {
    if (!window.confirm('کلاس برای همه دانش‌آموزان همین حالا تمام شود؟')) return;
    this.disabled = true;
    fetch('/api/classes/' + CLASS_ID + '/end', {method: 'POST', credentials: 'same-origin'})
        .then(function () { location.href = '/classes/' + CLASS_ID; })
        .catch(function () { location.href = '/classes/' + CLASS_ID; });
});

window.addEventListener('beforeunload', function () {
    cleanupLocalStreams();
    if (sc) { try { sc.close(); } catch (e) { } }
});

wbInit();
refreshControlStates();
connectOnce().catch(function (e) {
    console.error(e);
    showError('اتصال به سرور کلاس ممکن نشد. از در دسترس بودن اینترنت و «سرور کلاس آنلاین» مطمئن شوید، سپس «تلاش دوباره» را بزنید.');
    scheduleReconnect();
});

})();
