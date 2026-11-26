'use strict';
// Тема до первой отрисовки (подключён в <head> без defer): auto | light | dark в localStorage.
// auto — без атрибута, решает prefers-color-scheme. Отдельный файл: CSP не пускает inline-скрипты.
(function () {
  const BG = { light: '#f7f5ef', dark: '#1f1e1c' };
  function apply(mode) {
    const root = document.documentElement;
    if (mode === 'light' || mode === 'dark') root.setAttribute('data-theme', mode);
    else root.removeAttribute('data-theme');
    // цвет системной панели браузера — под выбранную тему
    const dark = mode === 'dark' || (mode !== 'light' && matchMedia('(prefers-color-scheme: dark)').matches);
    document.querySelectorAll('meta[name="theme-color"]').forEach((m) => {
      m.setAttribute('content', dark ? BG.dark : BG.light);
      m.removeAttribute('media');
    });
  }
  let mode = 'auto';
  try { mode = localStorage.getItem('ccw_theme') || 'auto'; } catch (_) { /* приватный режим */ }
  apply(mode);
  window.ccwTheme = {
    get: () => mode,
    set(next) {
      mode = next;
      try { localStorage.setItem('ccw_theme', next); } catch (_) { /* ничего */ }
      apply(next);
    },
  };
  matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => apply(mode));
})();
