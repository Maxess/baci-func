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
var raised = false;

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
    var m = presenceMap[username];
    return (m && m.name) ? m.name : (username || '');
}

var classEjected = false;
document.addEventListener('portal-presence', function (e) {
    var d = (e && e.detail) || {};
    (d.members || []).forEach(function (m) {
        presenceMap[m.username] = m;
        var tile = document.querySelector('.tile[data-username="' + m.username + '"] .tile-speaker');
        if (tile) tile.textContent = m.name || m.username;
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

/* session timer (starts at first successful join) */
var sessionStart = null;
var sessionTimerIv = null;

function startSessionTimer() {
    if (sessionStart) return;
    sessionStart = Date.now();
    var el = $('sessionTimer');
    if (el) el.hidden = false;
    var tick = function () {
        if (!el) return;
        var s = Math.floor((Date.now() - sessionStart) / 1000);
        var hh = String(Math.floor(s / 3600)).padStart(2, '0');
        var mm = String(Math.floor((s % 3600) / 60)).padStart(2, '0');
        var ss = String(s % 60).padStart(2, '0');
        el.textContent = hh === '00' ? (mm + ':' + ss) : (hh + ':' + mm + ':' + ss);
    };
    tick();
    sessionTimerIv = setInterval(tick, 1000);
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
    lab.textContent = label;
    tile.appendChild(lab);

    var spk = document.createElement('span');
    spk.className = 'tile-speaker';
    spk.textContent = fullNameFor(label);
    tile.appendChild(spk);
    tile.setAttribute('data-username', label);

    elGrid.appendChild(tile);
    var entry = {tile: tile, video: v, label: lab, speaker: spk};
    tiles[key] = entry;
    return entry;
}

function removeTile(key) {
    var t = tiles[key];
    if (!t) return;
    try { t.video.srcObject = null; } catch (e) { }
    t.tile.remove();
    delete tiles[key];
}

function attach(entry, stream) {
    if (!stream) return;
    if (entry.video.srcObject !== stream) entry.video.srcObject = stream;
    var p = entry.video.play();
    if (p && p.catch) p.catch(function () { });
    var audioOnly = stream.getVideoTracks().length === 0;
    entry.tile.classList.toggle('audio-only', audioOnly);
    if (entry._src !== stream) {
        entry._src = stream;
        watchSpeaking(entry, stream);
    }
}

/* ------------------------------------------------------------------ */
/* connection lifecycle                                                */
/* ------------------------------------------------------------------ */

function cleanupLocalStreams() {
    [myCamera, myScreen].forEach(function (s) {
        if (!s) return;
        try { s.stream.getTracks().forEach(function (t) { t.stop(); }); } catch (e) { }
        try { s.close(); } catch (e) { }
    });
    myCamera = null;
    myScreen = null;
    removeTile('up:camera');
    removeTile('up:screenshare');
}

function cleanupConnection() {
    if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; }
    var old = sc;
    sc = null;                     // stale onclose handlers check identity
    joined = false;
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
        if (kind === 'delete') {
            delete joinTimes[id];
        } else if (!joinTimes[id]) {
            joinTimes[id] = Date.now();
        }
        renderParticipants();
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
    conn.onclose = function () {
        if (sc !== conn) return;   // stale connection, ignore
        joined = false;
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
        startSessionTimer();
        hideError();
        setStatus('متصل هستید', 'on');
        try { conn.request({'': ['audio', 'video']}); } catch (e) { }
        if (status && status.locked) {
            addSystem('این کلاس قفل است؛ در حال حاضر فقط می‌توانید ببینید و بشنوید.');
        }
        if (elRecord) {
            var canRecord = (perms || []).indexOf('record') >= 0;
            elRecord.hidden = !canRecord;
        }
        renderParticipants();
        refreshControlStates();
        wbOnJoined();
        break;
    case 'fail': {
        joined = false;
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
        joined = false;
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
        who: username || '—',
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
    }
    refreshControlStates();
    if (!mgr) {
        if (elCamera && !ACC.camera && !myCamera) elCamera.disabled = true;
        if (elMic && !ACC.mic && !(myCamera && myCamera.stream.getAudioTracks().length)) elMic.disabled = true;
        if (elRaise && !ACC.raise && !raised) elRaise.disabled = true;
    }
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
    case 'warning':
    case 'info':
        if (message) addSystem(String(message));
        break;
    case 'wb':
        wbHandle(message, privileged, sourceId);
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

    var ids = Object.keys(sc.users);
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

        var av = document.createElement('span');
        av.className = 'uavatar';
        av.textContent = (u.username || '؟').trim().charAt(0) || '؟';
        row.appendChild(av);

        var info = document.createElement('div');
        info.className = 'uinfo';
        var nameLine = document.createElement('div');
        nameLine.className = 'uname-line';
        var name = document.createElement('b');
        name.textContent = u.username || '—';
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
                setPrivateDest(id, u.username);
                switchTab('chat');
            }));
            actions.appendChild(mkIconBtn('file', 'ارسال فایل', function () {
                pendingFileDest = id;
                elFileInput.value = '';
                elFileInput.click();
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
            var canPresent = (u.permissions || []).indexOf('present') >= 0;
            actions.appendChild(mkIconBtn('screen', canPresent ? 'قطع ارائه' : 'اجازه ارائه', function () {
                try { sc.userAction(canPresent ? 'unpresent' : 'present', id); } catch (e) { }
            }));
            actions.appendChild(mkIconBtn('warn', 'ارسال اخطار', function () {
                var text = window.prompt('متن اخطار برای ' + u.username + ':');
                if (text) {
                    try { sc.userMessage('warning', id, text); } catch (e) { }
                }
            }));
            actions.appendChild(mkIconBtn('micoff', 'بی‌صدا کردن', function () {
                try { sc.userMessage('mute', id); } catch (e) { }
            }));
            actions.appendChild(mkIconBtn('kick', 'اخراج از کلاس', function () {
                if (window.confirm('«' + u.username + '» از کلاس اخراج شود؟')) {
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
    var key = 'down:' + s.localId;
    var entry = tiles[key];
    if (!entry) {
        entry = makeTile(key, s.username || 'شرکت‌کننده',
                         s.label === 'screenshare' ? 'screenshare' : '');
    } else if (s.username) {
        entry.label.textContent = s.username;
        entry.tile.setAttribute('data-username', s.username);
        entry.speaker.textContent = fullNameFor(s.username);
    }
    s.onclose = function (replace) {
        if (!replace) removeTile(key);
    };
    s.onerror = function (e) { console.error(e); };
    s.ondowntrack = function (track, transceiver, stream) {
        attach(entry, stream);
    };
    s.onstatus = function (state) {
        entry.tile.classList.toggle('media-failed', state === 'failed');
    };
    if (s.stream) attach(entry, s.stream);
}

/* ------------------------------------------------------------------ */
/* upstream: camera / mic / screen                                     */
/* ------------------------------------------------------------------ */

async function startUpstream(kind, opts) {
    opts = opts || {};
    if (!sc || !joined) return null;
    if (kind === 'camera' && myCamera) return myCamera;
    if (kind === 'screenshare' && myScreen) return myScreen;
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

    var label = kind === 'camera' ? USERNAME : USERNAME + ' (اشتراک صفحه)';
    var entry = makeTile('up:' + kind, label, kind);
    if (kind === 'camera') entry.tile.classList.add('local-tile');

    function addTrack(t) {
        t.onended = function () { stopUpstream(kind); };
        try {
            s.pc.addTransceiver(t, {direction: 'sendonly', streams: [ms]});
        } catch (e) { }
    }
    ms.onaddtrack = function (e) { addTrack(e.track); };
    ms.getTracks().forEach(addTrack);

    entry.video.muted = true;
    attach(entry, ms);

    s.onclose = function () {
        try { ms.getTracks().forEach(function (t) { t.stop(); }); } catch (e) { }
        if (kind === 'camera') myCamera = null; else myScreen = null;
        removeTile('up:' + kind);
        refreshControlStates();
    };
    s.onerror = function (e) { console.error(e); };

    if (kind === 'camera') myCamera = s; else myScreen = s;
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
    if (kind === 'screenshare') clearPresentPreview();
    refreshControlStates();
}

/* Local video presentation (v14): the teacher's file plays on their own
   device and its frames are published as a screenshare stream — the
   file is never uploaded to or stored on the server. */
var presentVideoEl = null;

function clearPresentPreview() {
    if (presentVideoEl) {
        try { presentVideoEl.pause(); } catch (e) { }
        try { URL.revokeObjectURL(presentVideoEl.src); } catch (e) { }
        presentVideoEl = null;
    }
    var box = $('presentPreview');
    if (box) { box.hidden = true; box.innerHTML = ''; }
}

function stopPresentVideo() {
    clearPresentPreview();
    if (myScreen) stopUpstream('screenshare');
    refreshControlStates();
}

async function presentVideoFile(file) {
    if (!joined || !sc) { addSystem('ابتدا وارد کلاس شوید.'); return false; }
    var box = $('presentPreview');
    var pv = document.createElement('video');
    pv.src = URL.createObjectURL(file);
    pv.controls = true;
    pv.playsInline = true;
    pv.className = 'present-video';
    if (box) { box.hidden = false; box.innerHTML = ''; box.appendChild(pv); }
    try { await pv.play(); } catch (e) { }
    if (!pv.captureStream) {
        addSystem('استریم محلی فایل در این مرورگر پشتیبانی نمی‌شود؛ فایل روی سرور بارگذاری می‌شود.');
        clearPresentPreview();
        return false;
    }
    var ms = pv.captureStream();
    if (!ms.getVideoTracks().length) {
        clearPresentPreview();
        return false;
    }
    if (myScreen) stopUpstream('screenshare');
    var up = await startUpstream('screenshare', {stream: ms});
    if (!up) { clearPresentPreview(); return false; }
    presentVideoEl = pv;
    pv.onended = function () { stopPresentVideo(); };
    addSystem('فایل ویدیویی در حال ارائهٔ جریانی به کلاس است (مستقیم از دستگاه شما، بدون ذخیره روی سرور).');
    return true;
}

async function toggleCamera() {
    if (!joined || !sc) return;
    if (!wbIsManager() && !ACC.camera && !myCamera) {
        addSystem('دوربین شما در این کلاس غیرفعال است.'); return;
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
            tracks.forEach(function (t) { t.enabled = !t.enabled; });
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

function toggleRecord() {
    if (!joined || !sc) return;
    recording = !recording;
    try {
        sc.groupAction(recording ? 'record' : 'unrecord');
    } catch (e) {
        recording = !recording;
        addSystem('شروع/توقف ضبط ممکن نشد.');
        return;
    }
    addSystem(recording ? 'ضبط کلاس شروع شد.'
                        : 'ضبط کلاس متوقف شد. فایل ضبط پس از رندر در بخش «ضبط‌ها» آماده می‌شود.');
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
    if (elRecord) elRecord.disabled = dis;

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
        elRecord.classList.toggle('rec-on', recording);
        elRecord.innerHTML = icon(recording ? 'stop' : 'record', 20);
        elRecord.setAttribute('data-label', recording ? 'در حال ضبط' : 'ضبط');
        elRecord.title = recording ? 'توقف ضبط' : 'شروع ضبط';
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
        ? ('ارسال فایل «' + f.name + '» به ' + f.username)
        : ('فایل از ' + f.username + ' : «' + f.name + '»');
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

    addBubble({who: f.username || 'فایل', mine: !!f.up, node: node, time: new Date()});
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
    case 'part': {
        if (own || !msg.id || wbDead[msg.id] ||
            !Array.isArray(msg.pts) || !msg.pts.length) return;
        var cur = wbLive[msg.id];
        if (!cur) {
            cur = wbLive[msg.id] = {id: msg.id, color: msg.color || '#dc2626',
                                    width: msg.width || 3, erase: msg.erase ? 1 : 0, points: []};
        }
        msg.pts.forEach(function (p) { cur.points.push(p); });
        wbRender();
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
        wbRender();
        break;
    }
    case 'erase': {
        var eids = msg.ids || [], eseqs = msg.seqs || [];
        wbStrokes = wbStrokes.filter(function (s) {
            return !(eids.indexOf(s.id) >= 0 || (s.seq && eseqs.indexOf(s.seq) >= 0));
        });
        eids.forEach(function (id) { wbDead[id] = true; });
        wbRender();
        break;
    }
    case 'laser':
        if (!own && typeof msg.x === 'number' && typeof msg.y === 'number') {
            wbLaserShow([msg.x, msg.y]);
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
    if (!d.changed) return;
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
        if (bg && d.background_html !== undefined) bg.innerHTML = d.background_html;
        if (d.background_book_id !== undefined) wbBgId = d.background_book_id || null;
        if (typeof d.bg_page === 'number') { wbPage = d.bg_page; wbPageLabelUpdate(); }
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
    ctx.lineWidth = s.width || 3;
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

function wbRender() {
    if (!wbCanvas || !wbCtx) return;
    var r = wbHost.getBoundingClientRect();
    var w = Math.max(300, Math.round(r.width));
    var h = Math.max(300, Math.round(r.height));
    if (wbCanvas.width !== w || wbCanvas.height !== h) {
        wbCanvas.width = w;
        wbCanvas.height = h;
    }
    wbCtx.clearRect(0, 0, w, h);
    wbStrokes.forEach(wbDrawStroke);
    Object.keys(wbLive).forEach(function (id) { wbDrawStroke(wbLive[id]); });
    if (wbDrawing) wbDrawStroke(wbDrawing);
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

function wbLaserSend(p) {
    var now = Date.now();
    if (now - wbLastLaserSend < 70) return;
    wbLastLaserSend = now;
    wbSend({t: 'laser', x: p[0], y: p[1]});
}

function wbApplyZoom() {
    var inner = $('boardInner');
    if (!inner) return;
    inner.style.transform = 'translate(' + wbZoom.tx + 'px,' + wbZoom.ty + 'px) scale(' + wbZoom.s + ')';
    var lab = $('wbZoomLabel');
    if (lab) lab.textContent = faDigits(Math.round(wbZoom.s * 100)) + '٪';
    wbScheduleViewPost();
}

/* Shared board view (v12): the teacher's zoom/pan/PDF page is posted to
   the server and broadcast, so students see exactly the teacher's board. */
var wbViewVersion = -1, wbViewTimer = null, wbViewMine = 0, wbPage = 1, wbBgId = null;

function wbIsManager() {
    var w = $('boardWrap');
    return !!(w && w.dataset && w.dataset.canManage === '1');
}

function wbPageLabelUpdate() {
    var l = $('wbPageLabel');
    if (l) l.textContent = faDigits(wbPage);
    var f = $('boardPageLabel');
    if (f) f.textContent = wbPage;
}

function wbReloadBgForPage() {
    var bg = $('boardBg');
    if (!bg || !wbBgId) return;
    var ifr = bg.querySelector('iframe');
    if (!ifr) return;
    var src = (ifr.getAttribute('src') || '').split('#')[0];
    ifr.setAttribute('src', src + '#page=' + wbPage + '&view=Fit');
}

function wbScheduleViewPost() {
    if (!wbIsManager()) return;
    if (wbViewTimer) clearTimeout(wbViewTimer);
    wbViewTimer = setTimeout(wbPostView, 350);
}

function wbPostView() {
    if (!wbIsManager() || !wbHost) return;
    var r = wbHost.getBoundingClientRect();
    if (!r.width || !r.height) return;
    var view = {s: wbZoom.s, txr: wbZoom.tx / r.width, tyr: wbZoom.ty / r.height,
                page: wbPage, ts: Date.now()};
    wbViewMine = view.ts;
    wbSend({t: 'view', view: view});
    fetch('/api/classes/' + CLASS_ID + '/whiteboard/view', {
        method: 'POST', credentials: 'same-origin',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({s: view.s, txr: view.txr, tyr: view.tyr, page: view.page}),
    }).then(function (resp) { return resp.ok ? resp.json() : null; }).then(function (d) {
        if (d && typeof d.view_version === 'number') wbViewVersion = d.view_version;
    }).catch(function () { });
}

function wbApplyView(view, version) {
    if (!view) return;
    if (typeof version === 'number' && version > 0) wbViewVersion = version;
    if (view.ts && view.ts === wbViewMine) return;
    if (!wbHost) return;
    var r = wbHost.getBoundingClientRect();
    if (!r.width || !r.height) return;
    var s = Math.min(4, Math.max(0.5, parseFloat(view.s) || 1));
    wbZoom.s = s;
    wbZoom.tx = (parseFloat(view.txr) || 0) * r.width;
    wbZoom.ty = (parseFloat(view.tyr) || 0) * r.height;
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
    wbPageLabelUpdate();
    wbReloadBgForPage();
    wbPostView();
}

function wbZoomClamp() {
    var host = wbHost;
    if (!host) return;
    var r = host.getBoundingClientRect();
    if (wbZoom.s >= 1) {
        wbZoom.tx = Math.min(0, Math.max(r.width * (1 - wbZoom.s), wbZoom.tx));
        wbZoom.ty = Math.min(0, Math.max(r.height * (1 - wbZoom.s), wbZoom.ty));
    } else {
        wbZoom.tx = (r.width * (1 - wbZoom.s)) / 2;
        wbZoom.ty = (r.height * (1 - wbZoom.s)) / 2;
    }
}

function wbZoomStep(factor, cx, cy) {
    var host = wbHost;
    if (!host) return;
    var r = host.getBoundingClientRect();
    if (cx == null) { cx = r.left + r.width / 2; cy = r.top + r.height / 2; }
    var ns = Math.min(4, Math.max(0.5, wbZoom.s * factor));
    var k = ns / wbZoom.s;
    wbZoom.tx = (cx - r.left) - ((cx - r.left) - wbZoom.tx) * k;
    wbZoom.ty = (cy - r.top) - ((cy - r.top) - wbZoom.ty) * k;
    wbZoom.s = ns;
    wbZoomClamp();
    wbApplyZoom();
}

function wbZoomReset() {
    wbZoom = {s: 1, tx: 0, ty: 0};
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

        function setTool(t) {
            wbTool = t;
            [[penBtn, 'pen'], [eraseBtn, 'erase'], [laserBtn, 'laser'], [handBtn, 'hand']].forEach(function (pair) {
                if (pair[0]) pair[0].classList.toggle('active', t === pair[1]);
            });
            if (t === 'hand') {
                wbCanvas.style.pointerEvents = 'none';
                wbLaserHide();
            } else {
                wbCanvas.style.pointerEvents = 'auto';
                wbCanvas.style.cursor = t === 'laser' ? 'none' : (t === 'erase' ? 'cell' : 'crosshair');
            }
        }
        if (penBtn) penBtn.addEventListener('click', function () { setTool('pen'); });
        if (eraseBtn) eraseBtn.addEventListener('click', function () { setTool('erase'); });
        if (laserBtn) laserBtn.addEventListener('click', function () { setTool('laser'); });
        if (handBtn) handBtn.addEventListener('click', function () { setTool('hand'); });
        if (zi) zi.addEventListener('click', function () { wbZoomStep(1.25); });
        if (zo) zo.addEventListener('click', function () { wbZoomStep(1 / 1.25); });
        if (zr) zr.addEventListener('click', function () { wbZoomReset(); });
        var pgPrev = $('wbPagePrev'), pgNext = $('wbPageNext');
        if (pgPrev) pgPrev.addEventListener('click', function () { wbPageStep(-1); });
        if (pgNext) pgNext.addEventListener('click', function () { wbPageStep(1); });
        wbPageLabelUpdate();
        setTool('pen');

        var ptrs = {}, pinch = null;

        wbCanvas.addEventListener('pointerdown', function (e) {
            try { wbCanvas.setPointerCapture(e.pointerId); } catch (err) { }
            ptrs[e.pointerId] = {x: e.clientX, y: e.clientY};
            var ids = Object.keys(ptrs);
            if (ids.length === 2) {
                wbDrawing = null;
                var a = ptrs[ids[0]], b = ptrs[ids[1]];
                pinch = {d: Math.hypot(a.x - b.x, a.y - b.y), cx: (a.x + b.x) / 2, cy: (a.y + b.y) / 2};
                wbRender();
                return;
            }
            if (ids.length > 1) return;
            var p = wbPos(e);
            if (wbTool === 'laser') { wbLaserShow(p); wbLaserSend(p); return; }
            if (wbTool === 'erase') { wbEraseAt(e); return; }
            if (wbTool !== 'pen') return;
            var isErase = false;
            var width = parseInt(($('brushSize') || {}).value || '4', 10);
            wbDrawing = {id: wbUid(),
                         color: isErase ? '#000000' : (($('brushColor') || {}).value || '#facc15'),
                         width: isErase ? Math.max(14, width * 6) : width,
                         erase: isErase ? 1 : 0,
                         points: [p], _sent: 0, _lastPart: 0};
            wbRender();
        });

        wbCanvas.addEventListener('pointermove', function (e) {
            if (ptrs[e.pointerId]) ptrs[e.pointerId] = {x: e.clientX, y: e.clientY};
            var ids = Object.keys(ptrs);
            if (pinch && ids.length >= 2) {
                var a = ptrs[ids[0]], b = ptrs[ids[1]];
                var d = Math.hypot(a.x - b.x, a.y - b.y);
                var cx = (a.x + b.x) / 2, cy = (a.y + b.y) / 2;
                if (pinch.d > 0) wbZoomStep(d / pinch.d, cx, cy);
                wbZoom.tx += cx - pinch.cx;
                wbZoom.ty += cy - pinch.cy;
                wbZoomClamp();
                wbApplyZoom();
                pinch = {d: d, cx: cx, cy: cy};
                return;
            }
            var p = wbPos(e);
            if (wbTool === 'laser') {
                wbLaserShow(p);
                if (e.buttons) wbLaserSend(p);
                return;
            }
            if (wbTool === 'erase') {
                if (e.buttons) wbEraseAt(e);
                return;
            }
            if (!wbDrawing) return;
            var last = wbDrawing.points[wbDrawing.points.length - 1];
            if (last && last[0] === p[0] && last[1] === p[1]) return;
            wbDrawing.points.push(p);
            if (wbDrawing.points.length > 900) wbDrawing.points.shift();
            wbRender();
            var now = Date.now();
            if (joined && now - wbDrawing._lastPart >= 60) {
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
        if (pfBtn && pfPanel) {
            pfBtn.addEventListener('click', function () {
                pfPanel.hidden = !pfPanel.hidden;
                pfBtn.setAttribute('aria-expanded', pfPanel.hidden ? 'false' : 'true');
            });
        }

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
    }

    window.addEventListener('resize', wbRender);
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
elScreen.addEventListener('click', function () { toggleScreen(); });
elRaise.addEventListener('click', toggleRaise);
if (elRecord) elRecord.addEventListener('click', toggleRecord);

$('chatSend').innerHTML = icon('send', 20);
[['btnCamera', 'دوربین'], ['btnMic', 'میکروفون'], ['btnScreen', 'اشتراک صفحه'],
 ['btnRecord', 'ضبط'], ['btnRaise', 'دست بلند']].forEach(function (pair) {
    var b = $(pair[0]);
    if (b) b.setAttribute('data-label', pair[1]);
});
var leaveBtnEl = $('btnLeave');
if (leaveBtnEl) leaveBtnEl.innerHTML = icon('leave', 20) + '<span>ترک کلاس</span>';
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
