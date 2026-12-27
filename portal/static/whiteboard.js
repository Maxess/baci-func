// Interactive whiteboard: draws over the presented book/PDF/image/video.
//
// Strokes are stored server-side (normalized 0..1000 coordinates), so all
// participants stay in sync by polling. Sync is incremental (delta):
// clients send last_seq/bg_version/stroke_gen and only receive new
// strokes — or a tiny {"changed": false} — instead of the whole board.
// Only the teacher (or admin) draws by default; students can draw when
// allow_student_draw=1.
(function () {
  var canvas = document.getElementById('boardCanvas');
  var host = document.getElementById('boardWrap');
  if (!canvas || !host) return;
  var classId = host.getAttribute('data-class-id');
  var canDraw = host.getAttribute('data-can-draw') === '1';
  var ctx = canvas.getContext('2d');
  var strokes = [];
  var drawing = null;
  // Delta-sync state: -1 means "no snapshot yet" (forces a full fetch).
  var lastSeq = -1, bgVersion = -1, strokeGen = -1;

  function resize() {
    var r = host.getBoundingClientRect();
    canvas.width = Math.max(300, Math.round(r.width));
    canvas.height = Math.max(300, Math.round(r.height));
    redraw();
  }

  function drawStroke(s) {
    if (!s.points || !s.points.length) return;
    ctx.strokeStyle = s.color || '#dc2626';
    ctx.lineWidth = s.width || 3;
    ctx.lineCap = 'round'; ctx.lineJoin = 'round';
    ctx.beginPath();
    s.points.forEach(function (p, i) {
      var x = p[0] / 1000 * canvas.width, y = p[1] / 1000 * canvas.height;
      if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
    });
    ctx.stroke();
  }

  function redraw() {
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    strokes.forEach(drawStroke);
    if (drawing) drawStroke(drawing);
  }

  function poll() {
    var url = '/api/classes/' + classId + '/whiteboard?since_seq=' + lastSeq +
              '&bg_version=' + bgVersion + '&stroke_gen=' + strokeGen;
    return fetch(url)
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d.changed) return;
        if (d.full) {
          strokes = d.strokes || [];
          var bg = document.getElementById('boardBg');
          if (bg && d.background_html !== undefined) bg.innerHTML = d.background_html;
        } else {
          strokes = strokes.concat(d.strokes || []);
        }
        lastSeq = d.last_seq; bgVersion = d.bg_version; strokeGen = d.stroke_gen;
        redraw();
      }).catch(function () {});
  }

  function schedulePoll() {
    // Visible tab: fresh board. Hidden tab (student is in the Galene
    // tab): poll rarely to save server + battery, catch up on return.
    var delay = document.hidden ? 10000 : 2500;
    setTimeout(function () { poll().then(schedulePoll); }, delay);
  }

  function pos(e) {
    var r = canvas.getBoundingClientRect();
    return [Math.round((e.clientX - r.left) / r.width * 1000),
            Math.round((e.clientY - r.top) / r.height * 1000)];
  }

  if (canDraw) {
    var toggleBtn = document.getElementById('toggleDraw');
    if (toggleBtn) toggleBtn.addEventListener('click', function () {
      var off = canvas.style.pointerEvents !== 'none';
      canvas.style.pointerEvents = off ? 'none' : 'auto';
      canvas.style.cursor = off ? 'default' : 'crosshair';
      toggleBtn.textContent = off
        ? '✏️ حالت قلم (نوشتن روی فایل)'
        : '🖱️ تعامل با فایل (اسکرول PDF / کنترل فیلم)';
      if (off) { drawing = null; redraw(); }
    });
    canvas.addEventListener('pointerdown', function (e) {
      canvas.setPointerCapture(e.pointerId);
      var color = (document.getElementById('brushColor') || {}).value || '#dc2626';
      var width = parseInt((document.getElementById('brushSize') || {}).value || '3', 10);
      drawing = {color: color, width: width, points: [pos(e)]};
      redraw();
    });
    canvas.addEventListener('pointermove', function (e) {
      if (!drawing) return;
      drawing.points.push(pos(e));
      if (drawing.points.length > 500) drawing.points.shift();
      redraw();
    });
    canvas.addEventListener('pointerup', function () {
      if (!drawing || drawing.points.length < 2) { drawing = null; redraw(); return; }
      var done = drawing; drawing = null; redraw();
      fetch('/api/classes/' + classId + '/whiteboard/stroke', {method: 'POST',
        headers: {'Content-Type': 'application/json'}, body: JSON.stringify(done)})
        .then(function (r) { return r.json(); })
        .then(function (d) {
          if (d && d.seq) { strokes.push(Object.assign({}, done, {seq: d.seq})); lastSeq = d.seq; }
          redraw(); poll();
        });
    });

    var clearBtn = document.getElementById('clearBoard');
    if (clearBtn) clearBtn.addEventListener('click', function () {
      if (!confirm('همه نوشته‌های تخته پاک شود؟')) return;
      fetch('/api/classes/' + classId + '/whiteboard/clear', {method: 'POST'}).then(function () {
        strokes = []; strokeGen = -1; lastSeq = -1; redraw(); poll();
      });
    });

    var bgSel = document.getElementById('backgroundBook');
    var bgBtn = document.getElementById('setBackground');
    if (bgBtn && bgSel) bgBtn.addEventListener('click', function () {
      fetch('/api/classes/' + classId + '/whiteboard/background', {method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({book_id: bgSel.value || null})})
        .then(function () { bgVersion = -1; poll(); });
    });
  }

  window.addEventListener('resize', resize);
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden) poll();
  });
  resize(); poll().then(schedulePoll);
})();
