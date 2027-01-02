(function () {
  'use strict';
  var root = document.documentElement;
  var toggle = document.getElementById('theme-toggle');
  function applyTheme(theme) {
    root.setAttribute('data-theme', theme);
    try { localStorage.setItem('belentani-theme', theme); } catch (e) {}
    if (toggle) toggle.textContent = theme === 'light' ? 'Oscuro' : 'Claro';
  }
  var stored = null;
  try { stored = localStorage.getItem('belentani-theme'); } catch (e) {}
  if (stored === 'light' || stored === 'dark') applyTheme(stored);
  else applyTheme(window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark');
  if (toggle) toggle.addEventListener('click', function () {
    applyTheme(root.getAttribute('data-theme') === 'light' ? 'dark' : 'light');
  });
  var canvas = document.getElementById('hero-canvas');
  var reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  if (canvas) {
    if (reduce || !window.initHeroShader) canvas.style.background = 'linear-gradient(135deg, #0ea5e9, #7c3aed)';
    else {
      try { window.initHeroShader('hero-canvas', '#0ea5e9', '#7c3aed'); }
      catch (e) { canvas.style.background = 'linear-gradient(135deg, #0ea5e9, #7c3aed)'; }
    }
  }
  var copy = document.querySelector('[data-copy]');
  if (copy) copy.addEventListener('click', function () {
    var text = copy.getAttribute('data-copy') || '';
    function done() {
      var original = copy.textContent;
      copy.textContent = 'Ruta copiada';
      window.setTimeout(function () { copy.textContent = original; }, 1600);
    }
    if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(text).then(done).catch(function () {});
    else {
      var area = document.createElement('textarea');
      area.value = text; area.setAttribute('readonly', ''); area.style.position = 'fixed'; area.style.opacity = '0';
      document.body.appendChild(area); area.select();
      try { document.execCommand('copy'); done(); } catch (e) {}
      document.body.removeChild(area);
    }
  });
})();
