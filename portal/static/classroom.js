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
var diagStage = 'status';        // last connection stage, for error hints

/* ------------------------------------------------------------------ */
/* small helpers                                                       */
/* ------------------------------------------------------------------ */

function setStatus(text, kind) {
    if (!elStatus) return;
    elStatus.textContent = text;
    elStatus.className = 'badge ' + (kind || 'wait');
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

    var av = document.createElement('div');
    av.className = 'tile-avatar';
    av.textContent = '🎤';
    av.hidden = true;
    tile.appendChild(av);

    var lab = document.createElement('span');
    lab.className = 'tile-label';
    lab.textContent = label;
    tile.appendChild(lab);

    elGrid.appendChild(tile);
    var entry = {tile: tile, video: v, avatar: av, label: lab};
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
    entry.avatar.hidden = !audioOnly;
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
}

function showCaption(text) {
    elCaption.textContent = text;
    elCaption.hidden = false;
    clearTimeout(captionTimer);
    captionTimer = setTimeout(function () { elCaption.hidden = true; }, 4500);
}

function sendChat() {
    var text = elChatInput.value.trim();
    if (!text || !sc || !joined) return;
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

    if (!sc || !sc.users || !Object.keys(sc.users).length) {
        var p = document.createElement('p');
        p.className = 'muted';
        p.textContent = joined ? 'هنوز شرکت‌کننده دیگری نیست.' : 'در حال اتصال…';
        box.appendChild(p);
        return;
    }

    var amOp = (sc.permissions || []).indexOf('op') >= 0;

    Object.keys(sc.users).forEach(function (id) {
        var u = sc.users[id];
        var isMe = (id === sc.id);

        var row = document.createElement('div');
        row.className = 'user-row';

        var info = document.createElement('div');
        info.className = 'uinfo';
        if (!joinTimes[id]) joinTimes[id] = Date.now();
        var name = document.createElement('b');
        name.textContent = u.username || '—';
        info.appendChild(name);
        var jt = document.createElement('span');
        jt.className = 'muted';
        jt.textContent = ' · از ساعت ' + fmtTime(new Date(joinTimes[id]));
        info.appendChild(jt);
        if (isMe) {
            var me = document.createElement('span');
            me.className = 'badge on';
            me.textContent = 'شما';
            info.appendChild(document.createTextNode(' '));
            info.appendChild(me);
        }
        if ((u.permissions || []).indexOf('op') >= 0) {
            var op = document.createElement('span');
            op.className = 'badge';
            op.textContent = 'مدیر جلسه';
            info.appendChild(document.createTextNode(' '));
            info.appendChild(op);
        }
        if (u.data && u.data.raisehand) {
            var hd = document.createElement('span');
            hd.className = 'badge wait';
            hd.textContent = '✋ دست بلند';
            info.appendChild(document.createTextNode(' '));
            info.appendChild(hd);
        }
        row.appendChild(info);

        var actions = document.createElement('div');
        actions.className = 'uactions';

        if (!isMe) {
            actions.appendChild(mkBtn('پیام خصوصی', 'گفت‌وگوی خصوصی', function () {
                setPrivateDest(id, u.username);
            }));
            actions.appendChild(mkBtn('ارسال فایل', 'ارسال فایل برای این شرکت‌کننده', function () {
                pendingFileDest = id;
                elFileInput.value = '';
                elFileInput.click();
            }));
        }
        if (amOp && !isMe) {
            var canPresent = (u.permissions || []).indexOf('present') >= 0;
            actions.appendChild(mkBtn(canPresent ? 'قطع ارائه' : 'اجازه ارائه',
                'کنترل اشتراک تصویر/صفحه', function () {
                    try { sc.userAction(canPresent ? 'unpresent' : 'present', id); } catch (e) { }
                }));
            actions.appendChild(mkBtn('اخطار', 'ارسال پیام هشدار', function () {
                var text = window.prompt('متن اخطار برای ' + u.username + ':');
                if (text) {
                    try { sc.userMessage('warning', id, text); } catch (e) { }
                }
            }));
            actions.appendChild(mkBtn('بی‌صدا', 'قطع صدای میکروفون', function () {
                try { sc.userMessage('mute', id); } catch (e) { }
            }));
            actions.appendChild(mkBtn('اخراج', 'خارج کردن از کلاس', function () {
                if (window.confirm('«' + u.username + '» از کلاس اخراج شود؟')) {
                    try { sc.userAction('kick', id); } catch (e) { }
                }
            }, 'danger'));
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
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        showError('این مرورگر از دوربین/میکروفون پشتیبانی نمی‌کند یا صفحه روی HTTPS امن نیست.');
        return null;
    }

    var ms;
    try {
        if (kind === 'camera') {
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

    var label = kind === 'camera' ? 'شما' : 'اشتراک صفحه شما';
    var entry = makeTile('up:' + kind, label, kind);
    entry.tile.classList.add('local-tile');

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
    refreshControlStates();
}

async function toggleCamera() {
    if (!joined || !sc) return;
    if (myCamera) {
        var hasVideo = myCamera.stream.getVideoTracks().length > 0;
        stopUpstream('camera');
        if (hasVideo) return;          // was on -> now off
    }
    await startUpstream('camera', {});
}

async function toggleMic() {
    if (!joined || !sc) return;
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
        elCamera.classList.toggle('btn-active', camVideo);
        elCamera.textContent = camVideo ? '🎥 دوربین روشن است' : '🎥 دوربین';
    }
    var micOn = !!(myCamera &&
        myCamera.stream.getAudioTracks().some(function (t) { return t.enabled; }));
    if (elMic) {
        elMic.classList.toggle('btn-active', micOn);
        elMic.textContent = micOn ? '🎤 میکروفون روشن است' : '🎤 میکروفون';
    }
    if (elScreen) {
        elScreen.classList.toggle('btn-active', !!myScreen);
        elScreen.textContent = myScreen ? '🖥️ اشتراک صفحه فعال است' : '🖥️ اشتراک صفحه';
    }
    if (elRecord) {
        elRecord.classList.toggle('btn-active', recording);
        elRecord.textContent = recording ? '⏹ توقف ضبط' : '⏺ شروع ضبط';
    }
    if (elRaise) {
        elRaise.classList.toggle('btn-active', raised);
        elRaise.textContent = raised ? '✋ دستم بالا است' : '✋ دست بلند';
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
    return (s.color || '') + '|' + (s.width || 3) + '|' + s.points.length +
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
                                    width: msg.width || 3, points: []};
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
        var st = {id: msg.id, color: msg.color, width: msg.width, points: msg.points};
        var fp = wbFingerprint(st);
        if (fp && wbFp[fp]) return;          // already in the snapshot
        wbStrokes.push(st);
        if (fp) wbFp[fp] = true;
        wbRender();
        break;
    }
    case 'clear':
        if (privileged || own) wbClearLocal();
        break;
    case 'bg':
        if (privileged || own) wbLoadSnapshot();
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
    if (!d || !d.changed) return;
    if (d.full) {
        wbStrokes = (d.strokes || []).map(function (s) {
            return {seq: s.seq, color: s.color, width: s.width, points: s.points};
        });
        wbFp = {};
        wbStrokes.forEach(function (s) {
            var fp = wbFingerprint(s);
            if (fp) wbFp[fp] = true;
        });
        wbLive = {};
        var bg = $('boardBg');
        if (bg && d.background_html !== undefined) bg.innerHTML = d.background_html;
    } else {
        (d.strokes || []).forEach(function (s) {
            var fp = wbFingerprint(s);
            if (fp && wbFp[fp]) return;
            wbStrokes.push({seq: s.seq, color: s.color, width: s.width, points: s.points});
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
            '&stroke_gen=' + wbStrokeGen;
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
    wbCtx.strokeStyle = s.color || '#dc2626';
    wbCtx.lineWidth = s.width || 3;
    wbCtx.lineCap = 'round';
    wbCtx.lineJoin = 'round';
    wbCtx.beginPath();
    s.points.forEach(function (p, i) {
        var x = p[0] / 1000 * wbCanvas.width;
        var y = p[1] / 1000 * wbCanvas.height;
        if (i === 0) wbCtx.moveTo(x, y); else wbCtx.lineTo(x, y);
    });
    wbCtx.stroke();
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

function wbInit() {
    wbCanvas = $('boardCanvas');
    wbHost = $('boardWrap');
    if (!wbCanvas || !wbHost) return;
    wbCtx = wbCanvas.getContext('2d');
    var canDraw = wbHost.getAttribute('data-can-draw') === '1';

    if (canDraw) {
        var toggleBtn = $('toggleDraw');
        if (toggleBtn) {
            toggleBtn.addEventListener('click', function () {
                var off = wbCanvas.style.pointerEvents !== 'none';
                wbCanvas.style.pointerEvents = off ? 'none' : 'auto';
                wbCanvas.style.cursor = off ? 'default' : 'crosshair';
                toggleBtn.textContent = off
                    ? '✏️ حالت قلم (نوشتن روی فایل)'
                    : '🖱️ تعامل با فایل (اسکرول PDF / کنترل فیلم)';
                if (off) { wbDrawing = null; wbRender(); }
            });
        }

        wbCanvas.addEventListener('pointerdown', function (e) {
            wbCanvas.setPointerCapture(e.pointerId);
            var color = ($('brushColor') || {}).value || '#dc2626';
            var width = parseInt(($('brushSize') || {}).value || '3', 10);
            wbDrawing = {id: wbUid(), color: color, width: width,
                         points: [wbPos(e)], _sent: 0, _lastPart: 0};
            wbRender();
        });
        wbCanvas.addEventListener('pointermove', function (e) {
            if (!wbDrawing) return;
            wbDrawing.points.push(wbPos(e));
            if (wbDrawing.points.length > 500) wbDrawing.points.shift();
            wbRender();
            var now = Date.now();
            if (joined && now - wbDrawing._lastPart >= 60) {
                var pts = wbDrawing.points.slice(wbDrawing._sent);
                if (pts.length) {
                    wbSend({t: 'part', id: wbDrawing.id, color: wbDrawing.color,
                            width: wbDrawing.width, pts: pts});
                    wbDrawing._sent = wbDrawing.points.length;
                    wbDrawing._lastPart = now;
                }
            }
        });
        wbCanvas.addEventListener('pointerup', function () {
            if (!wbDrawing || wbDrawing.points.length < 2) {
                wbDrawing = null;
                wbRender();
                return;
            }
            var done = wbDrawing;
            wbDrawing = null;
            var fin = {id: done.id, color: done.color, width: done.width,
                       points: done.points.slice()};
            if (joined) {
                // Instant for the whole class over Galene; also persist
                // so late joiners get it in their snapshot.
                wbStrokes.push(fin);
                var fp = wbFingerprint(fin);
                if (fp) wbFp[fp] = true;
                wbSend({t: 'stroke', id: fin.id, color: fin.color,
                        width: fin.width, points: fin.points});
                wbPersist(fin).then(function (d) {
                    if (d && d.seq) { fin.seq = d.seq; if (d.seq > wbLastSeq) wbLastSeq = d.seq; }
                });
            } else {
                // Media channel down: portal fallback transport.
                wbPersist(fin).then(function (d) {
                    if (d && d.seq) {
                        fin.seq = d.seq;
                        wbStrokes.push(fin);
                        var fp2 = wbFingerprint(fin);
                        if (fp2) wbFp[fp2] = true;
                        if (d.seq > wbLastSeq) wbLastSeq = d.seq;
                    }
                    wbRender();
                });
            }
            wbRender();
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
    }

    window.addEventListener('resize', wbRender);
    document.addEventListener('visibilitychange', function () {
        if (!document.hidden && !joined) wbReconcile();
    });

    wbLoadSnapshot();
    // Fallback polling runs only while the Galene channel is down;
    // once joined, the 30s reconcile in wbOnJoined keeps us honest.
    setInterval(function () {
        if (!joined) wbReconcile();
    }, 10000);
}


/* ------------------------------------------------------------------ */
/* wiring + start                                                      */
/* ------------------------------------------------------------------ */

elCamera.addEventListener('click', function () { toggleCamera(); });
elMic.addEventListener('click', function () { toggleMic(); });
elScreen.addEventListener('click', function () { toggleScreen(); });
elRaise.addEventListener('click', toggleRaise);
if (elRecord) elRecord.addEventListener('click', toggleRecord);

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
if (btnLeave) {
    btnLeave.addEventListener('click', function () {
        intentionalClose = true;
        cleanupLocalStreams();
        if (sc) {
            try { sc.leave(GROUP); } catch (e) { }
            try { sc.close(); } catch (e) { }
        }
    });
}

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
