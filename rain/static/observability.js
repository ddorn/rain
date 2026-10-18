/* rain observability: preview the feed order under other ranking parameters. */
(function () {
  'use strict';

  var saved = window.OBS || {g: 1.8, sf: 0.3, df: 0.6};
  var inputs = {g: document.getElementById('g'), sf: document.getElementById('sf'),
                df: document.getElementById('df')};
  var outs = {g: document.getElementById('g-out'), sf: document.getElementById('sf-out'),
              df: document.getElementById('df-out')};
  var tbody = document.querySelector('#order tbody');
  var strip = document.getElementById('strip');
  var applyBtn = document.getElementById('apply');
  var revertBtn = document.getElementById('revert');
  var note = document.getElementById('sandbox-note');
  var moreBtn = document.getElementById('more');
  if (!tbody || !inputs.g) return;

  var LIMIT = 150;
  var showAll = false;
  var rows = [];
  var timer = null;
  var seq = 0;

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"]/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c];
    });
  }

  function savedDaysAgo(stamp) {
    if (!stamp) return 9999;
    var t = Date.parse(stamp.replace(' ', 'T'));
    if (!isFinite(t)) return 9999;
    return (Date.now() - t) / 86400000;
  }

  function ageClass(days) {
    if (days < 1) return 'a0';
    if (days <= 3) return 'a1';
    if (days <= 7) return 'a2';
    if (days <= 30) return 'a3';
    return 'a4';
  }

  function fmtScore(v) {
    if (!v) return '0';
    return v >= 0.01 ? v.toFixed(3) : v.toExponential(1);
  }

  function fmtAge(h) {
    return h < 48 ? Math.round(h) + 'h' : Math.round(h / 24) + 'd';
  }

  function current() {
    return {g: parseFloat(inputs.g.value), sf: parseFloat(inputs.sf.value),
            df: parseFloat(inputs.df.value)};
  }

  function dirty() {
    var c = current();
    return Math.abs(c.g - saved.g) > 1e-9 || Math.abs(c.sf - saved.sf) > 1e-9
      || Math.abs(c.df - saved.df) > 1e-9;
  }

  function render() {
    var changed = dirty();
    var moved = 0;
    rows.forEach(function (r) { if (r.now !== null && r.now !== r.pos) moved++; });

    // The strip shows the whole feed at once: the quickest read of whether new
    // material is actually at the top.
    strip.innerHTML = rows.map(function (r) {
      return '<a href="#o-' + r.id + '" class="' + ageClass(savedDaysAgo(r.saved)) + '" title="#'
        + (r.pos + 1) + ' · ' + esc(r.title) + ' — ' + esc(r.source) + ' (saved '
        + esc(r.saved.slice(0, 10)) + ')"></a>';
    }).join('');

    var shown = showAll ? rows : rows.slice(0, LIMIT);
    tbody.innerHTML = shown.map(function (r) {
      var delta = '';
      if (changed && r.now !== null && r.now !== undefined && r.now !== r.pos) {
        var d = r.now - r.pos;
        delta = '<span class="' + (d > 0 ? 'up' : 'down') + '">' + (d > 0 ? '▲' : '▼')
          + Math.abs(d) + '</span>';
      }
      return '<tr id="o-' + r.id + '"><td>' + (r.pos + 1) + '</td><td class="delta">' + delta
        + '</td><td class="entry">' + esc(r.title)
        + (r.rank > 1 ? ' <span class="muted small">(' + r.rank + ')</span>' : '')
        + '</td><td class="small">' + (r.kind === 'block' ? '<span class="pill">#rain</span> ' : '')
        + esc(r.source).slice(0, 70) + (r.host ? ' <span class="muted">' + esc(r.host) + '</span>' : '')
        + '</td><td class="nowrap"><i class="sw ' + ageClass(savedDaysAgo(r.saved)) + '"></i>'
        + esc(r.saved.slice(5, 10)) + '</td><td>' + fmtAge(r.age_h) + '</td><td>' + r.adj
        + '</td><td class="num">' + fmtScore(r.score) + '</td><td class="num">'
        + fmtScore(r.eff) + '</td></tr>';
    }).join('') || '<tr><td colspan="9" class="muted">the feed is empty</td></tr>';

    moreBtn.hidden = showAll || rows.length <= LIMIT;
    moreBtn.textContent = 'Show all ' + rows.length;
    applyBtn.disabled = !changed;
    revertBtn.disabled = !changed;
    note.textContent = changed ? moved + ' of ' + rows.length + ' droplets move' : '';
  }

  function load() {
    var c = current();
    var mine = ++seq;
    fetch('/api/observability/order?g=' + c.g + '&sf=' + c.sf + '&df=' + c.df,
          {cache: 'no-store'})
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (mine !== seq) return;  // a newer slider position already asked
        rows = d.rows || [];
        render();
      })
      .catch(function () { note.textContent = 'could not load the preview'; });
  }

  function onInput() {
    Object.keys(inputs).forEach(function (k) { outs[k].textContent = inputs[k].value; });
    clearTimeout(timer);
    timer = setTimeout(load, 180);
  }

  Object.keys(inputs).forEach(function (k) { inputs[k].addEventListener('input', onInput); });
  revertBtn.addEventListener('click', function () {
    inputs.g.value = saved.g; inputs.sf.value = saved.sf; inputs.df.value = saved.df;
    onInput();
  });
  moreBtn.addEventListener('click', function () { showAll = true; render(); });
  load();
})();
