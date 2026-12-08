/* VHS unified navigation behaviour: dropdowns, mobile burger, keyboard */
(function () {
  if (!window.toggleFullscreen) {
    window.toggleFullscreen = function () {
      var root = document.documentElement;
      if (!document.fullscreenElement) {
        var request = root.requestFullscreen || root.webkitRequestFullscreen || root.msRequestFullscreen;
        if (request) {
          try { request.call(root); } catch (error) {}
        }
      } else {
        var exit = document.exitFullscreen || document.webkitExitFullscreen || document.msExitFullscreen;
        if (exit) {
          try { exit.call(document); } catch (error) {}
        }
      }
    };
  }

  function ready(fn) {
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', fn);
    } else {
      fn();
    }
  }

  ready(function () {
    var header = document.querySelector('header.vhs-topbar');
    if (!header) return;

    var burger = header.querySelector('.vhs-burger');
    if (burger) {
      burger.addEventListener('click', function () {
        var open = header.classList.toggle('open');
        burger.setAttribute('aria-expanded', open ? 'true' : 'false');
      });
    }

    var dropdowns = Array.prototype.slice.call(header.querySelectorAll('.vhs-dropdown'));

    function closeAll(except) {
      dropdowns.forEach(function (item) {
        if (item !== except) {
          item.classList.remove('open');
          var btn = item.querySelector('.vhs-drop-btn');
          if (btn) btn.setAttribute('aria-expanded', 'false');
        }
      });
    }

    dropdowns.forEach(function (item) {
      var button = item.querySelector('.vhs-drop-btn');
      if (!button) return;
      button.setAttribute('aria-haspopup', 'true');
      button.setAttribute('aria-expanded', 'false');
      button.addEventListener('click', function (event) {
        event.preventDefault();
        event.stopPropagation();
        var open = !item.classList.contains('open');
        closeAll(item);
        item.classList.toggle('open', open);
        button.setAttribute('aria-expanded', open ? 'true' : 'false');
      });
      item.addEventListener('keydown', function (event) {
        if (event.key === 'Escape') {
          item.classList.remove('open');
          button.setAttribute('aria-expanded', 'false');
          button.focus();
        }
      });
    });

    document.addEventListener('click', function (event) {
      if (!header.contains(event.target)) {
        closeAll(null);
      }
    });

    document.addEventListener('keydown', function (event) {
      if (event.key === 'Escape') closeAll(null);
    });

    // Пометить активный пункт по URL, если шаблон не передал active
    var path = window.location.pathname;
    header.querySelectorAll('.vhs-menu a[href]').forEach(function (link) {
      try {
        var url = new URL(link.href, window.location.origin);
        if (url.origin !== window.location.origin) return;
        if (url.pathname === path && path !== '/') {
          link.classList.add('active');
          link.setAttribute('aria-current', 'page');
        }
      } catch (error) {}
    });
  });
})();
