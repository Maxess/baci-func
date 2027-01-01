/* All-source class recording compositor.
 *
 * The teacher's browser draws a 1280x720 master canvas and mixes the classroom
 * audio into one WebRTC upstream labelled `classrecording`.  Galene stores that
 * upstream like any other media stream; the portal worker later joins its
 * segments after reconnects.  Keeping the layout here (rather than reconstructing
 * it after the lesson) makes checkbox and main-frame changes part of the actual
 * class timeline.
 *
 * This file is intentionally independent of Galene's protocol implementation.
 * classroom.js supplies small accessors for the existing classroom state.
 */
(function (root, factory) {
    if (typeof module === 'object' && module.exports) module.exports = factory();
    else root.BaciClassRecording = factory();
}(typeof window !== 'undefined' ? window : this, function () {
    'use strict';

    var W = 1280, H = 720, FPS = 30, GAP = 10, MARGIN = 12;
    var LARGE_TOP_H = 500;

    function trackList(stream, kind) {
        if (!stream || !stream.getTracks) return [];
        return stream.getTracks().filter(function (t) { return t.kind === kind; });
    }

    function liveVideo(stream) {
        return trackList(stream, 'video').some(function (t) {
            return t.readyState !== 'ended' && t.enabled !== false;
        });
    }

    function liveAudio(stream) {
        return trackList(stream, 'audio').filter(function (t) {
            return t.readyState !== 'ended';
        });
    }

    function mediaSize(el) {
        if (!el) return [0, 0];
        var tag = String(el.tagName || '').toUpperCase();
        if (tag === 'CANVAS') return [el.width || 0, el.height || 0];
        if (tag === 'IMG') return [el.naturalWidth || 0, el.naturalHeight || 0];
        return [el.videoWidth || 0, el.videoHeight || 0];
    }

    function mediaReady(el) {
        if (!el) return false;
        var tag = String(el.tagName || '').toUpperCase();
        if (tag === 'CANVAS') return !!(el.width && el.height);
        if (tag === 'IMG') return !!(el.complete && el.naturalWidth && el.naturalHeight);
        if (tag === 'VIDEO') return !!(el.readyState >= 2 && el.videoWidth && el.videoHeight);
        return false;
    }

    function drawContain(ctx, el, x, y, w, h) {
        var size = mediaSize(el);
        if (!mediaReady(el) || !size[0] || !size[1] || w <= 0 || h <= 0) return false;
        var scale = Math.min(w / size[0], h / size[1]);
        var dw = Math.max(1, size[0] * scale), dh = Math.max(1, size[1] * scale);
        try {
            ctx.drawImage(el, x + (w - dw) / 2, y + (h - dh) / 2, dw, dh);
            return true;
        } catch (e) {
            // A cross-origin background must not prevent the rest of the class
            // from being recorded.  The frame gets a visible placeholder.
            return false;
        }
    }

    function shortText(text, max) {
        text = String(text || '');
        return text.length > max ? text.slice(0, max - 1) + '…' : text;
    }

    /* Pure layout planning is exported as well as used by the canvas renderer.
       It makes the priority rules testable without a browser or a camera. */
    function planLayout(sources, mainId) {
        sources = (sources || []).slice();
        var large = sources.filter(function (s) {
            return s.kind === 'whiteboard' || s.kind === 'screenshare';
        });
        var cameras = sources.filter(function (s) { return s.kind === 'camera'; });
        var explicit = sources.filter(function (s) { return s.id === mainId; })[0] || null;
        function teacherFirst(a, b) {
            return (b.isTeacher ? 1 : 0) - (a.isTeacher ? 1 : 0);
        }
        function selectedFirst(a, b) {
            if (explicit && a.id === explicit.id && b.id !== explicit.id) return -1;
            if (explicit && b.id === explicit.id && a.id !== explicit.id) return 1;
            return 0;
        }
        if (large.length) {
            // Automatic layout always puts the board first, then a share.
            // An explicit choice is different: the teacher may intentionally
            // put a student webcam in the main slot even while the board is on.
            large.sort(function (a, b) {
                var selected = selectedFirst(a, b);
                if (selected) return selected;
                if (a.kind !== b.kind) return a.kind === 'whiteboard' ? -1 : 1;
                return teacherFirst(a, b);
            });
            cameras.sort(function (a, b) {
                return selectedFirst(a, b) || teacherFirst(a, b);
            });
            return {large: large, cameras: cameras,
                    main: explicit && explicit.kind === 'camera' ? explicit : large[0],
                    single: sources.length === 1};
        }
        cameras.sort(function (a, b) {
            return selectedFirst(a, b) || teacherFirst(a, b);
        });
        return {large: [], cameras: cameras, main: cameras[0] || null,
                single: sources.length === 1};
    }

    function create(api) {
        api = api || {};
        var upstream = null, masterStream = null, masterCanvas = null, masterCtx = null;
        var boardCanvas = null, boardCtx = null, capture = null;
        var audioCtx = null, audioDestination = null, audioNodes = [];
        var drawTimer = null, audioTimer = null, startPromise = null;
        var startResolve = null, startTimer = null;
        var enabled = {}, mainId = null, micEnabled = true, studentAudioEnabled = true;
        var panelSignature = '', audioSignature = '', wiredPanel = false;
        var audioGestureWired = false, audioWarningShown = false;
        var elementAudio = [], mediaElements = {};

        function error(message) {
            if (api.error) api.error(message);
        }
        function username() { return api.username ? api.username() : ''; }
        function fullName(name) { return api.fullName ? api.fullName(name) : (name || ''); }
        function whiteboard() {
            try { return api.whiteboard ? (api.whiteboard() || {}) : {}; }
            catch (e) { return {}; }
        }
        function isEnabled(id) { return enabled[id] !== false; }
        function setEnabled(id, value) { enabled[id] = !!value; }

        function addSource(list, byId, source) {
            if (byId[source.id]) {
                // A reconnect can briefly leave both old and new tiles alive.
                // Keep one stable source id; the latest stream wins.
                var old = byId[source.id];
                // Prefer a genuinely live old stream over a stale tile left
                // by a reconnect.  old.available itself may be stale after a
                // track ended, so inspect the stream again before keeping it.
                var oldLive = old.kind === 'whiteboard' ? old.available :
                    !!(old.stream && liveVideo(old.stream));
                if (oldLive && !source.available) return;
                if (old.stream !== source.stream || old.videoEl !== source.videoEl ||
                        old.available !== source.available) {
                    Object.keys(source).forEach(function (k) { old[k] = source[k]; });
                }
                return;
            }
            byId[source.id] = source;
            list.push(source);
        }

        function ensureMediaElement(id, stream) {
            if (!stream || typeof document === 'undefined') return null;
            var el = mediaElements[id];
            if (!el) {
                el = document.createElement('video');
                el.muted = true;
                el.autoplay = true;
                el.playsInline = true;
                mediaElements[id] = el;
            }
            if (el.srcObject !== stream) {
                el.srcObject = stream;
                try { el.play().catch(function () { }); } catch (e) { }
            }
            return el;
        }

        function collectSources() {
            var list = [], byId = {};
            var wb = whiteboard();
            addSource(list, byId, {
                id: 'whiteboard', kind: 'whiteboard', username: '', isTeacher: true,
                label: 'تختهٔ کلاس', stream: null, videoEl: boardCanvas,
                available: !!wb.canvas, audioElement: null
            });
            var localCamera = api.myCamera ? api.myCamera() : null;
            var localScreen = api.myScreen ? api.myScreen() : null;
            addSource(list, byId, {
                id: 'camera:' + username(), kind: 'camera', username: username(), isTeacher: true,
                label: fullName(username()) + ' (دبیر)', stream: localCamera ? localCamera.stream : null,
                videoEl: localCamera ? ensureMediaElement('camera:' + username(), localCamera.stream) : null,
                available: !!(localCamera && liveVideo(localCamera.stream)),
                audioElement: null
            });
            addSource(list, byId, {
                id: 'screenshare:' + username(), kind: 'screenshare', username: username(), isTeacher: true,
                label: fullName(username()) + ' (اشتراک صفحه)',
                stream: localScreen ? localScreen.stream : null,
                videoEl: localScreen ? ensureMediaElement('screenshare:' + username(), localScreen.stream) : null,
                available: !!(localScreen && liveVideo(localScreen.stream)),
                audioElement: null
            });
            var tiles = api.tiles ? (api.tiles() || {}) : {};
            Object.keys(tiles).forEach(function (key) {
                if (key.indexOf('up:') === 0) return;
                var entry = tiles[key];
                if (!entry || !entry.video) return;
                var kind = entry.kind === 'screenshare' ? 'screenshare' : 'camera';
                var name = entry.username ||
                    (entry.tile && entry.tile.getAttribute ?
                        entry.tile.getAttribute('data-username') : '') || '';
                if (!name || name === username() || entry.kind === 'classrecording' ||
                        kind === 'classrecording') return;
                var stream = entry.video.srcObject || null;
                var id = kind + ':' + name;
                addSource(list, byId, {
                    id: id, kind: kind, username: name, isTeacher: false,
                    label: fullName(name) + (kind === 'screenshare' ? ' (اشتراک صفحه)' : ''),
                    stream: stream, videoEl: entry.video,
                    available: !!(stream && liveVideo(stream)), audioElement: null
                });
            });
            // Attach the actual media element to local/remote sources.  Local
            // tiles are optional (presented files use noTile), so find them by
            // key as a fallback.
            list.forEach(function (s) {
                if (s.kind === 'whiteboard') return;
                if (!s.videoEl && s.isTeacher) {
                    var key = s.kind === 'camera' ? 'up:camera' : 'up:screenshare';
                    if (tiles[key] && tiles[key].video) s.videoEl = tiles[key].video;
                }
                if (!s.videoEl && s.stream) s.videoEl = ensureMediaElement(s.id, s.stream);
            });
            return list;
        }

        function renderBoardContent() {
            if (!boardCtx || !boardCanvas) return;
            var wb = whiteboard(), ctx = boardCtx;
            ctx.globalCompositeOperation = 'source-over';
            ctx.fillStyle = '#ffffff';
            ctx.fillRect(0, 0, W, H);
            var layerVisible = !!(wb.videoLayer && !wb.videoLayer.hidden);
            var primary = null;
            if (layerVisible && wb.presentVideo) primary = wb.presentVideo;
            else if (layerVisible && wb.remoteMirror) primary = wb.remoteMirror;
            if (primary) {
                drawContain(ctx, primary, 0, 0, W, H);
            } else if (wb.background) {
                var media = wb.background.querySelectorAll('img,video');
                Array.prototype.forEach.call(media, function (el) {
                    if (el.offsetParent === null && String(el.tagName).toUpperCase() !== 'IMG') return;
                    drawContain(ctx, el, 0, 0, W, H);
                });
            }
            // Ink and laser are separate canvases in the live board.  Draw them
            // over the background, not the interactive controls or zoom chrome.
            if (wb.canvas) {
                try { ctx.drawImage(wb.canvas, 0, 0, W, H); } catch (e) { }
            }
            if (wb.laserCanvas) {
                try { ctx.drawImage(wb.laserCanvas, 0, 0, W, H); } catch (e) { }
            }
            if (wb.laser && !wb.laser.hidden) {
                var lx = parseFloat(wb.laser.style.left) / 100 * W;
                var ly = parseFloat(wb.laser.style.top) / 100 * H;
                if (isFinite(lx) && isFinite(ly)) {
                    ctx.beginPath();
                    ctx.arc(lx, ly, 12, 0, Math.PI * 2);
                    ctx.fillStyle = 'rgba(239,68,68,.85)';
                    ctx.fill();
                }
            }
        }

        function drawFrame(source, rect, role) {
            if (!masterCtx || !source || !rect || rect.w <= 0 || rect.h <= 0) return;
            var ctx = masterCtx, x = rect.x, y = rect.y, w = rect.w, h = rect.h;
            ctx.save();
            ctx.fillStyle = '#020617';
            ctx.fillRect(x, y, w, h);
            var el = source.kind === 'whiteboard' ? boardCanvas : source.videoEl;
            var drawn = drawContain(ctx, el, x, y, w, h);
            if (!drawn) {
                ctx.fillStyle = '#111827';
                ctx.fillRect(x + 2, y + 2, w - 4, h - 4);
                ctx.fillStyle = '#94a3b8';
                ctx.font = '18px Tahoma, sans-serif';
                ctx.textAlign = 'center';
                ctx.fillText('در حال دریافت تصویر…', x + w / 2, y + h / 2);
            }
            var label = source.label || source.username || source.kind;
            if (role === 'main') label += '  ·  قاب اصلی';
            var labelH = h < 130 ? 25 : 34;
            ctx.fillStyle = 'rgba(2,6,23,.78)';
            ctx.fillRect(x, y + h - labelH, w, labelH);
            ctx.fillStyle = role === 'main' ? '#86efac' : '#e2e8f0';
            ctx.font = (h < 130 ? '13px' : '16px') + ' Tahoma, sans-serif';
            ctx.textAlign = 'right';
            ctx.fillText(shortText(label, Math.max(12, Math.floor(w / 9))),
                         x + w - 9, y + h - 9);
            ctx.lineWidth = role === 'main' ? 4 : 2;
            ctx.strokeStyle = role === 'main' ? '#22c55e' :
                (source.kind === 'whiteboard' || source.kind === 'screenshare' ? '#38bdf8' : '#f59e0b');
            ctx.strokeRect(x + 1, y + 1, Math.max(0, w - 2), Math.max(0, h - 2));
            ctx.restore();
        }

        function gridRects(rect, count, small) {
            if (count <= 0) return [];
            if (count === 1) return [{x: rect.x, y: rect.y, w: rect.w, h: rect.h}];
            var cols, rows, cellW, cellH;
            if (small) {
                cols = Math.min(count, Math.max(1, Math.floor((rect.w + GAP) / 330)));
                rows = Math.ceil(count / cols);
                cellH = (rect.h - GAP * (rows - 1)) / rows;
                cellW = Math.min(320, (rect.w - GAP * (cols - 1)) / cols, cellH * 16 / 9);
                cellW = Math.max(1, cellW);
                cellH = Math.max(1, Math.min(cellH, cellW * 9 / 16));
            } else {
                cols = Math.ceil(Math.sqrt(count));
                rows = Math.ceil(count / cols);
                cellW = (rect.w - GAP * (cols - 1)) / cols;
                cellH = (rect.h - GAP * (rows - 1)) / rows;
            }
            var gridW = cols * cellW + (cols - 1) * GAP;
            var gridH = rows * cellH + (rows - 1) * GAP;
            var startX = rect.x + (rect.w - gridW) / 2;
            var startY = rect.y + (rect.h - gridH) / 2;
            var out = [];
            for (var i = 0; i < count; i++) {
                var col = i % cols, row = Math.floor(i / cols);
                out.push({x: startX + col * (cellW + GAP),
                          y: startY + row * (cellH + GAP), w: cellW, h: cellH});
            }
            return out;
        }

        function drawSmallGrid(sources, rect) {
            var rects = gridRects(rect, sources.length, true);
            sources.forEach(function (s, i) { drawFrame(s, rects[i], 'small'); });
        }

        function drawLargeGrid(sources, rect) {
            var rects = gridRects(rect, sources.length, false);
            sources.forEach(function (s, i) { drawFrame(s, rects[i], 'large'); });
        }

        function drawLargeSet(sources, rect) {
            if (sources.length === 1) {
                drawFrame(sources[0], rect, 'main');
                return;
            }
            // Main content is on the right (RTL), with the remaining large
            // board/screen sources beside it.  The first source is always the
            // priority source selected by planLayout.
            var mainW = rect.w * (sources.length === 2 ? 0.62 : 0.54);
            var mainRect = {x: rect.x + rect.w - mainW, y: rect.y, w: mainW, h: rect.h};
            var restRect = {x: rect.x, y: rect.y, w: rect.w - mainW - GAP, h: rect.h};
            drawFrame(sources[0], mainRect, 'main');
            drawLargeGrid(sources.slice(1), restRect);
        }

        function drawPlaceholder() {
            if (!masterCtx) return;
            masterCtx.fillStyle = '#020617';
            masterCtx.fillRect(0, 0, W, H);
            masterCtx.fillStyle = '#cbd5e1';
            masterCtx.font = '22px Tahoma, sans-serif';
            masterCtx.textAlign = 'center';
            masterCtx.fillText('حداقل یک منبع «نمایش در ضبط» را فعال کنید', W / 2, H / 2);
        }

        function draw() {
            if (!masterCtx) return;
            renderBoardContent();
            var all = collectSources();
            // Enforce the teacher's invariant even if a source disappeared or
            // a checkbox was changed by another script: keep one real source
            // enabled instead of silently producing an empty film.
            if (!all.some(function (s) { return s.available && isEnabled(s.id); })) {
                var fallback = all.filter(function (s) { return s.available; })[0] ||
                    all.filter(function (s) { return !!s.stream; })[0];
                if (fallback) {
                    setEnabled(fallback.id, true);
                    panelSignature = '';
                }
            }
            var active = all.filter(function (s) { return isEnabled(s.id) && s.available; });
            if (!active.length) {
                // During a reconnect a track can be temporarily ended while its
                // stream object still exists.  Keep its frame visible as a
                // placeholder rather than dropping the source from the layout.
                active = all.filter(function (s) {
                    return isEnabled(s.id) && (s.kind === 'whiteboard' || !!s.stream);
                });
            }
            if (!active.length) { drawPlaceholder(); return; }
            if (active.length === 1) {
                drawFrame(active[0], {x: 0, y: 0, w: W, h: H}, 'main');
                return;
            }
            var plan = planLayout(active, mainId);
            var explicitCamera = plan.main && plan.main.kind === 'camera' &&
                mainId === plan.main.id && plan.large.length;
            if (explicitCamera) {
                // An explicit student/camera choice overrides the automatic
                // board/share priority.  Keep every other source visible as a
                // distinct small frame instead of silently dropping it.
                var chosenRect = {x: MARGIN, y: MARGIN,
                    w: W - MARGIN * 2, h: LARGE_TOP_H};
                drawFrame(plan.main, chosenRect, 'main');
                var chosenSmall = plan.large.concat(plan.cameras.filter(function (s) {
                    return s.id !== plan.main.id;
                }));
                var chosenY = chosenRect.y + chosenRect.h + GAP;
                drawSmallGrid(chosenSmall, {x: MARGIN, y: chosenY,
                    w: W - MARGIN * 2, h: H - chosenY - MARGIN});
            } else if (plan.large.length) {
                var cameras = plan.cameras;
                var topH = cameras.length ? LARGE_TOP_H : H - MARGIN * 2;
                var top = {x: MARGIN, y: MARGIN, w: W - MARGIN * 2, h: topH};
                drawLargeSet(plan.large, top);
                if (cameras.length) {
                    var bottomY = top.y + top.h + GAP;
                    drawSmallGrid(cameras, {x: MARGIN, y: bottomY,
                        w: W - MARGIN * 2, h: H - bottomY - MARGIN});
                }
            } else {
                var cams = plan.cameras;
                if (!cams.length) { drawPlaceholder(); return; }
                var mainRect = {x: MARGIN, y: MARGIN, w: W - MARGIN * 2, h: LARGE_TOP_H};
                drawFrame(cams[0], mainRect, 'main');
                if (cams.length > 1) {
                    var y = mainRect.y + mainRect.h + GAP;
                    drawSmallGrid(cams.slice(1), {x: MARGIN, y: y,
                        w: W - MARGIN * 2, h: H - y - MARGIN});
                }
            }
        }

        function boardAudioInput(activeSources) {
            if (!isEnabled('whiteboard')) return null;
            // A presented file already carries its audio in the screenshare
            // stream.  Do not mix it twice; a board-only background video is
            // the exceptional case and is captured through WebAudio below.
            var screenAudio = activeSources.some(function (s) {
                return isEnabled(s.id) && s.kind === 'screenshare' && liveAudio(s.stream).length;
            });
            if (screenAudio) return null;
            var wb = whiteboard();
            var layerVisible = !!(wb.videoLayer && !wb.videoLayer.hidden);
            var el = layerVisible && wb.presentVideo ? wb.presentVideo :
                (layerVisible && wb.remoteMirror ? wb.remoteMirror :
                    (wb.background ? wb.background.querySelector('video') : null));
            return el && (el.src || el.srcObject) ? el : null;
        }

        function audioInputs(all, active) {
            var inputs = [], camera = api.myCamera ? api.myCamera() : null;
            if (micEnabled && camera && liveAudio(camera.stream).length) {
                inputs.push({key: 'mic:' + liveAudio(camera.stream).map(function (t) { return t.id; }).join(','),
                             stream: camera.stream});
            }
            all.forEach(function (s) {
                if (!isEnabled(s.id)) return;
                if (s.kind === 'whiteboard') return;
                if (s.kind === 'camera' && s.isTeacher) return; // handled by micEnabled above
                if (s.kind === 'camera' && !studentAudioEnabled) return;
                var tracks = liveAudio(s.stream);
                if (tracks.length) {
                    inputs.push({key: s.id + ':' + tracks.map(function (t) { return t.id; }).join(','),
                                 stream: s.stream});
                }
            });
            var board = boardAudioInput(active);
            if (board) {
                var key = board.src || (board.srcObject && board.srcObject.id) || 'board-video';
                inputs.push({key: 'board:' + key, element: board});
            }
            return inputs;
        }

        function resumeAudio() {
            if (!audioCtx || !upstream || audioCtx.state === 'running') {
                return Promise.resolve(true);
            }
            function failed() {
                if (!audioWarningShown) {
                    audioWarningShown = true;
                    error('مرورگر اجازهٔ صدای ضبط را نداد؛ یک بار روی صفحه کلیک کنید.');
                }
                return false;
            }
            try {
                return Promise.resolve(audioCtx.resume()).then(function () {
                    if (audioCtx && audioCtx.state !== 'running' && !audioWarningShown) {
                        audioWarningShown = true;
                        error('برای شنیدن صدای کلاس در ضبط، یک بار روی صفحه کلیک کنید.');
                    }
                    return audioCtx && audioCtx.state === 'running';
                }).catch(failed);
            } catch (e) {
                return Promise.resolve(failed());
            }
        }

        function wireAudioGesture() {
            if (audioGestureWired || typeof document === 'undefined' ||
                    typeof document.addEventListener !== 'function') return;
            audioGestureWired = true;
            var handler = function () { resumeAudio(); };
            document.addEventListener('click', handler);
            document.addEventListener('keydown', handler);
        }

        function syncAudio(all, active) {
            if (!audioCtx || !audioDestination) return;
            var inputs = audioInputs(all || [], active || []);
            var signature = JSON.stringify(inputs.map(function (i) { return i.key; })) +
                '|' + micEnabled + '|' + studentAudioEnabled;
            if (signature === audioSignature) return;
            audioNodes.forEach(function (node) {
                try { node.disconnect(); } catch (e) { }
            });
            audioNodes = [];
            var failed = false;
            inputs.forEach(function (input) {
                try {
                    var node;
                    if (input.stream) {
                        var tracks = liveAudio(input.stream);
                        if (!tracks.length) return;
                        node = audioCtx.createMediaStreamSource(new MediaStream(tracks));
                    } else {
                        var el = input.element;
                        if (el.__presentAudio && el.__presentAudio.destination) {
                            node = audioCtx.createMediaStreamSource(el.__presentAudio.destination.stream);
                        } else {
                            if (el.__recordAudio && el.__recordAudio.context === audioCtx) {
                                node = el.__recordAudio.source;
                            } else {
                                node = audioCtx.createMediaElementSource(el);
                                el.__recordAudio = {context: audioCtx, source: node};
                                elementAudio.push(el);
                            }
                        }
                    }
                    node.connect(audioDestination);
                    audioNodes.push(node);
                } catch (e) {
                    // One unsupported element must not silence microphones or
                    // other participants.  Leave the signature dirty so the
                    // periodic audio pass retries a temporarily unavailable
                    // element instead of silently losing its sound forever.
                    failed = true;
                    console.warn('Could not add class recording audio input', e);
                }
            });
            audioSignature = failed ? '' : signature;
            resumeAudio();
        }

        function finishStart(value) {
            if (startTimer) {
                clearTimeout(startTimer);
                startTimer = null;
            }
            var resolve = startResolve;
            startResolve = null;
            startPromise = null;
            if (resolve) resolve(value);
        }

        function upstreamFailed(s, message) {
            if (upstream !== s) return;
            release(false);
            if (api.upstreamFailed) api.upstreamFailed(message);
            else error(message);
        }

        function release(stopUpstream) {
            // A stop/reconnect can happen while the first offer is still in
            // flight.  Resolve that start as cancelled so its caller never
            // remains pending or mistakes it for a successful recording.
            if (startTimer) { clearTimeout(startTimer); startTimer = null; }
            if (startResolve) finishStart(false);
            var old = upstream;
            upstream = null;
            if (drawTimer) { clearInterval(drawTimer); drawTimer = null; }
            if (audioTimer) { clearInterval(audioTimer); audioTimer = null; }
            if (masterStream) {
                try { masterStream.getTracks().forEach(function (t) { t.stop(); }); } catch (e) { }
            }
            audioNodes.forEach(function (node) { try { node.disconnect(); } catch (e) { } });
            audioNodes = [];
            if (audioDestination) {
                try { audioDestination.disconnect(); } catch (e) { }
            }
            // A MediaElementAudioSourceNode belongs to one AudioContext for
            // the lifetime of its element.  Keep the context and those source
            // nodes alive across stop/start cycles; disconnecting them above
            // is enough to silence the old master.  Closing the context here
            // would make the next recording unable to capture board videos.
            Object.keys(mediaElements).forEach(function (id) {
                try { mediaElements[id].srcObject = null; } catch (e) { }
            });
            mediaElements = {};
            audioDestination = null; masterStream = null;
            masterCanvas = null; masterCtx = null; boardCanvas = null; boardCtx = null; capture = null;
            audioSignature = ''; panelSignature = '';
            if (stopUpstream && old) {
                try { old.close(); } catch (e) { }
            }
        }

        function start() {
            if (upstream) return Promise.resolve(true);
            if (startPromise) return startPromise;
            if (!api.sc || !api.joined || !api.canRecord || !api.manager ||
                    !api.sc() || !api.joined() || !api.canRecord() || !api.manager()) {
                return Promise.resolve(false);
            }
            var resolveStart, promise = new Promise(function (resolve) {
                resolveStart = resolve;
            });
            startPromise = promise;
            startResolve = resolveStart;
            audioWarningShown = false;
            try {
                if (!document.createElement('canvas').captureStream) {
                    throw new Error('canvas capture is not supported');
                }
                var AudioContext = window.AudioContext || window.webkitAudioContext;
                if (!AudioContext) throw new Error('WebAudio is not supported');
                masterCanvas = document.createElement('canvas');
                masterCanvas.width = W; masterCanvas.height = H;
                masterCtx = masterCanvas.getContext('2d');
                boardCanvas = document.createElement('canvas');
                boardCanvas.width = W; boardCanvas.height = H;
                boardCtx = boardCanvas.getContext('2d');
                capture = masterCanvas.captureStream(FPS);
                if (!audioCtx || audioCtx.state === 'closed') {
                    audioCtx = new AudioContext();
                    // The old context cannot be reused by media elements.
                    elementAudio.forEach(function (el) { el.__recordAudio = null; });
                    elementAudio = [];
                }
                audioDestination = audioCtx.createMediaStreamDestination();
                masterStream = new MediaStream();
                capture.getVideoTracks().forEach(function (t) { masterStream.addTrack(t); });
                audioDestination.stream.getAudioTracks().forEach(function (t) { masterStream.addTrack(t); });
                if (!masterStream.getVideoTracks().length || !masterStream.getAudioTracks().length) {
                    throw new Error('could not create audio/video tracks');
                }
                var s = api.sc().newUpStream('classrecording');
                s.label = 'classrecording';
                upstream = s;
                // Do not resolve start merely because tracks were added: the
                // server must have accepted the offer before the caller starts
                // Galene's raw recording, otherwise the first raw-only segment
                // would be missing from the final all-source timeline.
                s.onnegotiationcompleted = function () {
                    if (upstream !== s || !startResolve) return;
                    if (audioCtx.state !== 'running') {
                        resumeAudio().then(function (ok) {
                            if (upstream !== s || !startResolve) return;
                            if (!ok) {
                                release(true);
                                error('صدای ضبط بدون اجازهٔ مرورگر شروع نمی‌شود.');
                            } else {
                                finishStart(true);
                            }
                        });
                    } else {
                        finishStart(true);
                    }
                };
                s.onclose = function () {
                    upstreamFailed(s, 'استریم یکپارچهٔ ضبط از کلاس جدا شد.');
                };
                s.onerror = function (e) {
                    console.error('Class recording upstream', e);
                    upstreamFailed(s, 'اتصال استریم یکپارچهٔ ضبط ناموفق بود.');
                };
                s.setStream(masterStream);
                masterStream.getTracks().forEach(function (track) {
                    try { s.pc.addTransceiver(track, {direction: 'sendonly', streams: [masterStream]}); }
                    catch (e) { s.pc.addTrack(track, masterStream); }
                });
                draw();
                var all = collectSources();
                syncAudio(all, all.filter(function (x) { return isEnabled(x.id) && x.available; }));
                drawTimer = setInterval(draw, 1000 / FPS);
                audioTimer = setInterval(function () {
                    var sources = collectSources();
                    syncAudio(sources, sources.filter(function (x) { return isEnabled(x.id) && x.available; }));
                    refreshPanel();
                }, 700);
                wireAudioGesture();
                resumeAudio();
                refreshPanel();
                if (startResolve) {
                    startTimer = setTimeout(function () {
                        if (upstream === s && startResolve) {
                            release(true);
                            error('تأیید اتصال استریم یکپارچهٔ ضبط دریافت نشد.');
                        }
                    }, 15000);
                }
                return promise;
            } catch (e) {
                release(true);
                console.error('Could not start class recording compositor', e);
                error('ضبط یکپارچه در این مرورگر پشتیبانی نمی‌شود یا اجازهٔ رسانه داده نشد.');
                return promise;
            }
        }

        function stop(options) {
            release(true);
            if (!options || !options.preserve) panelSignature = '';
            refreshPanel();
        }

        function mediaChanged() {
            if (upstream) {
                draw();
                var all = collectSources();
                syncAudio(all, all.filter(function (s) { return isEnabled(s.id) && s.available; }));
            }
            // The panel is useful before recording as well: a camera or a
            // screenshare may appear while the teacher is choosing sources.
            refreshPanel();
        }

        function availableEnabledCount(sources, exceptId) {
            return sources.filter(function (s) {
                return s.id !== exceptId && s.available && isEnabled(s.id);
            }).length;
        }

        function wirePanel() {
            if (wiredPanel || typeof document === 'undefined') return;
            var modal = document.getElementById('recordingSourcesModal');
            if (!modal) return;
            wiredPanel = true;
            modal.querySelectorAll('[data-recording-sources-close]').forEach(function (b) {
                b.addEventListener('click', function () { modal.hidden = true; });
            });
            modal.addEventListener('click', function (e) {
                if (e.target === modal) modal.hidden = true;
            });
            var list = document.getElementById('recordingSourcesList');
            if (list) {
                function toggleSource(id, requested) {
                    var sources = collectSources();
                    var source = sources.filter(function (s) { return s.id === id; })[0];
                    if (!source) return;
                    var value = typeof requested === 'boolean' ? requested : !isEnabled(id);
                    var enabledCount = sources.filter(function (s) { return isEnabled(s.id); }).length;
                    if (!value && enabledCount < 2) {
                        error('حداقل یک منبع «نمایش در ضبط» باید فعال بماند.');
                        refreshPanel(true);
                        return;
                    }
                    if (!value && source.available && availableEnabledCount(sources, id) < 1) {
                        error('حداقل یک منبع «نمایش در ضبط» باید فعال بماند.');
                        refreshPanel(true);
                        return;
                    }
                    setEnabled(id, value);
                    if (!value && mainId === id) mainId = null;
                    audioSignature = '';
                    draw(); mediaChanged(); refreshPanel(true);
                }
                // Keep the change handler for assistive technologies that
                // synthesize checkbox events, while the visible control below
                // is a real button as requested by the teacher.
                list.addEventListener('change', function (e) {
                    var input = e.target;
                    if (!input || !input.hasAttribute('data-record-source')) return;
                    toggleSource(input.getAttribute('data-record-source'), !!input.checked);
                });
                list.addEventListener('click', function (e) {
                    var toggle = e.target.closest ? e.target.closest('[data-record-source-toggle]') : null;
                    if (toggle) {
                        toggleSource(toggle.getAttribute('data-record-source-toggle'));
                        return;
                    }
                    var button = e.target.closest ? e.target.closest('[data-record-main]') : null;
                    if (!button) return;
                    var id = button.getAttribute('data-record-main');
                    mainId = mainId === id ? null : id;
                    if (mainId && !isEnabled(id)) setEnabled(id, true);
                    audioSignature = '';
                    draw(); mediaChanged(); refreshPanel(true);
                });
            }
            var auto = document.getElementById('recordingSourcesAuto');
            if (auto) auto.addEventListener('click', function () {
                mainId = null; draw(); mediaChanged(); refreshPanel(true);
            });
            var mic = document.getElementById('recordingMicEnabled');
            if (mic) mic.addEventListener('change', function () {
                micEnabled = !!mic.checked; audioSignature = ''; mediaChanged(); refreshPanel(true);
            });
            var students = document.getElementById('recordingStudentAudio');
            if (students) students.addEventListener('change', function () {
                studentAudioEnabled = !!students.checked; audioSignature = ''; mediaChanged(); refreshPanel(true);
            });
        }

        function refreshPanel(force) {
            if (typeof document === 'undefined') return;
            wirePanel();
            var modal = document.getElementById('recordingSourcesModal');
            if (!modal || modal.hidden) return;
            var list = document.getElementById('recordingSourcesList');
            if (!list) return;
            var sources = collectSources();
            var signature = JSON.stringify(sources.map(function (s) {
                return [s.id, s.label, s.available, isEnabled(s.id)];
            })) + '|' + mainId + '|' + micEnabled + '|' + studentAudioEnabled;
            if (!force && signature === panelSignature) return;
            panelSignature = signature;
            list.innerHTML = '';
            sources.forEach(function (s) {
                var row = document.createElement('div');
                row.className = 'recording-source-row';
                var sourceInfo = document.createElement('div');
                sourceInfo.className = 'recording-source-check';
                var text = document.createElement('span');
                var title = document.createElement('b');
                title.textContent = s.label;
                var status = document.createElement('small');
                status.textContent = s.available ? 'منبع فعال و در دسترس' : 'فعلاً بدون تصویر';
                text.appendChild(title); text.appendChild(status);
                sourceInfo.appendChild(text);
                var toggle = document.createElement('button');
                toggle.type = 'button';
                toggle.className = 'btn small recording-source-toggle';
                toggle.setAttribute('data-record-source-toggle', s.id);
                toggle.setAttribute('aria-pressed', isEnabled(s.id) ? 'true' : 'false');
                toggle.setAttribute('aria-label', 'نمایش در ضبط: ' + s.label);
                toggle.textContent = 'نمایش در ضبط: ' + (isEnabled(s.id) ? 'فعال' : 'خاموش');
                sourceInfo.appendChild(toggle);
                var main = document.createElement('button');
                main.type = 'button';
                main.className = 'btn small secondary recording-main-button';
                main.setAttribute('data-record-main', s.id);
                main.setAttribute('aria-pressed', mainId === s.id ? 'true' : 'false');
                main.textContent = mainId === s.id ? 'قاب اصلی انتخاب شده' : 'انتخاب قاب اصلی';
                row.appendChild(sourceInfo); row.appendChild(main);
                list.appendChild(row);
            });
            var mic = document.getElementById('recordingMicEnabled');
            if (mic) mic.checked = micEnabled;
            var students = document.getElementById('recordingStudentAudio');
            if (students) students.checked = studentAudioEnabled;
        }

        function openPanel() {
            if (typeof document === 'undefined') return;
            wirePanel();
            var modal = document.getElementById('recordingSourcesModal');
            if (!modal) return;
            modal.hidden = false;
            panelSignature = '';
            refreshPanel(true);
        }

        return {
            start: start, stop: stop, mediaChanged: mediaChanged,
            openPanel: openPanel, refreshPanel: refreshPanel,
            getSources: collectSources, draw: draw,
            planLayout: planLayout
        };
    }

    return {create: create, planLayout: planLayout};
}));
