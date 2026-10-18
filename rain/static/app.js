/* rain feed: expand, next-from-source, infinite scroll, instant search. */
(function () {
  'use strict';

  var state = {
    loaded: (window.RAIN && window.RAIN.pageSize && window.RAIN.loaded) || 0,
    version: (window.RAIN && window.RAIN.version) || '',
    pageSize: (window.RAIN && window.RAIN.pageSize) || 25,
    exhausted: false,
    fetching: false,
    searching: false
  };

  var feed = document.getElementById('feed');
  var results = document.getElementById('results');
  var loading = document.getElementById('loading');
  var sentinel = document.getElementById('sentinel');
  var input = document.getElementById('q');
  var clearBtn = document.getElementById('qclear');
  var searchStatus = document.getElementById('searchstatus');

  var SVG = {
    chevron: '<path d="M6 9l6 6 6-6"/>',
    ext: '<path d="M14 4h6v6"/><path d="M20 4l-9 9"/><path d="M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/>',
    lines: '<path d="M4 6h16"/><path d="M4 12h16"/><path d="M4 18h10"/>',
    info: '<circle cx="12" cy="12" r="8.5"/><path d="M12 11v5"/><path d="M12 8h.01"/>',
    arrow: '<path d="M4 12h14"/><path d="M13 7l5 5-5 5"/>',
    undo: '<path d="M3 12a9 9 0 1 1 3 6.7"/><path d="M3 20v-5h5"/>',
    eyeoff: '<path d="M3 3l18 18"/><path d="M10.6 5.1A9.6 9.6 0 0 1 12 5c5 0 9 4.5 9 7a12 12 0 0 1-2.4 3.6"/><path d="M6.3 7.6A12.7 12.7 0 0 0 3 12c0 2.5 4 7 9 7a9.7 9.7 0 0 0 3.9-.8"/><path d="M9.9 9.9a3 3 0 0 0 4.2 4.2"/>'
  };

  /* How long a droplet must stay expanded and on screen to count as read. */
  var READ_DWELL_MS = 2000;

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = text;
    return n;
  }

  function icon(paths) {
    var svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('aria-hidden', 'true');
    svg.innerHTML = paths;
    return svg;
  }

  function actionButton(cls, paths, label) {
    var b = el('button', 'act ' + cls);
    b.type = 'button';
    b.appendChild(icon(paths));
    b.appendChild(el('span', null, label));
    return b;
  }

  /* Mirrors the server-side `card` macro in feed.html. */
  function buildCard(d, opts) {
    opts = opts || {};
    var art = el('article', 'droplet' + (d.read ? ' read' : ''));
    // Search results deliberately carry no id: the same droplet may already be in the
    // feed below, and duplicate ids would confuse getElementById when jumping to it.
    if (!opts.inSearch) art.id = 'd-' + d.id;
    art.dataset.id = d.id;
    art.dataset.source = d.source.id;

    art.appendChild(el('h2', null, d.title));

    var meta = el('div', 'meta');
    var mark = el('span', 'readmark', 'read');
    mark.hidden = true;
    meta.appendChild(mark);
    meta.appendChild(el('span', 'src', d.source.title));
    if (d.source.author) {
      meta.appendChild(el('span', 'dot', '·'));
      meta.appendChild(el('span', 'author', d.source.author));
    }
    if (d.source.host) {
      meta.appendChild(el('span', 'dot', '·'));
      meta.appendChild(el('span', 'host', d.source.host));
    }
    meta.appendChild(el('span', 'dot', '·'));
    meta.appendChild(el('span', null, d.source.date_label));
    if (d.source.kind === 'block') meta.appendChild(el('span', 'pill', '#rain'));
    if (d.source.droplet_count > 1) {
      meta.appendChild(el('span', 'pill', d.rank + '/' + d.source.droplet_count));
    }
    if (window.RAIN && window.RAIN.showPriority) {
      meta.appendChild(el('span', 'pill prio', 'adj ' + Number(d.priority).toFixed(1)));
    }
    art.appendChild(meta);

    if (d.snippet) {
      var snip = el('p', 'lead');
      snip.innerHTML = d.snippet;           // server-escaped, only <mark> survives
      art.appendChild(snip);
    } else {
      art.appendChild(el('p', 'lead', d.lead));
    }

    var full = el('div', 'full body');
    full.innerHTML = d.body_html;           // server-rendered from escaped markdown
    if (d.links && d.links.length) {
      var ul = el('ul', 'links');
      d.links.forEach(function (l) {
        var li = el('li');
        li.appendChild(document.createTextNode('↗ '));
        var a = el('a', null, l.title || l.url);
        a.href = l.url; a.target = '_blank'; a.rel = 'noopener noreferrer';
        li.appendChild(a);
        ul.appendChild(li);
      });
      full.appendChild(ul);
    }
    art.appendChild(full);

    if (d.source.kind === 'block' && d.source.block_text) {
      art.appendChild(el('div', 'blockquote-source', d.source.block_text));
    } else if (d.source.summary) {
      var sum = el('div', 'summary');
      sum.appendChild(el('strong', null, 'What this source says.'));
      sum.appendChild(document.createTextNode(' ' + d.source.summary));
      art.appendChild(sum);
    }

    var actions = el('div', 'actions');
    actions.appendChild(actionButton('expand', SVG.chevron, 'Read more'));

    if (d.source.kind === 'url' && d.source.url) {
      var a = el('a', 'act');
      a.href = d.source.url; a.target = '_blank'; a.rel = 'noopener noreferrer';
      a.appendChild(icon(SVG.ext));
      a.appendChild(el('span', null, 'Open original'));
      actions.appendChild(a);
      if (d.source.summary) {
        actions.appendChild(actionButton('toggle-source', SVG.info, 'Summary'));
      }
    } else {
      actions.appendChild(actionButton('toggle-source', SVG.lines, 'Show block'));
    }

    var next = actionButton('next spacer', SVG.arrow, 'Next from source');
    if (!d.has_next) next.disabled = true;
    actions.appendChild(next);

    if (opts.inSearch) {
      var go = actionButton('goto', SVG.arrow, 'Show in feed');
      go.classList.remove('spacer');
      actions.insertBefore(go, next);
    }
    actions.appendChild(actionButton('unread', SVG.undo, 'Unread'));
    actions.appendChild(actionButton('hide-source', SVG.eyeoff, 'Remove source'));
    art.appendChild(actions);
    return art;
  }

  function setExpanded(card, open) {
    card.classList.toggle('open', open);
    var btn = card.querySelector('.expand');
    if (open) watchForRead(card); else cancelReadTimer(card);
    if (!btn) return;
    btn.setAttribute('aria-expanded', open ? 'true' : 'false');
    btn.querySelector('span').textContent = open ? 'Show less' : 'Read more';
    btn.querySelector('svg').style.transform = open ? 'rotate(180deg)' : '';
  }

  /* --- read state -------------------------------------------------------- */

  /* A droplet counts as read once it has been expanded for READ_DWELL_MS while actually
     in front of you: the card on screen and the tab in the foreground. Expanding one and
     immediately scrolling past does not count. Time accumulates across interruptions
     rather than restarting, so glancing away costs you nothing. */

  var openCards = [];

  var readObserver = ('IntersectionObserver' in window)
    ? new IntersectionObserver(function (entries) {
        entries.forEach(function (e) {
          e.target._inView = e.isIntersecting;
          if (e.isIntersecting) startReadTimer(e.target);
          else pauseReadTimer(e.target);
        });
      }, {threshold: 0.15})
    : null;

  function watchForRead(card) {
    if (openCards.indexOf(card) === -1) openCards.push(card);
    if (readObserver) readObserver.observe(card);   // fires immediately with its state
    else { card._inView = true; startReadTimer(card); }
  }

  function startReadTimer(card) {
    if (card.classList.contains('read') || card._readTimer) return;
    if (document.hidden || card._inView === false) return;
    if (!card.classList.contains('open')) return;
    card._readStart = Date.now();
    card._readTimer = setTimeout(function () {
      card._readTimer = null;
      markRead(card, (card._readDone || 0) + (Date.now() - card._readStart));
    }, Math.max(0, READ_DWELL_MS - (card._readDone || 0)));
  }

  function pauseReadTimer(card) {
    if (!card._readTimer) return;
    clearTimeout(card._readTimer);
    card._readTimer = null;
    card._readDone = (card._readDone || 0) + (Date.now() - card._readStart);
  }

  function cancelReadTimer(card) {
    pauseReadTimer(card);
    if (readObserver) readObserver.unobserve(card);
    var i = openCards.indexOf(card);
    if (i !== -1) openCards.splice(i, 1);
  }

  document.addEventListener('visibilitychange', function () {
    openCards.slice().forEach(function (card) {
      if (document.hidden) pauseReadTimer(card);
      else startReadTimer(card);
    });
  });

  function setRead(card, read) {
    card.classList.toggle('read', read);
    var mark = card.querySelector('.readmark');
    if (mark) mark.hidden = !read;
  }

  /* The same droplet can be on screen twice — once in the feed, once in search. */
  function cardsFor(id) {
    return Array.prototype.slice.call(
      document.querySelectorAll('.droplet[data-id="' + id + '"]'));
  }

  function markRead(card, dwell) {
    var id = card.dataset.id;
    cancelReadTimer(card);
    cardsFor(id).forEach(function (n) { setRead(n, true); });
    fetch('/api/read/' + id + '?dwell_ms=' + Math.round(dwell || READ_DWELL_MS),
          {method: 'POST'})
      .then(function (r) { return r.json(); })
      .then(function (data) {
        // Our own edit changed the version; adopt it so checkVersion stays quiet.
        if (data.version) state.version = data.version;
        bumpCount(-1);
      })
      .catch(function () { cardsFor(id).forEach(function (n) { setRead(n, false); }); });
  }

  function markUnread(card) {
    var id = card.dataset.id;
    cardsFor(id).forEach(function (n) { setRead(n, false); });
    cancelReadTimer(card);
    card._readDone = 0;
    fetch('/api/unread/' + id, {method: 'POST'})
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (data.version) state.version = data.version;
        bumpCount(1);
      })
      .catch(function () { cardsFor(id).forEach(function (n) { setRead(n, true); }); });
  }

  /* --- hiding a source --------------------------------------------------- */

  function hideSource(card) {
    var sid = card.dataset.source;
    var nodes = Array.prototype.slice.call(
      document.querySelectorAll('.droplet[data-source="' + sid + '"]'));
    fetch('/api/source/' + sid + '/hide', {method: 'POST'})
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (data.version) state.version = data.version;
        nodes.forEach(function (n) {
          // A card on its way out must not still be counting towards being read.
          cancelReadTimer(n);
          n.classList.add('removing');
        });
        setTimeout(function () {
          nodes.forEach(function (n) {
            if (n.parentNode) n.parentNode.removeChild(n);
          });
        }, 220);
        state.loaded = Math.max(0, state.loaded - nodes.length);
        bumpCount(-(data.droplets || nodes.length));
        // No undo here — restoring a removed source lives on the settings page.
        // Removing cards can empty the viewport; pull the next page in.
        loadMore();
      })
      .catch(function () {});
  }

  function bumpCount(delta) {
    var node = document.getElementById('count');
    if (!node) return;
    var n = parseInt(node.textContent, 10);
    if (isNaN(n)) return;
    n = Math.max(0, n + delta);
    node.textContent = n + ' droplet' + (n === 1 ? '' : 's');
  }

  /* --- interactions ------------------------------------------------------ */

  document.addEventListener('click', function (ev) {
    var card = ev.target.closest ? ev.target.closest('.droplet') : null;
    if (!card) return;

    if (ev.target.closest('.expand')) {
      setExpanded(card, !card.classList.contains('open'));
      return;
    }
    if (ev.target.closest('.toggle-source')) {
      var on = card.classList.toggle('show-source');
      var b = ev.target.closest('.toggle-source').querySelector('span');
      if (b.textContent.indexOf('block') !== -1) {
        b.textContent = on ? 'Hide block' : 'Show block';
      }
      return;
    }
    if (ev.target.closest('.goto')) {
      showInFeed(parseInt(card.dataset.id, 10));
      return;
    }
    if (ev.target.closest('.unread')) {
      markUnread(card);
      return;
    }
    if (ev.target.closest('.hide-source')) {
      hideSource(card);
      return;
    }
    var nextBtn = ev.target.closest('.next');
    if (nextBtn && !nextBtn.disabled) {
      insertNext(card, nextBtn);
      return;
    }
    // Tapping the title expands too.
    if (ev.target.closest('h2')) {
      setExpanded(card, !card.classList.contains('open'));
    }
  });

  function insertNext(card, btn) {
    btn.disabled = true;
    fetch('/api/next/' + card.dataset.id, {method: 'POST'})
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (!data.droplet) return;
        var node = buildCard(data.droplet);
        node.classList.add('inserted');
        card.parentNode.insertBefore(node, card.nextSibling);
        state.loaded += 1;
        setExpanded(node, true);
        node.scrollIntoView({behavior: 'smooth', block: 'nearest'});
      })
      .catch(function () { btn.disabled = false; });
  }

  /* --- infinite scroll --------------------------------------------------- */

  function loadMore() {
    if (state.fetching || state.exhausted || state.searching) return;
    state.fetching = true;
    loading.hidden = false;
    fetch('/api/feed?offset=' + state.loaded + '&limit=' + state.pageSize)
      .then(function (r) { return r.json(); })
      .then(function (data) {
        var list = data.droplets || [];
        if (!list.length) { state.exhausted = true; }
        var seen = {};
        document.querySelectorAll('#feed .droplet').forEach(function (n) { seen[n.dataset.id] = 1; });
        list.forEach(function (d) {
          if (seen[d.id]) return;      // already pulled in via next-from-source
          feed.appendChild(buildCard(d));
        });
        state.loaded += list.length;
      })
      .catch(function () { state.exhausted = true; })
      .finally(function () {
        state.fetching = false;
        loading.hidden = true;
      });
  }

  if (sentinel && 'IntersectionObserver' in window) {
    new IntersectionObserver(function (entries) {
      if (entries[0].isIntersecting) loadMore();
    }, {rootMargin: '800px 0px'}).observe(sentinel);
  }

  /* --- search ------------------------------------------------------------ */

  var timer = null;
  var lastQuery = '';

  function runSearch(q) {
    if (q === lastQuery) return;
    lastQuery = q;
    if (!q.trim()) { exitSearch(); return; }
    state.searching = true;
    document.body.classList.add('searching');
    feed.hidden = true;
    var emptyState = document.getElementById('emptystate');
    if (emptyState) emptyState.hidden = true;
    results.hidden = false;
    fetch('/api/search?q=' + encodeURIComponent(q))
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (input.value.trim() !== q.trim()) return;   // a newer query won
        results.textContent = '';
        var list = data.droplets || [];
        searchStatus.textContent = list.length
          ? list.length + ' match' + (list.length === 1 ? '' : 'es')
          : 'no matches';
        list.forEach(function (d) { results.appendChild(buildCard(d, {inSearch: true})); });
      })
      .catch(function () { searchStatus.textContent = 'search failed'; });
  }

  function exitSearch() {
    lastQuery = '';
    state.searching = false;
    document.body.classList.remove('searching');
    results.hidden = true;
    results.textContent = '';
    feed.hidden = false;
    var emptyState = document.getElementById('emptystate');
    if (emptyState) emptyState.hidden = false;
    searchStatus.textContent = '';
  }

  if (input) {
    input.addEventListener('input', function () {
      clearTimeout(timer);
      var q = input.value;
      timer = setTimeout(function () { runSearch(q); }, 120);
    });
    input.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape') { input.value = ''; input.blur(); exitSearch(); }
    });
  }
  if (clearBtn) {
    clearBtn.addEventListener('click', function () {
      input.value = ''; exitSearch(); input.focus();
    });
  }

  /* Pull pages until the droplet is in the feed, then jump to it. */
  function showInFeed(id) {
    input.value = '';
    exitSearch();
    var tries = 0;
    (function step() {
      var node = document.getElementById('d-' + id);
      if (node && node.closest('#feed')) {
        setExpanded(node, true);
        node.scrollIntoView({behavior: 'smooth', block: 'center'});
        node.classList.add('inserted');
        return;
      }
      if (tries++ > 25 || state.exhausted) {
        window.location.href = '/#d-' + id;
        return;
      }
      loadMore();
      setTimeout(step, 220);
    })();
  }

  /* --- reset manual ordering --------------------------------------------- */

  var resetBtn = document.getElementById('resetorder');
  if (resetBtn) {
    resetBtn.addEventListener('click', function () {
      fetch('/api/reset-order', {method: 'POST'})
        .then(function () { window.location.reload(); });
    });
  }

  /* --- freshness --------------------------------------------------------- */

  function checkVersion() {
    fetch('/api/version', {cache: 'no-store'})
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (data.version && state.version && data.version !== state.version) {
          if (window.scrollY < 200 && !state.searching) {
            window.location.reload();
          } else {
            searchStatus.textContent = 'new droplets — reload';
          }
        }
      })
      .catch(function () {});
  }

  document.addEventListener('visibilitychange', function () {
    if (!document.hidden) checkVersion();
  });
  setTimeout(checkVersion, 400);
})();
