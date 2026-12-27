// Portal helpers: heartbeat (attendance) + live presence polling.
(function () {
  var meta = document.querySelector('meta[name="class-id"]');
  if (!meta) return;
  var classId = meta.getAttribute('content');
  var hbSec = parseInt((document.querySelector('meta[name="heartbeat-seconds"]') || {}).content || '15', 10);
  if (isNaN(hbSec) || hbSec < 5) hbSec = 15;

  function heartbeat() {
    fetch('/api/classes/' + classId + '/heartbeat', {method: 'POST',
      headers: {'Content-Type': 'application/json'}, body: '{}'})
      .then(function (r) { if (!r.ok) throw new Error(r.status); renderPresence(); })
      .catch(function () {});
  }

  function renderPresence() {
    var el = document.getElementById('presence-list');
    if (!el) return;
    fetch('/api/classes/' + classId + '/presence')
      .then(function (r) { return r.json(); })
      .then(function (d) {
        el.innerHTML = d.members.map(function (m) {
          return '<div class="flex" style="justify-content:space-between;padding:6px 0;border-bottom:1px solid var(--line)">' +
            '<span><span class="online-dot' + (m.online ? ' live' : '') + '"></span> ' +
            escapeHtml(m.full_name || m.username) +
            ' <span class="badge">' + escapeHtml(m.role_label) + '</span></span>' +
            '<span class="muted">' + (m.status || (m.online ? 'آنلاین' : 'غایب/آفلاین')) + '</span></div>';
        }).join('');
      }).catch(function () {});
  }

  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
    });
  }

  heartbeat();
  setInterval(heartbeat, hbSec * 1000);
  // Presence list is small and the heartbeat already refreshes it when
  // visible; poll every 10s (not 5s), and immediately when the user
  // comes back to this tab (e.g. from the Galene tab).
  setInterval(renderPresence, 10000);
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden) { heartbeat(); setTimeout(renderPresence, 300); }
  });
  renderPresence();
})();
