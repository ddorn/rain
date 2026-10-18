/* rain settings: live ranking curves, and a run status that updates itself. */
(function () {
  'use strict';

  /* --- ranking curves ----------------------------------------------------- */

  var chart = document.getElementById('rankchart');
  var gravityInput = document.getElementById('gravity');

  if (chart && gravityInput) {
    var geom = JSON.parse(chart.dataset.geom);
    var lines = chart.querySelectorAll('polyline[data-adj]');
    var yticks = chart.querySelectorAll('.ytick');
    var priorities = geom.priorities;

    // Mirrors rain.db._score / charts.ranking_curve() on the server.
    var score = function (adj, ageHours, g) {
      return adj / Math.pow(Math.max(0, ageHours) + 2, g);
    };

    var redraw = function () {
      var g = parseFloat(gravityInput.value);
      if (!isFinite(g) || g < 0) g = 1.8;
      var n = geom.samples;
      var span = geom.spanHours;

      var hi = Math.log(score(Math.max.apply(null, priorities), 0, g)) / Math.LN10;
      var lo = Math.log(score(Math.min.apply(null, priorities), span, g)) / Math.LN10;
      if (hi - lo < 1e-9) { hi += 0.5; lo -= 0.5; }

      var yFor = function (v) {
        var frac = (Math.log(Math.max(v, 1e-12)) / Math.LN10 - lo) / (hi - lo);
        return geom.padT + geom.plotH - Math.max(0, Math.min(1, frac)) * geom.plotH;
      };

      lines.forEach(function (line) {
        var adj = parseFloat(line.dataset.adj);
        var pts = [];
        for (var i = 0; i <= n; i++) {
          var x = geom.padL + geom.plotW * i / n;
          pts.push(x.toFixed(1) + ',' + yFor(score(adj, span * i / n, g)).toFixed(1));
        }
        line.setAttribute('points', pts.join(' '));
      });

      // Same order the server emits them in: bottom of the axis first.
      var fracs = [0, 0.5, 1];
      yticks.forEach(function (t, i) {
        if (fracs[i] === undefined) return;
        var value = Math.pow(10, lo + fracs[i] * (hi - lo));
        t.textContent = String(parseFloat(value.toPrecision(2)));
      });
    };

    gravityInput.addEventListener('input', redraw);
    gravityInput.addEventListener('change', redraw);
    redraw();
  }

  /* --- live run status ---------------------------------------------------- */

  var healthline = document.getElementById('healthline');
  if (!healthline) return;

  var label = document.getElementById('healthlabel');
  var dot = document.getElementById('healthdot');
  var progress = document.getElementById('runprogress');
  var runbtn = document.getElementById('runbtn');
  var polling = false;

  function fmtElapsed(seconds) {
    if (!seconds && seconds !== 0) return '';
    var m = Math.floor(seconds / 60), s = seconds % 60;
    return m ? m + 'm ' + s + 's' : s + 's';
  }

  var sawRunning = false;
  var waited = 0;

  function finish() {
    // Land on a clean URL so a reload cannot re-trigger the "just started" path.
    window.location.replace('/settings#health');
  }

  function poll() {
    fetch('/api/run-status', {cache: 'no-store'})
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (d.running) {
          sawRunning = true;
          if (label) label.textContent = 'Running';
          if (dot) dot.className = 'dot running';
          if (progress) {
            progress.hidden = false;
            progress.textContent = d.progress + '  ·  ' + fmtElapsed(d.elapsed_s)
              + '  ·  ' + d.droplets + ' droplets';
          }
          setTimeout(poll, 4000);
          return;
        }
        if (sawRunning) { finish(); return; }
        // The row may not exist yet: the job is still starting up. Wait a little.
        if (waited++ < 10) { setTimeout(poll, 1500); return; }
        if (runbtn) { runbtn.disabled = false; runbtn.textContent = 'Run pipeline now'; }
        if (progress) { progress.hidden = true; }
        polling = false;
      })
      .catch(function () { setTimeout(poll, 8000); });
  }

  function startPolling() {
    if (polling) return;
    polling = true;
    if (label) label.textContent = 'Running';
    if (dot) dot.className = 'dot running';
    if (runbtn) { runbtn.disabled = true; runbtn.textContent = 'Running…'; }
    setTimeout(poll, 1200);
  }

  if (healthline.dataset.running === '1'
      || window.location.search.indexOf('saved=run') !== -1) {
    startPolling();
  }

  // Clicking "Run pipeline now" posts and navigates back here; show the running state
  // immediately rather than waiting for the next render.
  var runForm = document.querySelector('form[action="/settings/run"]');
  if (runForm) {
    runForm.addEventListener('submit', function () {
      if (runbtn) { runbtn.disabled = true; runbtn.textContent = 'Starting…'; }
    });
  }
})();
