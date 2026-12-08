/* VHS breadcrumbs: строятся по URL для каждого сервиса */
(function () {
  var MAPS = {
    streamer: {
      '/': 'Камеры',
      '/cameras': 'Камеры',
      '/operator': 'Оператор',
      '/archive': 'Архив',
      '/help': 'Справка',
      '/tv': 'Android TV',
      '/provisioning': 'Развёртывание',
      '/settings': 'Настройки',
      '/system': 'Система',
      '/system/network': 'Сеть',
      '/password': 'Пароль',
      '/settings/2fa': '2FA',
      '/streams/diagnostics': 'Диагностика',
      '/updates': 'Обновления',
      '/api/status': 'API'
    },
    viewer: {
      '/': 'Просмотр',
      '/events': 'События',
      '/analytics': 'Аналитика',
      '/integration': 'Интеграция',
      '/archive': 'Архив',
      '/hardware': 'Железо',
      '/monitoring': 'Мониторинг',
      '/system': 'Система',
      '/about': 'О программе'
    },
    security: {
      '/': 'Карта',
      '/mosaic': 'Мозаика',
      '/archive': 'Архив',
      '/resident': 'Житель',
      '/automation': 'Автоматизация',
      '/wizard': 'Мастер настройки',
      '/settings': 'Настройки',
      '/system': 'Система',
      '/about': 'О программе'
    }
  };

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
    var service = header.getAttribute('data-service') || '';
    var map = MAPS[service];
    if (!map) return;
    var path = window.location.pathname.replace(/\/+$/, '') || '/';
    // На верхнем уровне крошки не нужны — только для вложенных разделов.
    if (path === '/' || path.split('/').filter(Boolean).length < 2) return;

    var crumbs = [{title: 'Главная', href: '/'}];
    var parts = path.split('/').filter(Boolean);
    var accumulated = '';
    parts.forEach(function (part, index) {
      accumulated += '/' + part;
      var title = map[accumulated];
      if (!title && index === parts.length - 1) {
        title = map[path];
      }
      if (!title) return;
      crumbs.push({title: title, href: accumulated});
    });

    if (path === '/' && crumbs.length === 1) {
      crumbs.push({title: map['/'] || 'Главная', href: '/'});
    }

    // последний элемент — текущая страница, без ссылки
    if (crumbs.length > 1) crumbs.pop();
    crumbs.push({title: map[path] || document.title.split('—')[0].trim() || 'Страница', href: path});

    var nav = document.createElement('nav');
    nav.className = 'vhs-breadcrumbs';
    nav.setAttribute('aria-label', 'Навигационная цепочка');
    crumbs.forEach(function (crumb, index) {
      if (index > 0) {
        var sep = document.createElement('span');
        sep.className = 'sep';
        sep.textContent = '/';
        nav.appendChild(sep);
      }
      if (index === crumbs.length - 1) {
        var current = document.createElement('span');
        current.className = 'current';
        current.textContent = crumb.title;
        nav.appendChild(current);
      } else {
        var link = document.createElement('a');
        link.href = crumb.href;
        link.textContent = crumb.title;
        nav.appendChild(link);
      }
    });

    header.parentNode.insertBefore(nav, header.nextSibling);
  });
})();
