/* VHS PTZ — панель управления на плитке (Viewer / Security), как в Streamer */
(function () {
  function ready(fn) {
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', fn);
    } else {
      fn();
    }
  }

  function csrfToken() {
    var meta = document.querySelector('meta[name="csrf-token"]');
    return (meta && meta.content) || window.CSRF_TOKEN || '';
  }

  function cameraId(tile) {
    return tile.getAttribute('data-camera-id') || tile.getAttribute('data-ptz-id') || '';
  }

  async function send(camera, action, payload) {
    var response = await fetch('/api/ptz/' + encodeURIComponent(camera) + '/' + action, {
      method: 'POST',
      credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken()},
      body: JSON.stringify(payload || {})
    });
    var data = {};
    try { data = await response.json(); } catch (error) {}
    if (!response.ok || data.ok === false) {
      throw new Error(data.error || ('HTTP ' + response.status));
    }
    return data;
  }

  function buildPanel(tile, camera) {
    var panel = tile.querySelector('.vhs-ptz-panel');
    if (panel) return panel;
    panel = document.createElement('div');
    panel.className = 'vhs-ptz-panel';
    panel.innerHTML = ''
      + '<div class="vhs-ptz-head"><span>PTZ</span><button type="button" data-close>✕</button></div>'
      + '<div class="vhs-ptz-grid">'
      + '<button type="button" data-move="-1,1">↖</button>'
      + '<button type="button" data-move="0,1">↑</button>'
      + '<button type="button" data-move="1,1">↗</button>'
      + '<button type="button" data-move="-1,0">←</button>'
      + '<button type="button" class="vhs-ptz-home" data-home>⌂</button>'
      + '<button type="button" data-move="1,0">→</button>'
      + '<button type="button" data-move="-1,-1">↙</button>'
      + '<button type="button" data-move="0,-1">↓</button>'
      + '<button type="button" data-move="1,-1">↘</button>'
      + '</div>'
      + '<div class="vhs-ptz-zoom"><button type="button" data-zoom="1">＋</button><button type="button" data-zoom="-1">−</button></div>'
      + '<button type="button" class="vhs-ptz-stop" data-stop>Стоп</button>'
      + '<div class="vhs-ptz-status"></div>';
    panel.hidden = true;
    tile.appendChild(panel);
    panel.addEventListener('click', function (event) { event.stopPropagation(); });

    var status = panel.querySelector('.vhs-ptz-status');
    function setStatus(text) { status.textContent = text || ''; }
    function run(action, payload) {
      setStatus('команда…');
      send(camera, action, payload).then(function () { setStatus('выполнено'); })
        .catch(function (error) { setStatus('ошибка: ' + error.message); });
    }

    panel.querySelector('[data-close]').addEventListener('click', function () { panel.hidden = true; });
    panel.querySelector('[data-stop]').addEventListener('click', function () { run('stop', {}); });
    panel.querySelector('[data-home]').addEventListener('click', function () { run('home', {}); });
    panel.querySelectorAll('[data-move]').forEach(function (button) {
      button.addEventListener('click', function () {
        var parts = button.getAttribute('data-move').split(',');
        run('move', {x: Number(parts[0]), y: Number(parts[1]), duration: 0.4});
      });
    });
    panel.querySelectorAll('[data-zoom]').forEach(function (button) {
      button.addEventListener('click', function () {
        run('move', {zoom: Number(button.getAttribute('data-zoom')), duration: 0.4});
      });
    });
    return panel;
  }

  function toggle(tile, button) {
    if (!button.classList.contains('available')) return;
    var camera = cameraId(tile);
    if (!camera) return;
    var panel = buildPanel(tile, camera);
    panel.hidden = !panel.hidden;
  }

  async function ensureSecurityButtons() {
    var header = document.querySelector('header.vhs-topbar');
    if (!header || header.getAttribute('data-service') !== 'security') return;
    var tiles = Array.prototype.slice.call(document.querySelectorAll('.mosaic-tile[data-ptz-id]'));
    if (!tiles.length) return;
    var caps = {};
    try {
      var response = await fetch('/api/ptz/capabilities', {credentials: 'same-origin'});
      if (response.ok) {
        var data = await response.json();
        caps = data.cameras || {};
      }
    } catch (error) { return; }
    tiles.forEach(function (tile) {
      var id = tile.getAttribute('data-ptz-id');
      if (!id || !caps[id]) return;
      if (tile.querySelector('.mosaic-ptz-btn')) return;
      var button = document.createElement('button');
      button.type = 'button';
      button.className = 'mosaic-ptz-btn available';
      button.title = 'PTZ-управление';
      button.textContent = 'PTZ';
      tile.appendChild(button);
    });
  }

  ready(function () {
    var header = document.querySelector('header.vhs-topbar');
    var service = header ? header.getAttribute('data-service') : '';
    if (service === 'streamer') return;  // у Streamer своя панель

    ensureSecurityButtons();
    setTimeout(ensureSecurityButtons, 1500);
    setTimeout(ensureSecurityButtons, 4000);

    document.addEventListener('click', function (event) {
      var button = event.target.closest('.cam-ptz-btn, .mosaic-ptz-btn');
      if (!button) return;
      var tile = button.closest('.cam-cell, .mosaic-tile');
      if (!tile) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      toggle(tile, button);
    }, true);
  });
})();
