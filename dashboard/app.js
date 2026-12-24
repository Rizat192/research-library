/* Research KB — Read-only local dashboard (vanilla JS, zero dependencies) */
(() => {
  'use strict';

  const $ = (s, root = document) => root.querySelector(s);
  const esc = (s) => String(s ?? '').replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const num = (n) => Number(n || 0).toLocaleString('en-US');
  const collator = new Intl.Collator('en', { numeric: true, sensitivity: 'base' });

  const SOURCE_TYPE_META = {
    book: ['Book', 1],
    arxiv: ['arXiv', 2],
    openreview: ['OpenReview', 3],
    huggingface: ['HuggingFace', 4],
    local_pdf: ['Local PDF', 5],
    blog: ['Blog', 6],
    docs: ['Docs', 7],
  };

  const SORT_OPTS = [
    { group: 'Timeline' },
    { value: 'published', label: 'Published', dir: -1 },
    { value: 'added', label: 'Date Added', dir: -1 },
    { sep: true },
    { group: 'Metadata' },
    { value: 'source_type', label: 'Source Type', dir: 1 },
    { value: 'source', label: 'Format', dir: 1 },
    { value: 'title', label: 'Title', dir: 1 },
    { value: 'venue', label: 'Venue', dir: 1 },
    { value: 'card', label: 'Card Status', dir: -1 },
    { value: 'id', label: 'ID', dir: -1 },
    { sep: true },
    { group: 'Metrics & Quality' },
    { value: 'tokens', label: 'Tokens', dir: -1 },
    { value: 'sections', label: 'Sections', dir: -1 },
    { value: 'figures', label: 'Figures', dir: -1 },
    { value: 'refs', label: 'References', dir: -1 },
    { value: 'defects', label: 'Defects', dir: -1 },
  ];
  const SORT_DEF = Object.fromEntries(SORT_OPTS.filter((o) => o.value).map((o) => [o.value, o.dir]));

  const COLS = [
    ['published', 'Date', ''],
    ['title', 'Paper', ''],
    ['source_type', 'Source', ''],
    ['card', 'Card', ''],
    ['tokens', 'Tokens', 'n'],
    ['sections', 'Sections', 'n'],
    ['figures', 'Figures', 'n'],
    ['refs', 'Refs', 'n'],
    ['defects', 'Defects', ''],
  ];

  const ICONS = {
    search: '<svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><circle cx="7" cy="7" r="4.75"/><path d="M10.75 10.75L14 14" stroke-linecap="round"/></svg>',
    refresh: '<svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><path d="M13.5 8a5.5 5.5 0 1 1-1.35-3.6M13.5 2.75v2.75h-2.75" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    chevrons: '<svg class="g-select-chev" width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><path d="M5 6l3-3 3 3M5 10l3 3 3-3" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    check: '<svg class="g-select-check" width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.75" aria-hidden="true"><path d="M3.5 8.5l3 3 6-6.5" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    sun: '<svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><circle cx="8" cy="8" r="3"/><path d="M8 1.5v1.25M8 13.25v1.25M1.5 8h1.25M13.25 8h1.25M3.4 3.4l.9.9M11.7 11.7l.9.9M12.6 3.4l-.9.9M4.3 11.7l-.9.9" stroke-linecap="round"/></svg>',
    moon: '<svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><path d="M13.25 9.8A5.5 5.5 0 0 1 6.2 2.75a5.5 5.5 0 1 0 7.05 7.05Z" stroke-linejoin="round"/></svg>',
    monitor: '<svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><rect x="2" y="2.5" width="12" height="8.5" rx="1.5"/><path d="M5.5 13.5h5M8 11v2.5" stroke-linecap="round"/></svg>',
  };

  /* ---------- Application State ---------- */
  if ('scrollRestoration' in history) history.scrollRestoration = 'manual';

  let papersCache = null;
  let bookshelfCache = null;
  let navSeq = 0;
  let pendingHeading = null;
  let openSelectClose = null;
  let cmdkClose = null;
  let graphCleanup = null;
  let currentEntryId = null;
  let isNavigating = false;

  const state = {
    f: '',
    q: '',
    mode: 'hybrid',
    scope: 'all',
    k: 10,
    sort: 'published',
    dir: -1,
    filter: 'all',
    tag: '',
    mdView: 'formatted',
    bookQ: '',
    bookSort: 'modified',
    bookFilter: 'all',
    selectedIds: new Set(),
    openBooks: new Set(),
  };

  /* ---------- Custom Geist Select Component ---------- */
  function closeOpenSelect() {
    if (openSelectClose) {
      const fn = openSelectClose;
      openSelectClose = null;
      fn();
    }
  }

  document.addEventListener('pointerdown', (e) => {
    if (openSelectClose && !e.target.closest('.g-select')) closeOpenSelect();
  });

  function mountGeistSelect(host, { id, ariaLabel, prefix = '', options, value, align = 'left', onChange }) {
    const items = options.filter((o) => o.value !== undefined);
    const labelFor = (val) => items.find((o) => String(o.value) === String(val))?.label ?? String(val);
    let current = String(value);
    let activeIdx = Math.max(0, items.findIndex((o) => String(o.value) === current));

    const menuHtml = options
      .map((o) => {
        if (o.sep) return '<div class="g-select-sep" role="separator"></div>';
        if (o.group) return `<div class="g-select-group">${esc(o.group)}</div>`;
        const sel = String(o.value) === current;
        return `<button type="button" class="g-select-opt" role="option" data-val="${esc(o.value)}" aria-selected="${sel ? 'true' : 'false'}"><span>${esc(o.label)}</span>${ICONS.check}</button>`;
      })
      .join('');

    host.className = 'g-select';
    host.dataset.value = current;
    host.innerHTML = `
      <button type="button" id="${esc(id)}" class="g-select-trigger" aria-haspopup="listbox" aria-expanded="false" aria-label="${esc(ariaLabel)}">
        <span class="g-select-label">
          ${prefix ? `<span class="g-select-prefix">${esc(prefix)}</span>` : ''}
          <span class="g-select-val">${esc(labelFor(current))}</span>
        </span>
        ${ICONS.chevrons}
      </button>
      <div class="g-select-menu${align === 'right' ? ' align-right' : ''}" role="listbox" aria-label="${esc(ariaLabel)}" hidden>${menuHtml}</div>
    `;

    const trigger = $('.g-select-trigger', host);
    const valEl = $('.g-select-val', host);
    const menu = $('.g-select-menu', host);
    const optBtns = () => [...menu.querySelectorAll('.g-select-opt')];

    function syncActive() {
      const btns = optBtns();
      btns.forEach((b, i) => b.classList.toggle('active', i === activeIdx));
      btns[activeIdx]?.scrollIntoView({ block: 'nearest' });
    }

    function setValue(next, emit = false) {
      current = String(next);
      host.dataset.value = current;
      valEl.textContent = labelFor(current);
      const btns = optBtns();
      btns.forEach((b, i) => {
        const sel = b.dataset.val === current;
        b.setAttribute('aria-selected', sel ? 'true' : 'false');
        if (sel) activeIdx = i;
      });
      if (emit && onChange) onChange(current);
    }

    function close(restoreFocus = false) {
      if (menu.hidden) return;
      menu.hidden = true;
      host.classList.remove('open');
      trigger.setAttribute('aria-expanded', 'false');
      if (openSelectClose === close) openSelectClose = null;
      if (restoreFocus) trigger.focus();
    }

    function open() {
      closeOpenSelect();
      menu.classList.toggle('align-right', align === 'right');
      menu.hidden = false;
      host.classList.add('open');
      trigger.setAttribute('aria-expanded', 'true');
      const rect = menu.getBoundingClientRect();
      if (rect.right > window.innerWidth - 12) menu.classList.add('align-right');
      else if (rect.left < 12) menu.classList.remove('align-right');
      const btns = optBtns();
      activeIdx = Math.max(0, btns.findIndex((b) => b.dataset.val === current));
      syncActive();
      openSelectClose = close;
    }

    trigger.addEventListener('click', () => {
      if (menu.hidden) open();
      else close();
    });

    trigger.addEventListener('keydown', (e) => {
      const btns = optBtns();
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault();
        if (menu.hidden) {
          open();
        } else {
          activeIdx = (activeIdx + (e.key === 'ArrowDown' ? 1 : -1) + btns.length) % btns.length;
          syncActive();
        }
      } else if (e.key === 'Home' && !menu.hidden) {
        e.preventDefault();
        activeIdx = 0;
        syncActive();
      } else if (e.key === 'End' && !menu.hidden) {
        e.preventDefault();
        activeIdx = btns.length - 1;
        syncActive();
      } else if ((e.key === 'Enter' || e.key === ' ') && !menu.hidden) {
        e.preventDefault();
        const chosen = btns[activeIdx];
        if (chosen) setValue(chosen.dataset.val, true);
        close(true);
      } else if (e.key === 'Escape' && !menu.hidden) {
        e.preventDefault();
        close(true);
      } else if (e.key === 'Tab' && !menu.hidden) {
        close(false);
      }
    });

    menu.addEventListener('mousemove', (e) => {
      const b = e.target.closest('.g-select-opt');
      if (!b) return;
      const idx = optBtns().indexOf(b);
      if (idx !== -1 && idx !== activeIdx) {
        activeIdx = idx;
        optBtns().forEach((x, i) => x.classList.toggle('active', i === activeIdx));
      }
    });

    menu.addEventListener('click', (e) => {
      const b = e.target.closest('.g-select-opt');
      if (!b) return;
      setValue(b.dataset.val, true);
      close(true);
    });

    return {
      getValue: () => current,
      setValue: (v) => setValue(v, false),
    };
  }

  /* ---------- API & Pure Helpers ---------- */
  async function api(path) {
    const r = await fetch(path, { cache: 'no-store' });
    const ct = r.headers.get('content-type') || '';
    if (!ct.includes('application/json')) {
      const txt = (await r.text()).trim();
      throw new Error(txt || `HTTP ${r.status}`);
    }
    const data = await r.json();
    if (!r.ok || (data && data.error)) {
      throw new Error(data?.error || `HTTP ${r.status}`);
    }
    return data;
  }

  async function loadPapers(force = false) {
    if (force || !papersCache) papersCache = await api('/api/papers');
    return papersCache;
  }

  async function loadBookshelf(force = false) {
    if (force || !bookshelfCache) bookshelfCache = await api('/api/bookshelf');
    return bookshelfCache;
  }

  const defectTotal = (d) => Object.values(d || {}).reduce((a, v) => a + (+v || 0), 0);
  const cardRank = (c) => (c === 'enriched' ? 2 : c === 'auto' ? 1 : 0);
  const chNum = (p) => +(p.title.match(/Ch\.\s*(\d+):/) || [0, 0])[1];
  const parseTs = (iso) => (iso ? Date.parse(iso) || 0 : 0);
  const pluralEn = (n, one, many) => (n === 1 ? one : many);

  function fmtBytes(bytes) {
    const n = Number(bytes || 0);
    if (n >= 1024 * 1024 * 1024) return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
    if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
    if (n >= 1024) return `${Math.round(n / 1024)} KB`;
    return `${n} B`;
  }

  function splitChapterLabel(fullTitle, venue) {
    let clean = String(fullTitle || '');
    if (venue && clean.toLowerCase().startsWith(venue.toLowerCase())) {
      clean = clean.slice(venue.length).replace(/^[\s,:–-]+/, '');
    }
    const m = clean.match(/^(Ch\.\s*\d+):\s*(.+)$/i);
    if (m) return { badge: m[1].replace(/\s+/g, ' '), title: m[2] };
    const low = clean.toLowerCase();
    if (low.startsWith('introduction')) return { badge: 'Intro', title: clean };
    if (low.startsWith('notation')) return { badge: 'Note', title: clean };
    if (low.startsWith('installation')) return { badge: 'Setup', title: clean };
    if (low.startsWith('preface')) return { badge: 'Pref', title: clean };
    return { badge: 'Sec', title: clean || fullTitle };
  }

  function renderGeistBookCover(book, { large = false, angled = false } = {}) {
    const ratio = Number(book.ratio || 0.72);
    const cls = `gbook${large ? ' gbook-lg' : ''}${angled ? ' gbook-angled' : ''}`;
    return `<div class="${cls}">
      <div class="gbook-rotator" style="--ratio:${ratio}">
        <div class="gbook-back"></div>
        <div class="gbook-pages"></div>
        <div class="gbook-front">
          <img class="gbook-cover-img" src="${esc(book.cover_url)}" alt="${esc(book.title)} cover" loading="lazy">
          <div class="gbook-bind-shadow"></div>
          <div class="gbook-bind"></div>
          <div class="gbook-sheen"></div>
        </div>
      </div>
    </div>`;
  }

  function inferSourceType(p) {
    if (p.source_type) return p.source_type;
    const s = p.source || '';
    if (s === 'book_markdown') return 'book';
    if (s.startsWith('arxiv')) return 'arxiv';
    if (s.startsWith('openreview')) return 'openreview';
    if (s.startsWith('huggingface')) return 'huggingface';
    if (s.startsWith('pdf') || s === 'local_pdf') return 'local_pdf';
    return s || 'other';
  }

  const sourceTypeLabel = (t) => SOURCE_TYPE_META[t]?.[0] || t;
  const sourceTypeRank = (t) => SOURCE_TYPE_META[t]?.[1] ?? 99;

  function fmtLocalDateTime(iso) {
    if (!iso) return null;
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return { d: iso.slice(0, 10), t: iso.slice(11, 16) };
    const pad = (n) => String(n).padStart(2, '0');
    return {
      d: `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`,
      t: `${pad(d.getHours())}:${pad(d.getMinutes())}`,
    };
  }

  function matchesChip(p, flt) {
    if (!flt || flt === 'all') return true;
    if (flt.startsWith('type:')) return inferSourceType(p) === flt.slice(5);
    if (flt.startsWith('src:')) return p.source === flt.slice(4);
    if (flt.startsWith('card:')) return p.card === flt.slice(5);
    if (flt === 'defects') return defectTotal(p.defects) > 0;
    return true;
  }

  function matchesNeedle(p, needle) {
    if (!needle) return true;
    const hay = [
      p.id,
      p.title,
      p.venue,
      (p.tags || []).join(' '),
      p.published,
      p.source,
      inferSourceType(p),
      sourceTypeLabel(inferSourceType(p)),
      p.card,
    ].join(' ').toLowerCase();
    return hay.includes(needle);
  }

  /* Pure data selector: chip + tag filter -> book grouping -> text filter -> sort */
  function selectItems(ps, st) {
    const tagLow = (st.tag || '').trim().toLowerCase();
    const chipFiltered = ps.filter((p) => {
      if (!matchesChip(p, st.filter)) return false;
      if (tagLow && !(p.tags || []).some((t) => String(t).toLowerCase() === tagLow)) return false;
      return true;
    });
    const needle = st.f.trim().toLowerCase();
    const items = [];
    const seenBooks = new Set();

    for (const p of chipFiltered) {
      const sType = inferSourceType(p);
      if (p.source !== 'book_markdown') {
        if (!matchesNeedle(p, needle)) continue;
        items.push({
          kind: 'paper',
          p,
          id: p.id,
          title: p.title || '',
          published: p.published || '',
          added: p.added || '',
          addedTs: parseTs(p.added),
          venue: p.venue || '',
          sourceType: sType,
          source: p.source.replace(/^arxiv_/, ''),
          card: p.card || '',
          cardRank: cardRank(p.card),
          tokens: p.tokens || 0,
          sections: p.sections || 0,
          figures: p.figures || 0,
          refs: p.refs || 0,
          defectTotal: defectTotal(p.defects),
          defectKinds: Object.keys(p.defects || {}).length,
        });
        continue;
      }

      if (seenBooks.has(p.venue)) continue;
      seenBooks.add(p.venue);
      const allCh = chipFiltered
        .filter((x) => x.source === 'book_markdown' && x.venue === p.venue)
        .sort((a, b) => chNum(a) - chNum(b));

      const bookHay = `${p.venue || ''} book book_markdown ${(allCh[0]?.tags || []).join(' ')}`.toLowerCase();
      const bookMatches = !needle || bookHay.includes(needle);
      const matchedCh = needle ? allCh.filter((x) => matchesNeedle(x, needle)) : allCh;

      if (needle && !bookMatches && matchedCh.length === 0) continue;

      const sum = (k) => allCh.reduce((a, x) => a + (x[k] || 0), 0);
      const badCh = allCh.filter((x) => defectTotal(x.defects) > 0).length;
      const defTot = allCh.reduce((a, x) => a + defectTotal(x.defects), 0);
      const enr = allCh.filter((x) => x.card === 'enriched').length;
      const maxPub = allCh.reduce((m, x) => ((x.published || '') > m ? x.published || '' : m), '');
      let maxAdded = '';
      let maxAddedTs = 0;
      for (const x of allCh) {
        const ts = parseTs(x.added);
        if (ts > maxAddedTs) {
          maxAddedTs = ts;
          maxAdded = x.added || '';
        }
      }

      const showChapters = needle ? (bookMatches && st.openBooks.has(p.venue) ? allCh : matchedCh) : (st.openBooks.has(p.venue) ? allCh : []);
      const showBookHeader = !needle || bookMatches;

      items.push({
        kind: 'book',
        venue: p.venue || '',
        chapters: allCh,
        visibleChapters: showChapters,
        showBookHeader,
        id: allCh[0]?.id || p.venue || '',
        title: p.venue || '',
        published: maxPub,
        added: maxAdded,
        addedTs: maxAddedTs,
        sourceType: sType,
        source: 'book_markdown',
        card: enr === allCh.length ? 'enriched' : enr > 0 ? `${enr}/${allCh.length}` : '',
        cardRank: enr === allCh.length ? 2 : enr > 0 ? 1.5 : 0.5,
        tokens: sum('tokens'),
        sections: sum('sections'),
        figures: sum('figures'),
        refs: sum('refs'),
        defectTotal: defTot,
        defectKinds: badCh,
        badCh,
      });
    }

    items.sort((a, b) => compareItems(a, b, st.sort, st.dir));
    return { items, chipCount: chipFiltered.length, needle };
  }

  function compareItems(a, b, key, dir) {
    let c = 0;
    if (key === 'published') c = a.published.localeCompare(b.published);
    else if (key === 'added') c = a.addedTs || b.addedTs ? a.addedTs - b.addedTs : a.published.localeCompare(b.published);
    else if (key === 'source_type') {
      c = sourceTypeRank(a.sourceType) - sourceTypeRank(b.sourceType) || collator.compare(sourceTypeLabel(a.sourceType), sourceTypeLabel(b.sourceType));
    } else if (key === 'source') c = collator.compare(a.source, b.source);
    else if (key === 'title') c = collator.compare(a.title, b.title);
    else if (key === 'id') c = collator.compare(a.id, b.id);
    else if (key === 'card') c = a.cardRank - b.cardRank;
    else if (key === 'tokens' || key === 'sections' || key === 'figures' || key === 'refs') c = a[key] - b[key];
    else if (key === 'defects') c = a.defectTotal - b.defectTotal || a.defectKinds - b.defectKinds;
    else if (key === 'venue') {
      if (!a.venue && !b.venue) c = 0;
      else if (!a.venue) return 1;
      else if (!b.venue) return -1;
      else c = collator.compare(a.venue, b.venue);
    }
    if (c !== 0) return c * dir;
    return b.published.localeCompare(a.published) || collator.compare(a.title, b.title) || collator.compare(a.id, b.id);
  }

  /* ---------- Small UI Renderers ---------- */
  function renderDateCell(pub, added) {
    if (state.sort === 'added' && added) {
      const dt = fmtLocalDateTime(added);
      if (dt) return `<span class="date-main">${esc(dt.d)}</span><span class="date-sub">${esc(dt.t)} · pub ${esc(pub)}</span>`;
    }
    return `<span class="date-main">${esc(pub)}</span>`;
  }

  function renderSourceCell(st, rawSrc) {
    const lbl = sourceTypeLabel(st);
    const fmt = (rawSrc || '').replace(/^arxiv_/, '').replace(/^book_/, '');
    const cls = st === 'book' ? 'badge badge-amber' : 'badge';
    const sub = fmt && fmt.toLowerCase() !== lbl.toLowerCase() ? `<span class="src-fmt">${esc(fmt)}</span>` : '';
    return `<div class="src-cell"><span class="${cls}">${esc(lbl)}</span>${sub}</div>`;
  }

  function renderCardBadge(card) {
    if (card === 'enriched') return '<span class="badge badge-green"><span class="dot"></span>enriched</span>';
    if (card === 'auto') return '<span class="badge">auto</span>';
    if (card) return `<span class="badge badge-blue">${esc(card)}</span>`;
    return '';
  }

  function renderDefectsCell(defects) {
    const entries = Object.entries(defects || {});
    if (!entries.length) return '';
    return entries.map(([k, v]) => `<span class="badge badge-red">${esc(k)} ${v}</span>`).join(' ');
  }

  function renderPaperRow(p, isChapter = false) {
    const sType = inferSourceType(p);
    const title = isChapter ? p.title.replace(p.venue, '').replace(/^[:,]\s*/, '') : p.title;
    const tagPills = (p.tags || [])
      .map((t) => `<button type="button" class="tag-btn${state.tag === t ? ' on' : ''}" data-tag="${esc(t)}">${esc(t)}</button>`)
      .join(' ');
    const subParts = [
      `<span class="mono">${esc(p.id)}</span>`,
      !isChapter && p.venue ? `<span>${esc(p.venue)}</span>` : '',
      tagPills,
    ].filter(Boolean);

    const checked = state.selectedIds.has(p.id);
    return `<tr class="row-click${isChapter ? ' row-chapter' : ''}${checked ? ' row-sel' : ''}" data-href="#paper/${encodeURIComponent(p.id)}">
      <td class="sel-col"><input type="checkbox" class="row-chk" data-pid="${esc(p.id)}" aria-label="Select ${esc(title)}" ${checked ? 'checked' : ''}></td>
      <td>${renderDateCell(p.published, p.added)}</td>
      <td class="w title-cell">
        <a class="row-link" href="#paper/${encodeURIComponent(p.id)}">${esc(title)}</a>
        <div class="row-sub">${subParts.join(' · ')}</div>
      </td>
      <td>${renderSourceCell(sType, p.source)}</td>
      <td>${renderCardBadge(p.card)}</td>
      <td class="n">${num(p.tokens)}</td>
      <td class="n">${num(p.sections)}</td>
      <td class="n">${num(p.figures)}</td>
      <td class="n">${num(p.refs)}</td>
      <td class="w">${renderDefectsCell(p.defects)}</td>
    </tr>`;
  }

  /* ---------- Offline KaTeX Helper & Safe Vanilla Markdown Renderer ---------- */
  function normalizeTex(raw) {
    let t = String(raw || '').trim();
    t = t.replace(/\\begin\{split\}/g, '\\begin{aligned}');
    t = t.replace(/\\end\{split\}/g, '\\end{aligned}');
    t = t.replace(/\\begin\{eqnarray\*?\}/g, '\\begin{aligned}');
    t = t.replace(/\\end\{eqnarray\*?\}/g, '\\end{aligned}');
    t = t.replace(/\\hskip\s*([0-9.]+(?:pt|em|ex|cm|mm|in))/g, '\\hspace{$1}');
    t = t.replace(/\\overset\{def\}\{=\}/g, '\\overset{\\text{def}}{=}');
    t = t.replace(/\\label\{[^}]*\}/g, '');
    return t;
  }

  function renderKatex(tex, displayMode) {
    const clean = normalizeTex(tex);
    if (!clean) return '';
    if (typeof window !== 'undefined' && window.katex && typeof window.katex.renderToString === 'function') {
      try {
        return window.katex.renderToString(clean, {
          displayMode: Boolean(displayMode),
          throwOnError: false,
          strict: 'ignore',
          trust: false,
        });
      } catch {}
    }
    return displayMode
      ? `<pre class="md-code">${esc(clean)}</pre>`
      : `<span class="md-math">$${esc(clean)}$</span>`;
  }

  function renderInlineMd(raw) {
    const slots = [];
    const stash = (html) => {
      slots.push(html);
      return `\u0000S${slots.length - 1}\u0000`;
    };
    let s = String(raw || '');
    // Extract code spans & math BEFORE HTML escaping so KaTeX gets raw '&', '<', '>'
    s = s.replace(/`([^`\n]+)`/g, (_, c) => stash(`<code>${esc(c)}</code>`));
    s = s.replace(/\$\$([\s\S]+?)\$\$/g, (_, m) => stash(`<span class="md-math-inline-block">${renderKatex(m, true)}</span>`));
    s = s.replace(/\\\[([\s\S]+?)\\\]/g, (_, m) => stash(`<span class="md-math-inline-block">${renderKatex(m, true)}</span>`));
    s = s.replace(/\\\((.+?)\\\)/g, (_, m) => stash(renderKatex(m, false)));
    s = s.replace(/(?<!\\)\$(?!\s)([^$\n]+?)(?<!\s|\\)\$/g, (_, m) => stash(renderKatex(m, false)));
    // Escape remaining prose, then apply safe Markdown inline formatting
    s = esc(s);
    s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, (_, lbl, href) => stash(`<a href="${href}" target="_blank" rel="noopener noreferrer">${lbl}</a>`));
    s = s.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
    s = s.replace(/(?<!\*)\*([^*\n]+)\*(?!\*)/g, '<em>$1</em>');
    return s.replace(/\u0000S(\d+)\u0000/g, (_, i) => slots[+i] || '');
  }

  function renderMarkdown(md) {
    const lines = String(md || '').replace(/\r\n/g, '\n').split('\n');
    const out = [];
    let i = 0;
    const isTblSep = (ln) => /^\s*\|[\s\-:|]+\|\s*$/.test(ln);
    const splitRow = (ln) => ln.trim().replace(/^\|/, '').replace(/\|$/, '').split(/(?<!\\)\|/).map((c) => c.replace(/\\\|/g, '|').trim());

    while (i < lines.length) {
      const ln = lines[i];
      const t = ln.trim();
      if (!t) { i++; continue; }

      if (t.startsWith('```')) {
        const buf = [];
        i++;
        while (i < lines.length && !lines[i].trim().startsWith('```')) { buf.push(lines[i]); i++; }
        if (i < lines.length) i++;
        out.push(`<pre class="md-code">${esc(buf.join('\n'))}</pre>`);
        continue;
      }

      if (t.startsWith('$$') && t.endsWith('$$') && t.length > 4) {
        out.push(`<div class="md-math-block">${renderKatex(t.slice(2, -2).trim(), true)}</div>`);
        i++;
        continue;
      }

      if (t === '$$' || (t.startsWith('$$') && !t.slice(2).includes('$$'))) {
        const buf = [];
        const firstRem = t.slice(2).trim();
        if (firstRem) buf.push(firstRem);
        i++;
        while (i < lines.length) {
          const cur = lines[i];
          const ct = cur.trim();
          if (ct === '$$') { i++; break; }
          if (ct.endsWith('$$')) {
            const tail = ct.slice(0, -2).trim();
            if (tail) buf.push(tail);
            i++;
            break;
          }
          buf.push(cur);
          i++;
        }
        out.push(`<div class="md-math-block">${renderKatex(buf.join('\n'), true)}</div>`);
        continue;
      }

      const hm = t.match(/^(#{1,4})\s+(.+)$/);
      if (hm) {
        const lvl = hm[1].length;
        out.push(`<h${lvl}>${renderInlineMd(hm[2])}</h${lvl}>`);
        i++;
        continue;
      }

      if (t.startsWith('|') && i + 1 < lines.length && isTblSep(lines[i + 1])) {
        const header = splitRow(ln);
        i += 2;
        const rows = [];
        while (i < lines.length && lines[i].trim().startsWith('|')) {
          rows.push(splitRow(lines[i]));
          i++;
        }
        out.push(`<div class="table-wrap"><table><thead><tr>${header.map((c) => `<th>${renderInlineMd(c)}</th>`).join('')}</tr></thead><tbody>${rows.map((r) => `<tr>${r.map((c) => `<td class="w">${renderInlineMd(c)}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`);
        continue;
      }

      if (t.startsWith('>')) {
        const buf = [];
        while (i < lines.length && lines[i].trim().startsWith('>')) {
          buf.push(lines[i].trim().replace(/^>\s?/, ''));
          i++;
        }
        out.push(`<blockquote>${buf.map(renderInlineMd).join('<br>')}</blockquote>`);
        continue;
      }

      if (/^[-*]\s+/.test(t)) {
        const items = [];
        while (i < lines.length && /^[-*]\s+/.test(lines[i].trim())) {
          items.push(lines[i].trim().replace(/^[-*]\s+/, ''));
          i++;
        }
        out.push(`<ul>${items.map((x) => `<li>${renderInlineMd(x)}</li>`).join('')}</ul>`);
        continue;
      }

      if (/^\d+\.\s+/.test(t)) {
        const items = [];
        while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
          items.push(lines[i].trim().replace(/^\d+\.\s+/, ''));
          i++;
        }
        out.push(`<ol>${items.map((x) => `<li>${renderInlineMd(x)}</li>`).join('')}</ol>`);
        continue;
      }

      const pbuf = [t];
      i++;
      while (i < lines.length) {
        const nt = lines[i].trim();
        if (!nt || nt.startsWith('#') || nt.startsWith('```') || nt === '$$' || nt.startsWith('>') || nt.startsWith('|') || /^[-*]\s+/.test(nt) || /^\d+\.\s+/.test(nt)) break;
        pbuf.push(nt);
        i++;
      }
      out.push(`<p>${renderInlineMd(pbuf.join(' '))}</p>`);
    }
    return out.join('');
  }

  async function copyText(text) {
    if (navigator.clipboard?.writeText) {
      try {
        await navigator.clipboard.writeText(text);
        return true;
      } catch {}
    }
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    try {
      return document.execCommand('copy');
    } finally {
      ta.remove();
    }
  }

  function renderTableBody(items) {
    const out = [];
    for (const it of items) {
      if (it.kind === 'paper') {
        out.push(renderPaperRow(it.p, false));
        continue;
      }
      if (it.showBookHeader) {
        const open = state.openBooks.has(it.venue);
        const chCount = it.chapters.length;
        const chWord = pluralEn(chCount, 'chapter', 'chapters');
        const badWord = pluralEn(it.badCh, 'chapter', 'chapters');
        const chIds = it.chapters.map((x) => x.id);
        const selCount = chIds.filter((cid) => state.selectedIds.has(cid)).length;
        const allSel = chCount > 0 && selCount === chCount;
        out.push(`<tr class="row-click${allSel ? ' row-sel' : ''}" data-book="${esc(it.venue)}" aria-expanded="${open ? 'true' : 'false'}">
          <td class="sel-col"><input type="checkbox" class="book-chk" data-book-venue="${esc(it.venue)}" aria-label="Select all chapters of ${esc(it.venue)}" ${allSel ? 'checked' : ''}></td>
          <td>${renderDateCell(it.published, it.added)}</td>
          <td class="w">
            <span class="book-toggle"><span class="chev">${open ? '▾' : '▸'}</span>${esc(it.venue)}</span>
            <div class="row-sub"><span>book · ${chCount} ${chWord} · click to ${open ? 'collapse' : 'expand'}</span></div>
          </td>
          <td>${renderSourceCell(it.sourceType, it.source)}</td>
          <td>${renderCardBadge(it.card)}</td>
          <td class="n">${num(it.tokens)}</td>
          <td class="n">${num(it.sections)}</td>
          <td class="n">${num(it.figures)}</td>
          <td class="n">${num(it.refs)}</td>
          <td class="w">${it.badCh ? `<span class="badge badge-red">${it.badCh} ${badWord} with defects</span>` : ''}</td>
        </tr>`);
      }
      for (const ch of it.visibleChapters) {
        out.push(renderPaperRow(ch, it.showBookHeader));
      }
    }
    return out.join('') || `<tr><td colspan="${COLS.length + 1}"><div class="empty-state">No matching records.</div></td></tr>`;
  }

  function shouldIgnoreRowClick(e) {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return true;
    if (e.target.closest('a, button, input, select')) return true;
    const sel = window.getSelection?.();
    if (sel && sel.toString().length > 0) return true;
    return false;
  }

  /* ---------- View 1: Papers ---------- */
  async function viewPapers(seq, force = false, saved = null) {
    if (saved) {
      state.f = saved.f ?? '';
      state.filter = saved.filter || 'all';
      state.tag = saved.tag ?? '';
      state.sort = saved.sort || 'published';
      state.dir = saved.dir === 1 ? 1 : -1;
      state.openBooks = new Set(Array.isArray(saved.openBooks) ? saved.openBooks : []);
    }
    setCurrentLabel('Papers');

    const ps = await loadPapers(force);
    if (seq !== navSeq) return;

    const hasAdded = ps.some((p) => Boolean(p.added));
    const sum = (k) => ps.reduce((a, p) => a + (p[k] || 0), 0);
    const withDef = ps.filter((p) => defectTotal(p.defects) > 0).length;
    const enrichedCnt = ps.filter((p) => p.card === 'enriched').length;
    const autoCnt = ps.filter((p) => p.card === 'auto').length;

    const src = {};
    const types = {};
    const tagCounts = {};
    const bookSet = new Set();
    for (const p of ps) {
      src[p.source] = (src[p.source] || 0) + 1;
      for (const t of p.tags || []) {
        tagCounts[t] = (tagCounts[t] || 0) + 1;
      }
      const st = inferSourceType(p);
      if (p.source === 'book_markdown') {
        if (!bookSet.has(p.venue)) {
          bookSet.add(p.venue);
          types[st] = (types[st] || 0) + 1;
        }
      } else {
        types[st] = (types[st] || 0) + 1;
      }
    }

    const tagOpts = [
      { value: '', label: 'All' },
      { sep: true },
      ...Object.entries(tagCounts)
        .sort((a, b) => b[1] - a[1] || collator.compare(a[0], b[0]))
        .map(([t, cnt]) => ({ value: t, label: `${t} (${cnt})` })),
    ];

    const typeEntries = Object.entries(types).sort((a, b) => sourceTypeRank(a[0]) - sourceTypeRank(b[0]) || collator.compare(a[0], b[0]));
    const fmtEntries = Object.entries(src).filter(([k]) => k !== 'book_markdown');

    const chips = [
      ['all', 'All', ps.length],
      ['|'],
      ...typeEntries.map(([k, v]) => [`type:${k}`, sourceTypeLabel(k), v]),
      ...(fmtEntries.length > 1 ? [['|'], ...fmtEntries.map(([k, v]) => [`src:${k}`, k.replace(/^arxiv_/, ''), v])] : []),
      ['|'],
      ['card:enriched', 'enriched', enrichedCnt],
      ['card:auto', 'auto', autoCnt],
      ...(withDef ? [['defects', 'defects', withDef]] : []),
    ];

    $('#app').innerHTML = `
      <section class="kpi-grid" aria-label="Library summary">
        <button type="button" class="kpi" data-kpi-flt="all"><span class="kpi-label">Records</span><span class="kpi-val">${num(ps.length)}</span></button>
        <div class="kpi"><span class="kpi-label">Sections</span><span class="kpi-val">${num(sum('sections'))}</span></div>
        <div class="kpi"><span class="kpi-label">Figures</span><span class="kpi-val">${num(sum('figures'))}</span></div>
        <div class="kpi"><span class="kpi-label">Tokens</span><span class="kpi-val">${(sum('tokens') / 1e6).toFixed(1)}M</span></div>
        <button type="button" class="kpi" data-kpi-flt="card:enriched"><span class="kpi-label">Enriched Cards</span><span class="kpi-val good">${num(enrichedCnt)}</span></button>
        <button type="button" class="kpi" data-kpi-flt="${withDef ? 'defects' : 'all'}"><span class="kpi-label">With Defects</span><span class="kpi-val${withDef ? ' bad' : ''}">${num(withDef)}</span></button>
      </section>

      <div class="chips" id="chips" role="group" aria-label="Quick filters">
        ${chips.map((c) => (c[0] === '|' ? '<span class="chip-sep" aria-hidden="true"></span>' : `<button type="button" class="chip" data-flt="${esc(c[0])}" aria-pressed="false">${esc(c[1])}<span class="chip-n">${c[2]}</span></button>`)).join('')}
      </div>

      <div class="toolbar">
        <div class="search-box">
          ${ICONS.search}
          <input id="f" type="text" autocomplete="off" spellcheck="false" placeholder="Filter by title, tag, ID, venue…" aria-label="Filter papers">
          <button id="clearF" type="button" class="clear-btn" title="Clear filter" aria-label="Clear filter" hidden>×</button>
          <kbd title="Press / to focus search">/</kbd>
        </div>
        <div class="sort-group">
          <div id="tagHost"></div>
          <div id="sortHost"></div>
          <button id="dir" type="button" class="btn" title="Toggle sort direction"></button>
          <button id="refresh" type="button" class="btn btn-icon" title="Refresh from database" aria-label="Refresh from database">${ICONS.refresh}</button>
        </div>
      </div>

      <div id="addedWarn" class="callout" role="status" hidden>
        The running dashboard/app.py process uses an older API — click "Restart" to load exact ingestion timestamps.
      </div>

      <div class="meta-bar">
        <span id="cnt" class="subtle"></span>
        <button id="resetFlt" type="button" class="link-btn" hidden>Reset filters</button>
      </div>

      <div class="table-wrap">
        <table>
          <thead>
            <tr id="thRow">
              <th class="sel-col"><input id="selAll" type="checkbox" aria-label="Select visible papers"></th>
              ${COLS.map(([k, lbl, cls]) => `<th data-k="${k}" class="sortable${cls ? ` ${cls}` : ''}" aria-sort="none">${lbl}</th>`).join('')}
            </tr>
          </thead>
          <tbody id="tb"></tbody>
        </table>
      </div>

      <div id="exportBar" class="export-bar" role="region" aria-label="Batch citation export" hidden>
        <span id="exportCnt" class="export-cnt mono"></span>
        <div class="export-actions">
          <button type="button" class="btn" data-exp="bibtex">Copy BibTeX</button>
          <button type="button" class="btn" data-exp="ieee">Copy IEEE</button>
          <button type="button" class="btn" data-exp="gost">Copy GOST</button>
          <button type="button" class="btn btn-primary" data-exp="download">Download .bib</button>
          <button type="button" class="btn btn-ghost" id="clearSel">Clear</button>
        </div>
      </div>
    `;

    const fEl = $('#f');
    const clearF = $('#clearF');
    const dirEl = $('#dir');
    const tbEl = $('#tb');
    const cntEl = $('#cnt');
    const resetEl = $('#resetFlt');
    const warnEl = $('#addedWarn');
    const selAllEl = $('#selAll');
    const exportBar = $('#exportBar');
    const exportCnt = $('#exportCnt');

    function visiblePaperIds(items) {
      const ids = [];
      for (const it of items) {
        if (it.kind === 'paper') ids.push(it.p.id);
        else for (const ch of it.chapters) ids.push(ch.id);
      }
      return ids;
    }

    function syncExportBar(items) {
      const n = state.selectedIds.size;
      exportBar.hidden = n === 0;
      exportCnt.textContent = `${n} selected`;
      const vis = visiblePaperIds(items);
      const visSel = vis.filter((pid) => state.selectedIds.has(pid)).length;
      selAllEl.checked = vis.length > 0 && visSel === vis.length;
      selAllEl.indeterminate = visSel > 0 && visSel < vis.length;
    }

    const tagCtrl = mountGeistSelect($('#tagHost'), {
      id: 'tagFilter',
      ariaLabel: 'Filter by tag',
      prefix: 'Tag',
      options: tagOpts,
      value: state.tag,
      align: 'right',
      onChange: (val) => {
        state.tag = val;
        render();
      },
    });

    const sortCtrl = mountGeistSelect($('#sortHost'), {
      id: 'sort',
      ariaLabel: 'Sort papers by',
      prefix: 'Sort',
      options: SORT_OPTS,
      value: state.sort,
      align: 'right',
      onChange: (val) => {
        state.sort = val;
        state.dir = SORT_DEF[val] ?? -1;
        render();
      },
    });

    fEl.value = state.f;

    function render() {
      const { items, chipCount, needle } = selectItems(ps, state);
      tbEl.innerHTML = renderTableBody(items);

      tagCtrl.setValue(state.tag);
      sortCtrl.setValue(state.sort);
      dirEl.textContent = state.dir === -1 ? '↓ Desc' : '↑ Asc';
      warnEl.hidden = !(state.sort === 'added' && !hasAdded);
      clearF.hidden = !state.f;

      document.querySelectorAll('#chips button.chip').forEach((b) => {
        const on = b.dataset.flt === state.filter;
        b.classList.toggle('on', on);
        b.setAttribute('aria-pressed', on ? 'true' : 'false');
      });

      document.querySelectorAll('#thRow th[data-k]').forEach((th) => {
        const k = th.dataset.k;
        let lbl = COLS.find((c) => c[0] === k)[1];
        let active = k === state.sort;
        if (k === 'published' && state.sort === 'added') {
          lbl = 'Added';
          active = true;
        } else if (k === 'source_type' && state.sort === 'source_type') {
          lbl = 'Source Type';
          active = true;
        } else if (k === 'source_type' && state.sort === 'source') {
          lbl = 'Format';
          active = true;
        }
        th.classList.toggle('sort-on', active);
        th.setAttribute('aria-sort', active ? (state.dir === -1 ? 'descending' : 'ascending') : 'none');
        th.innerHTML = active ? `${lbl}<span class="arr">${state.dir === -1 ? '↓' : '↑'}</span>` : lbl;
      });

      if (needle) {
        const shown = items.reduce((a, it) => a + (it.kind === 'paper' ? 1 : (it.showBookHeader ? 1 : 0) + it.visibleChapters.length), 0);
        cntEl.textContent = `Found ${shown} ${pluralEn(shown, 'result', 'results')}`;
      } else if (chipCount !== items.length) {
        cntEl.textContent = `Showing ${items.length} ${pluralEn(items.length, 'row', 'rows')} (${chipCount} records)`;
      } else {
        cntEl.textContent = `Showing ${items.length} ${pluralEn(items.length, 'record', 'records')}`;
      }
      resetEl.hidden = !(needle || state.filter !== 'all' || state.tag);
      syncExportBar(items);
      tbEl.querySelectorAll('input.book-chk').forEach((chk) => {
        const venue = chk.dataset.bookVenue;
        const grp = items.find((it) => it.kind === 'book' && it.venue === venue);
        if (!grp) return;
        const chIds = grp.chapters.map((x) => x.id);
        const selN = chIds.filter((cid) => state.selectedIds.has(cid)).length;
        chk.checked = chIds.length > 0 && selN === chIds.length;
        chk.indeterminate = selN > 0 && selN < chIds.length;
      });
      setCurrentViewState({
        f: state.f,
        filter: state.filter,
        tag: state.tag,
        sort: state.sort,
        dir: state.dir,
        openBooks: [...state.openBooks],
      });
    }

    fEl.addEventListener('input', () => {
      state.f = fEl.value;
      render();
    });
    fEl.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && state.f) {
        state.f = '';
        fEl.value = '';
        render();
      }
    });
    clearF.addEventListener('click', () => {
      state.f = '';
      fEl.value = '';
      fEl.focus();
      render();
    });
    dirEl.addEventListener('click', () => {
      state.dir *= -1;
      render();
    });
    $('#refresh').addEventListener('click', () => viewPapers(++navSeq, true));

    $('#chips').addEventListener('click', (e) => {
      const b = e.target.closest('button.chip');
      if (!b) return;
      state.filter = state.filter === b.dataset.flt && b.dataset.flt !== 'all' ? 'all' : b.dataset.flt;
      render();
    });

    document.querySelectorAll('[data-kpi-flt]').forEach((b) =>
      b.addEventListener('click', () => {
        const next = b.dataset.kpiFlt;
        state.filter = state.filter === next && next !== 'all' ? 'all' : next;
        render();
      }),
    );

    resetEl.addEventListener('click', () => {
      state.f = '';
      fEl.value = '';
      state.filter = 'all';
      state.tag = '';
      render();
    });

    $('#thRow').addEventListener('click', (e) => {
      const th = e.target.closest('th[data-k]');
      if (!th) return;
      let k = th.dataset.k;
      if (k === 'published' && state.sort === 'added') k = 'added';
      else if (k === 'source_type' && state.sort === 'source') k = 'source';
      if (state.sort === k) state.dir *= -1;
      else {
        state.sort = k;
        state.dir = SORT_DEF[k] ?? -1;
      }
      render();
    });

    tbEl.addEventListener('change', (e) => {
      const rowChk = e.target.closest('input.row-chk');
      if (rowChk) {
        const pid = rowChk.dataset.pid;
        if (rowChk.checked) state.selectedIds.add(pid);
        else state.selectedIds.delete(pid);
        render();
        return;
      }
      const bookChk = e.target.closest('input.book-chk');
      if (bookChk) {
        const venue = bookChk.dataset.bookVenue;
        const { items } = selectItems(ps, state);
        const grp = items.find((it) => it.kind === 'book' && it.venue === venue);
        if (grp) {
          for (const ch of grp.chapters) {
            if (bookChk.checked) state.selectedIds.add(ch.id);
            else state.selectedIds.delete(ch.id);
          }
          render();
        }
      }
    });

    selAllEl.addEventListener('change', () => {
      const { items } = selectItems(ps, state);
      const vis = visiblePaperIds(items);
      if (selAllEl.checked) vis.forEach((pid) => state.selectedIds.add(pid));
      else vis.forEach((pid) => state.selectedIds.delete(pid));
      render();
    });

    $('#clearSel').addEventListener('click', () => {
      state.selectedIds.clear();
      render();
    });

    exportBar.addEventListener('click', async (e) => {
      const btn = e.target.closest('button[data-exp]');
      if (!btn || !state.selectedIds.size) return;
      const act = btn.dataset.exp;
      const style = act === 'download' ? 'bibtex' : act;
      const prev = btn.textContent;
      btn.disabled = true;
      try {
        const idsParam = [...state.selectedIds].join(',');
        const res = await api(`/api/citations?ids=${encodeURIComponent(idsParam)}&style=${encodeURIComponent(style)}`);
        const text = res.citation || '';
        if (act === 'download') {
          const blob = new Blob([text + '\n'], { type: 'application/x-bibtex;charset=utf-8' });
          const a = document.createElement('a');
          a.href = URL.createObjectURL(blob);
          a.download = 'research_kb.bib';
          document.body.appendChild(a);
          a.click();
          setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 250);
          btn.textContent = 'Downloaded ✓';
        } else {
          const ok = await copyText(text);
          btn.textContent = ok ? `Copied (${res.count}) ✓` : 'Copy failed';
        }
      } catch {
        btn.textContent = 'Failed';
      } finally {
        setTimeout(() => {
          if (btn.isConnected) {
            btn.disabled = false;
            btn.textContent = prev;
          }
        }, 1600);
      }
    });

    tbEl.addEventListener('click', (e) => {
      if (e.target.closest('input.row-chk, input.book-chk, td.sel-col')) {
        const td = e.target.closest('td.sel-col');
        if (td && e.target === td) {
          const chk = td.querySelector('input[type="checkbox"]');
          if (chk) { chk.checked = !chk.checked; chk.dispatchEvent(new Event('change', { bubbles: true })); }
        }
        return;
      }
      const tagBtn = e.target.closest('button.tag-btn');
      if (tagBtn) {
        const t = tagBtn.dataset.tag || '';
        state.tag = state.tag === t ? '' : t;
        render();
        return;
      }
      const r = e.target.closest('tr.row-click');
      if (!r || shouldIgnoreRowClick(e)) return;
      if (r.dataset.book) {
        const b = r.dataset.book;
        if (state.openBooks.has(b)) state.openBooks.delete(b);
        else state.openBooks.add(b);
        render();
      } else if (r.dataset.href) {
        location.hash = r.dataset.href.slice(1);
      }
    });

    render();
  }

  /* ---------- View 2: Paper Detail ---------- */
  async function viewPaper(id, openHeading, seq, saved = null) {
    const [p, ps] = await Promise.all([api('/api/paper?id=' + encodeURIComponent(id)), loadPapers()]);
    if (seq !== navSeq) return;

    const meta = ps.find((x) => x.id === id) || {};
    setCurrentLabel(shortLabel(meta.title || id));
    const url = meta.url || `https://arxiv.org/abs/${id}`;
    const score = p.gate?.score ?? 0;
    const scoreCls = score >= 95 ? 'badge-green' : score >= 85 ? 'badge-amber' : 'badge-red';
    const tabs = [
      ['card', 'Card'],
      ['sections', `Sections (${p.sections.length})`],
      ['figures', `Figures (${p.figures.length})`],
      ['refs', `References (${p.refs.length})`],
      ['related', 'Related'],
      ['meta', 'Metadata'],
    ];

    $('#app').innerHTML = `
      ${renderBreadcrumb('#papers', 'Papers', id)}

      <div class="paper-head">
        <div class="paper-head-row">
          <h2>${esc(meta.title || id)}</h2>
          <div class="cite-actions">
            <button id="copyBibBtn" type="button" class="btn" title="Copy verified BibTeX citation">Copy BibTeX</button>
          </div>
        </div>
        <div class="paper-links" id="paperTagLinks">
          <a class="ext-link" href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(url.replace(/^https?:\/\//, ''))} ↗</a>
          ${meta.published ? `<span class="mono subtle">${esc(meta.published)}</span>` : ''}
          ${meta.venue ? `<span class="badge">${esc(meta.venue)}</span>` : ''}
          ${(meta.tags || []).map((t) => `<button type="button" class="tag-btn" data-tag="${esc(t)}">${esc(t)}</button>`).join('')}
        </div>
      </div>

      <div class="card kv-card">
        <table class="kv">
          <tr>
            <td>Text Source</td>
            <td>${renderSourceCell(inferSourceType(meta), meta.source || '')} <span class="subtle">${meta.source === 'book_markdown' ? 'original book Markdown' : 'HTML → LaTeX → PDF (highest score wins)'}</span></td>
          </tr>
          <tr>
            <td>Quality Score</td>
            <td><span class="badge ${scoreCls} mono">${score}</span> ${(p.gate?.issues || []).map((x) => `<span class="badge badge-red">${esc(x)}</span>`).join(' ')}</td>
          </tr>
          <tr>
            <td>Audit Defects</td>
            <td>${Object.keys(p.defects || {}).length ? renderDefectsCell(p.defects) : '<span class="badge badge-green">none</span>'}</td>
          </tr>
          <tr>
            <td>Size</td>
            <td class="mono">${num(meta.tokens || 0)} tokens · ${p.sections.length} sections · ${p.figures.length} figures · ${p.refs.length} refs</td>
          </tr>
          <tr>
            <td>Card</td>
            <td>${renderCardBadge(meta.card)} <span class="subtle">${meta.card === 'enriched' ? 'written by LLM' : 'rule-extracted from text'}</span></td>
          </tr>
          ${p.notes.length ? `<tr><td>Notes</td><td>${p.notes.map(esc).join('<br>')}</td></tr>` : ''}
        </table>
      </div>

      <div class="tabs" id="paperTabs" role="tablist">
        ${tabs.map(([k, lbl]) => `<button type="button" role="tab" data-t="${k}" aria-selected="false">${esc(lbl)}</button>`).join('')}
      </div>
      <div id="tabBody"></div>
    `;

    $('#paperTagLinks').addEventListener('click', (e) => {
      const tb = e.target.closest('button.tag-btn');
      if (!tb) return;
      state.tag = tb.dataset.tag || '';
      location.hash = 'papers';
    });

    $('#copyBibBtn').addEventListener('click', async () => {
      const btn = $('#copyBibBtn');
      const prev = btn.textContent;
      btn.disabled = true;
      try {
        const res = await api(`/api/citation?id=${encodeURIComponent(id)}&style=bibtex`);
        const ok = await copyText(res.citation || '');
        btn.textContent = ok ? 'Copied ✓' : 'Copy failed';
      } catch {
        btn.textContent = 'Unavailable';
      } finally {
        setTimeout(() => {
          if (btn.isConnected) {
            btn.disabled = false;
            btn.textContent = prev;
          }
        }, 1600);
      }
    });

    let secSeq = 0;
    let relSeq = 0;
    let currentSec = null;

    function segHtml(idPrefix) {
      return `<div class="seg-ctrl" data-seg="${idPrefix}" role="group" aria-label="View mode">
        <button type="button" data-view="formatted" class="${state.mdView === 'formatted' ? 'on' : ''}">Formatted</button>
        <button type="button" data-view="raw" class="${state.mdView === 'raw' ? 'on' : ''}">Raw</button>
      </div>`;
    }

    function renderDocBody(text, emptyMsg) {
      if (!text) return `<div class="empty-state">${esc(emptyMsg)}</div>`;
      if (state.mdView === 'raw') return `<div class="panel-pre"><pre class="code-body">${esc(text)}</pre></div>`;
      return `<div class="md-body">${renderMarkdown(text)}</div>`;
    }

    const renderers = {
      card: () => `<div class="card">
        <div class="reader-bar"><span>Paper Card</span>${segHtml('card')}</div>
        <div id="cardViewBody">${renderDocBody(p.card, 'No card available.')}</div>
      </div>`,
      meta: () => `<div class="card panel-pre"><pre class="code-body">${esc(p.meta || 'No metadata available.')}</pre></div>`,
      refs: () => (p.refs.length
        ? `<div class="card"><ol class="refs-list">${p.refs.map((r) => `<li>${esc(r)}</li>`).join('')}</ol></div>`
        : '<div class="card empty-state">No references.</div>'),
      related: () => '<div id="relBody"><div class="card empty-state">Loading related papers…</div></div>',
      figures: () => (p.figures.length
        ? `<div class="fig-grid">${p.figures.map((f) => `
            <article class="card fig-card">
              <div class="fig-img-wrap">
                <img loading="lazy" src="/figures/${encodeURIComponent(id)}/${encodeURIComponent(f.file)}" alt="${esc(f.caption || f.file)}">
              </div>
              <div class="fig-body">
                <div class="fig-meta">
                  <span class="badge mono">${f.page ? 'p. ' + f.page : 'Fig. ' + esc(f.label || f.figure)}</span>
                  ${f.full_page_fallback ? '<span class="badge badge-red">full page</span>' : ''}
                </div>
                <div class="fig-cap">${esc(f.caption)}</div>
              </div>
            </article>`).join('')}</div>`
        : '<div class="card empty-state">No figures.</div>'),
      sections: () => (p.sections.length
        ? `<div class="split">
            <div class="card toc-panel" id="tocPanel" role="navigation" aria-label="Table of contents">
              ${p.sections.map((s) => `<button type="button" class="toc-item" data-o="${s.sec_order}" data-h="${esc(s.heading)}" style="padding-left:${Math.max(0, (s.level - 2) * 14) + 8}px">
                <span>${esc(s.heading)}</span>
                <span class="toc-meta">${s.est_tokens}${s.is_appendix ? ' · app.' : ''}</span>
              </button>`).join('')}
            </div>
            <div class="card sec-panel">
              <div class="sec-head">
                <span id="secTitle" class="muted">Select a section</span>
                <div style="display:flex;align-items:center;gap:10px">
                  <span id="secTok" class="toc-meta"></span>
                  ${segHtml('sec')}
                </div>
              </div>
              <div id="secViewBody"><div class="empty-state">Click any section in the table of contents to read its text.</div></div>
            </div>
          </div>`
        : '<div class="card empty-state">No sections.</div>'),
    };

    function bindSegToggle(container, onSwitch) {
      const seg = container.querySelector('.seg-ctrl');
      if (!seg) return;
      seg.addEventListener('click', (e) => {
        const b = e.target.closest('button[data-view]');
        if (!b || b.dataset.view === state.mdView) return;
        state.mdView = b.dataset.view;
        seg.querySelectorAll('button').forEach((x) => x.classList.toggle('on', x.dataset.view === state.mdView));
        onSwitch();
      });
    }

    async function loadRelated() {
      const myRel = ++relSeq;
      try {
        const data = await api(`/api/related?id=${encodeURIComponent(id)}&k=8`);
        if (seq !== navSeq || myRel !== relSeq) return;
        const el = $('#relBody');
        if (!el) return;
        const citeList = (arr, title) => (arr.length
          ? `<div class="related-group"><h3>${esc(title)} (${arr.length})</h3><div class="hit-list">${arr.map((c) => `
              <article class="card hit-card" data-href="#paper/${encodeURIComponent(c.paper_id)}">
                <div class="hit-top">
                  <a class="hit-title" href="#paper/${encodeURIComponent(c.paper_id)}">${esc(c.title)}</a>
                  <span class="badge mono">${esc(c.match_method)}</span>
                </div>
                <div class="hit-meta"><span class="mono">${esc(c.paper_id)}</span>${c.published ? `<span class="mono">${esc(c.published.slice(0, 10))}</span>` : ''}${c.venue ? `<span>${esc(c.venue)}</span>` : ''}</div>
              </article>`).join('')}</div></div>`
          : '');
        const relCards = data.related.length
          ? `<div class="related-group"><h3>Semantically Related (${data.related.length})</h3><div class="hit-list">${data.related.map((r) => `
              <article class="card hit-card" data-href="#paper/${encodeURIComponent(r.paper_id)}">
                <div class="hit-top">
                  <a class="hit-title" href="#paper/${encodeURIComponent(r.paper_id)}">${esc(r.title)}</a>
                  <span class="badge badge-blue mono">sim ${Number(r.similarity).toFixed(3)}</span>
                </div>
                <div class="hit-meta"><span class="mono">${esc(r.paper_id)}</span>${r.published ? `<span class="mono">${esc(r.published.slice(0, 10))}</span>` : ''}${(r.tags || []).map((t) => `<span class="badge">${esc(t)}</span>`).join('')}</div>
                ${r.thesis ? `<div class="hit-snippet">${esc(r.thesis)}</div>` : ''}
              </article>`).join('')}</div></div>`
          : '<div class="card empty-state">No semantic neighbors indexed yet.</div>';
        el.innerHTML = citeList(data.cited_by || [], 'Cited By in Library') + citeList(data.cites || [], 'Cites in Library') + relCards;
        el.addEventListener('click', (e) => {
          const card = e.target.closest('.hit-card');
          if (!card || shouldIgnoreRowClick(e)) return;
          location.hash = card.dataset.href.slice(1);
        });
      } catch (err) {
        if (seq !== navSeq || myRel !== relSeq) return;
        const el = $('#relBody');
        if (el) el.innerHTML = `<div class="callout callout-error">${esc(err.message)}</div>`;
      }
    }

    let activeTab = 'card';
    let activeSecOrder = null;

    async function loadSection(btn) {
      const mySec = ++secSeq;
      activeSecOrder = btn.dataset.o;
      setCurrentViewState({ tab: activeTab, secOrder: activeSecOrder });
      document.querySelectorAll('#tocPanel .toc-item').forEach((x) => x.classList.toggle('on', x === btn));
      const titleEl = $('#secTitle');
      const tokEl = $('#secTok');
      const bodyWrap = $('#secViewBody');
      if (titleEl) titleEl.textContent = btn.dataset.h || 'Loading…';
      if (tokEl) tokEl.textContent = btn.querySelector('.toc-meta')?.textContent || '';
      if (bodyWrap) bodyWrap.innerHTML = '<div class="empty-state">Loading…</div>';
      try {
        const s = await api(`/api/section?id=${encodeURIComponent(id)}&order=${encodeURIComponent(btn.dataset.o)}`);
        if (seq !== navSeq || mySec !== secSeq) return;
        currentSec = s;
        const curWrap = $('#secViewBody');
        const curTitle = $('#secTitle');
        if (curTitle && s.heading) {
          curTitle.className = '';
          curTitle.textContent = s.heading;
        }
        if (curWrap) curWrap.innerHTML = renderDocBody(s.content || '', 'Empty section.');
      } catch (err) {
        if (seq !== navSeq || mySec !== secSeq) return;
        const curWrap = $('#secViewBody');
        if (curWrap) curWrap.innerHTML = `<div class="callout callout-error" style="margin:14px">${esc(err.message)}</div>`;
      }
    }

    function openTab(t) {
      activeTab = renderers[t] ? t : 'card';
      if (activeTab !== 'sections') activeSecOrder = null;
      setCurrentViewState({ tab: activeTab, secOrder: activeSecOrder });
      document.querySelectorAll('#paperTabs button').forEach((b) => {
        const on = b.dataset.t === activeTab;
        b.classList.toggle('on', on);
        b.setAttribute('aria-selected', on ? 'true' : 'false');
      });
      const host = $('#tabBody');
      host.innerHTML = renderers[activeTab]();
      if (activeTab === 'card') {
        bindSegToggle(host, () => {
          const el = $('#cardViewBody');
          if (el) el.innerHTML = renderDocBody(p.card, 'No card available.');
        });
      } else if (activeTab === 'sections') {
        currentSec = null;
        bindSegToggle(host, () => {
          if (currentSec) {
            const el = $('#secViewBody');
            if (el) el.innerHTML = renderDocBody(currentSec.content || '', 'Empty section.');
          }
        });
        const toc = $('#tocPanel');
        if (toc) {
          toc.addEventListener('click', (e) => {
            const btn = e.target.closest('.toc-item');
            if (btn) loadSection(btn);
          });
        }
      } else if (activeTab === 'related') {
        return loadRelated();
      }
      return undefined;
    }

    $('#paperTabs').addEventListener('click', (e) => {
      const b = e.target.closest('button[data-t]');
      if (b) openTab(b.dataset.t);
    });

    if (openHeading) {
      openTab('sections');
      const items = [...document.querySelectorAll('#tocPanel .toc-item')];
      const match = items.find((x) => x.dataset.h === openHeading) || items.find((x) => (x.dataset.h || '').startsWith(openHeading));
      if (match) await loadSection(match);
    } else if (saved?.tab && renderers[saved.tab]) {
      const maybePromise = openTab(saved.tab);
      if (saved.tab === 'related' && maybePromise) {
        await maybePromise;
      } else if (saved.tab === 'sections' && saved.secOrder !== undefined && saved.secOrder !== null) {
        const items = [...document.querySelectorAll('#tocPanel .toc-item')];
        const match = items.find((x) => x.dataset.o === String(saved.secOrder));
        if (match) await loadSection(match);
      }
    } else {
      openTab('card');
    }
  }

  /* ---------- View 3: Search ---------- */
  async function viewSearch(seq, saved = null) {
    if (seq !== navSeq) return;
    if (saved) {
      state.q = saved.q ?? '';
      state.mode = saved.mode || 'hybrid';
      state.scope = saved.scope || 'all';
      state.k = saved.k ? +saved.k : 10;
    }
    const syncSearchSnap = () => {
      setCurrentLabel(state.q.trim() ? `Search: ${shortLabel(state.q.trim(), 24)}` : 'Search');
      setCurrentViewState({ q: state.q, mode: state.mode, scope: state.scope, k: state.k });
    };
    syncSearchSnap();

    $('#app').innerHTML = `
      <div class="page-head">
        <div>
          <h2>Library Search</h2>
          <p class="muted">Same hybrid retrieval (BM25 + local embeddings) used by agents over MCP. The first query takes a moment while the embedding model loads.</p>
        </div>
      </div>

      <form id="sform" class="card search-form">
        <div class="search-box">
          ${ICONS.search}
          <input id="q" type="text" autocomplete="off" spellcheck="false" placeholder="Query the library just like an agent would…" aria-label="Search query">
          <button id="clearQ" type="button" class="clear-btn" title="Clear" aria-label="Clear" hidden>×</button>
          <kbd>/</kbd>
        </div>
        <div id="modeHost"></div>
        <div id="scopeHost"></div>
        <div id="kHost"></div>
        <button id="go" type="submit" class="btn btn-primary">Search</button>
      </form>

      <div id="res"></div>
    `;

    const qEl = $('#q');
    const clearQ = $('#clearQ');
    const goBtn = $('#go');

    const modeCtrl = mountGeistSelect($('#modeHost'), {
      id: 'mode',
      ariaLabel: 'Search mode',
      prefix: 'Mode',
      options: [
        { value: 'hybrid', label: 'Hybrid' },
        { value: 'bm25', label: 'BM25' },
        { value: 'semantic', label: 'Semantic' },
      ],
      value: state.mode,
      onChange: (v) => { state.mode = v; syncSearchSnap(); },
    });

    const scopeCtrl = mountGeistSelect($('#scopeHost'), {
      id: 'scope',
      ariaLabel: 'Search scope',
      prefix: 'Scope',
      options: [
        { value: 'all', label: 'All' },
        { value: 'cards', label: 'Cards' },
        { value: 'sections', label: 'Sections' },
      ],
      value: state.scope,
      onChange: (v) => { state.scope = v; syncSearchSnap(); },
    });

    const kCtrl = mountGeistSelect($('#kHost'), {
      id: 'k',
      ariaLabel: 'Result limit',
      options: [
        { value: '5', label: 'Top 5' },
        { value: '10', label: 'Top 10' },
        { value: '25', label: 'Top 25' },
      ],
      value: String(state.k),
      align: 'right',
      onChange: (v) => { state.k = +v; syncSearchSnap(); },
    });

    qEl.value = state.q;
    clearQ.hidden = !state.q;

    qEl.addEventListener('input', () => {
      state.q = qEl.value;
      clearQ.hidden = !state.q;
      syncSearchSnap();
    });
    clearQ.addEventListener('click', () => {
      state.q = '';
      qEl.value = '';
      clearQ.hidden = true;
      syncSearchSnap();
      qEl.focus();
    });

    let searchSeq = 0;
    async function run() {
      state.q = qEl.value;
      state.mode = modeCtrl.getValue();
      state.scope = scopeCtrl.getValue();
      state.k = +kCtrl.getValue();
      syncSearchSnap();
      if (!state.q.trim()) return;

      const mySearch = ++searchSeq;
      goBtn.disabled = true;
      goBtn.textContent = 'Searching…';
      $('#res').innerHTML = '<div class="empty-state">Searching…</div>';
      const t0 = performance.now();
      try {
        const qs = `q=${encodeURIComponent(state.q)}&mode=${encodeURIComponent(state.mode)}&scope=${encodeURIComponent(state.scope)}&k=${state.k}`;
        const hs = await api(`/api/search?${qs}`);
        if (seq !== navSeq || mySearch !== searchSeq) return;
        const ms = Math.round(performance.now() - t0);
        if (!hs.length) {
          $('#res').innerHTML = `<div class="card empty-state">No results found in ${ms} ms.</div>`;
          return;
        }
        $('#res').innerHTML = `
          <div class="meta-bar"><span class="subtle">${hs.length} ${pluralEn(hs.length, 'result', 'results')} · <span class="mono">${ms} ms</span></span></div>
          <div class="hit-list" id="hitList">
            ${hs.map((h, i) => `
              <article class="card hit-card" data-id="${esc(h.id)}" data-h="${esc(h.section || '')}">
                <div class="hit-top">
                  <a class="hit-title" href="#paper/${encodeURIComponent(h.id)}"><span class="mono subtle">${i + 1}.</span> ${esc(h.title)}</a>
                  <span class="badge badge-blue mono">${esc(h.match)} · ${h.score}</span>
                </div>
                <div class="hit-meta">
                  <span class="mono">${esc(h.id)}</span>
                  <span>section: ${esc(h.section || '—')}</span>
                </div>
                <div class="hit-snippet">${esc(h.snippet)}</div>
              </article>`).join('')}
          </div>
        `;
        $('#hitList').addEventListener('click', (e) => {
          const card = e.target.closest('.hit-card');
          if (!card) return;
          const link = e.target.closest('a.hit-title');
          if (link) {
            pendingHeading = card.dataset.h || null;
            return;
          }
          if (shouldIgnoreRowClick(e)) return;
          pendingHeading = card.dataset.h || null;
          location.hash = 'paper/' + encodeURIComponent(card.dataset.id);
        });
      } catch (err) {
        if (seq !== navSeq || mySearch !== searchSeq) return;
        $('#res').innerHTML = `<div class="callout callout-error">${esc(err.message)}</div>`;
      } finally {
        if (seq === navSeq && mySearch === searchSeq) {
          goBtn.disabled = false;
          goBtn.textContent = 'Search';
        }
      }
    }

    $('#sform').addEventListener('submit', (e) => {
      e.preventDefault();
      run();
    });
    if (!saved) qEl.focus();
    if (state.q.trim()) await run();
  }

  /* ---------- View 4: Checks ---------- */
  async function viewChecks(seq) {
    setCurrentLabel('Checks');
    const [ps, ctRows, graph] = await Promise.all([
      loadPapers(),
      api('/api/cross-tier').catch(() => []),
      api('/api/citations-graph').catch(() => ({ nodes: [], edges: [] })),
    ]);
    if (seq !== navSeq) return;
    const bad = ps.filter((p) => defectTotal(p.defects) > 0);
    const clean = ps.length - bad.length;

    const ctChecked = ctRows.filter((r) => r.status !== 'skipped');
    const ctFlagged = ctChecked.filter((r) => r.status === 'flagged');
    const ctOk = ctChecked.length - ctFlagged.length;
    const ctSkip = ctRows.length - ctChecked.length;

    function buildCitationSvg(g) {
      const nodes = g?.nodes || [];
      const edges = g?.edges || [];
      if (!nodes.length || !edges.length) {
        return '<div class="card empty-state">No internal citation edges found yet.</div>';
      }
      const W = 920;
      const H = 380;
      const cx = W / 2;
      const cy = H / 2;
      const hubs = nodes.filter((n) => n.in_degree >= 2);
      const outer = nodes.filter((n) => n.in_degree < 2);
      const pos = new Map();

      if (hubs.length === 1) {
        pos.set(hubs[0].id, { x: cx, y: cy });
      } else {
        const hr = Math.min(95, 42 + hubs.length * 16);
        hubs.forEach((n, i) => {
          const ang = (2 * Math.PI * i) / hubs.length - Math.PI / 2;
          pos.set(n.id, { x: cx + hr * Math.cos(ang), y: cy + hr * 0.72 * Math.sin(ang) });
        });
      }

      const ox = Math.min(365, 220 + outer.length * 7);
      const oy = Math.min(148, 118 + outer.length * 2.5);
      const outerList = hubs.length ? outer : nodes;
      outerList.forEach((n, i) => {
        const ang = (2 * Math.PI * i) / Math.max(outerList.length, 1) - Math.PI / 2;
        pos.set(n.id, { x: cx + ox * Math.cos(ang), y: cy + oy * Math.sin(ang) });
      });

      const edgePaths = edges.map((e, idx) => {
        const a = pos.get(e.source);
        const b = pos.get(e.target);
        if (!a || !b) return '';
        const mx = (a.x + b.x) / 2;
        const my = (a.y + b.y) / 2;
        const dx = b.x - a.x;
        const dy = b.y - a.y;
        const len = Math.hypot(dx, dy) || 1;
        const curve = 14;
        const qx = mx - (dy / len) * curve;
        const qy = my + (dx / len) * curve;
        return `<path class="cg-edge" data-idx="${idx}" data-src="${esc(e.source)}" data-dst="${esc(e.target)}" d="M ${a.x.toFixed(1)} ${a.y.toFixed(1)} Q ${qx.toFixed(1)} ${qy.toFixed(1)} ${b.x.toFixed(1)} ${b.y.toFixed(1)}" marker-end="url(#cg-arrow)"/>`;
      }).join('');

      const nodeEls = nodes.map((n) => {
        const p = pos.get(n.id);
        if (!p) return '';
        const r = Math.min(20, 7 + n.in_degree * 2.4);
        const isHub = n.in_degree >= 2;
        const lbl = n.id.length > 16 ? n.id.slice(0, 15) + '…' : n.id;
        const dy = p.y >= cy ? r + 13 : -(r + 6);
        return `<g class="cg-node${isHub ? ' is-hub' : ''}" data-nid="${esc(n.id)}" data-title="${esc(n.title)}" data-in="${n.in_degree}" data-out="${n.out_degree}" transform="translate(${p.x.toFixed(1)},${p.y.toFixed(1)})" tabindex="0" role="link" aria-label="${esc(n.title)}">
          <circle r="${r.toFixed(1)}"/>
          <text y="${dy.toFixed(1)}" text-anchor="middle">${esc(lbl)}</text>
        </g>`;
      }).join('');

      return `<div class="card cg-card">
        <div id="cgInfo" class="cg-info muted">Hover a node to highlight its citation links · Click any node to open the paper.</div>
        <div class="cg-wrap">
          <svg id="cgSvg" class="cg-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="Internal library citation graph">
            <defs>
              <marker id="cg-arrow" viewBox="0 0 10 10" refX="14" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                <path d="M 0 1.5 L 9 5 L 0 8.5 z" fill="currentColor"/>
              </marker>
            </defs>
            <g class="cg-edges">${edgePaths}</g>
            <g class="cg-nodes">${nodeEls}</g>
          </svg>
        </div>
      </div>`;
    }

    const titleById = Object.fromEntries(ps.map((p) => [p.id, p.title]));

    $('#app').innerHTML = `
      <section class="section-block">
        <div class="section-head">
          <div>
            <h2>Extraction Audit</h2>
            <p class="muted">Detectors from <span class="mono">evals/extraction_audit.py</span> across current files.</p>
          </div>
          <span class="badge ${bad.length ? 'badge-amber' : 'badge-green'} mono">Clean: ${clean} / ${ps.length}</span>
        </div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>ID</th><th>Paper</th><th>Defects</th></tr></thead>
            <tbody id="auditTb">
              ${bad.length
                ? bad.map((p) => `<tr class="row-click" data-href="#paper/${encodeURIComponent(p.id)}">
                    <td class="mono">${esc(p.id)}</td>
                    <td class="w"><a class="row-link" href="#paper/${encodeURIComponent(p.id)}">${esc(p.title)}</a></td>
                    <td class="w">${renderDefectsCell(p.defects)}</td>
                  </tr>`).join('')
                : '<tr><td colspan="3"><div class="empty-state">No defects found.</div></td></tr>'}
            </tbody>
          </table>
        </div>
      </section>

      <section class="section-block">
        <div class="section-head">
          <div>
            <h2>Retrieval Quality</h2>
            <p class="muted">Recall@1 / Recall@5 on query benchmarks in <span class="mono">evals/</span>. Takes around a minute.</p>
          </div>
        </div>
        <div class="eval-actions" id="evalBtns">
          <button type="button" class="btn" data-s="retrieval_queries.yaml">Core Benchmark</button>
          <button type="button" class="btn" data-s="retrieval_queries_hard.yaml">Hard Benchmark</button>
        </div>
        <div id="ev"></div>
      </section>

      <section class="section-block">
        <div class="section-head">
          <div>
            <h2>HTML vs. LaTeX Cross-Tier Audit</h2>
            <p class="muted">Deterministic numeric overlap report from <span class="mono">logs/cross_tier_report.json</span> (0 LLM tokens).</p>
          </div>
          <div class="ct-badges">
            <span class="badge mono">Checked: ${ctChecked.length}</span>
            <span class="badge badge-green mono">OK: ${ctOk}</span>
            <span class="badge ${ctFlagged.length ? 'badge-amber' : 'badge-green'} mono">Flagged: ${ctFlagged.length}</span>
            ${ctSkip ? `<span class="badge mono">Skipped: ${ctSkip}</span>` : ''}
          </div>
        </div>
        ${ctRows.length ? `
          <div class="table-wrap">
            <table>
              <thead><tr><th>ID</th><th>Status</th><th class="n">Gate H / L</th><th class="n">Tables H / L</th><th class="n">Tbl Overlap</th><th class="n">Body Overlap</th><th>LaTeX-only sample</th></tr></thead>
              <tbody id="ctTb">
                ${[...ctRows].sort((a, b) => (a.status === 'flagged' ? -1 : 1) - (b.status === 'flagged' ? -1 : 1) || collator.compare(b.paper_id, a.paper_id)).map((r) => {
                  const stCls = r.status === 'flagged' ? 'badge-amber' : r.status === 'ok' ? 'badge-green' : '';
                  const sample = (r.table_latex_only || []).slice(0, 4).join(', ');
                  return `<tr class="row-click" data-href="#paper/${encodeURIComponent(r.paper_id)}">
                    <td class="mono"><a class="row-link" href="#paper/${encodeURIComponent(r.paper_id)}">${esc(r.paper_id)}</a></td>
                    <td><span class="badge ${stCls}">${esc(r.status)}</span></td>
                    <td class="n mono">${r.status === 'skipped' ? '—' : `${r.html_score} / ${r.latex_score}`}</td>
                    <td class="n mono">${r.status === 'skipped' ? '—' : `${r.html_tables} / ${r.latex_tables}`}</td>
                    <td class="n mono">${r.status === 'skipped' ? '—' : Number(r.table_num_overlap || 0).toFixed(2)}</td>
                    <td class="n mono">${r.status === 'skipped' ? '—' : Number(r.body_num_overlap || 0).toFixed(2)}</td>
                    <td class="w mono subtle">${esc(r.status === 'skipped' ? (r.reason || '') : (sample || '—'))}</td>
                  </tr>`;
                }).join('')}
              </tbody>
            </table>
          </div>` : '<div class="card empty-state">No cross-tier report generated yet. Run <span class="mono">evals/cross_tier_check.py --out logs/cross_tier_report.json</span>.</div>'}
      </section>

      <section class="section-block">
        <div class="section-head">
          <div>
            <h2>Internal Citation Graph</h2>
            <p class="muted">Cross-paper citations resolved from <span class="mono">refs/*.json</span> inside your library.</p>
          </div>
          <span class="badge mono">${(graph.nodes || []).length} nodes · ${(graph.edges || []).length} edges</span>
        </div>
        ${buildCitationSvg(graph)}
        ${(graph.edges || []).length ? `
          <div class="table-wrap" style="margin-top:12px">
            <table>
              <thead><tr><th>Citing Paper</th><th>Cited Paper</th><th>Match</th></tr></thead>
              <tbody id="cgTb">
                ${graph.edges.map((e) => `<tr>
                  <td class="w"><a class="row-link" href="#paper/${encodeURIComponent(e.source)}">${esc(titleById[e.source] || e.source)}</a> <span class="mono subtle">${esc(e.source)}</span></td>
                  <td class="w"><a class="row-link" href="#paper/${encodeURIComponent(e.target)}">${esc(titleById[e.target] || e.target)}</a> <span class="mono subtle">${esc(e.target)}</span></td>
                  <td><span class="badge mono">${esc(e.method || 'ref')}</span></td>
                </tr>`).join('')}
              </tbody>
            </table>
          </div>` : ''}
      </section>
    `;

    $('#auditTb').addEventListener('click', (e) => {
      const r = e.target.closest('tr.row-click');
      if (!r || shouldIgnoreRowClick(e)) return;
      location.hash = r.dataset.href.slice(1);
    });

    const ctTb = $('#ctTb');
    if (ctTb) {
      ctTb.addEventListener('click', (e) => {
        const r = e.target.closest('tr.row-click');
        if (!r || shouldIgnoreRowClick(e)) return;
        location.hash = r.dataset.href.slice(1);
      });
    }

    const cgSvg = $('#cgSvg');
    const cgInfo = $('#cgInfo');
    if (cgSvg && cgInfo) {
      const resetInfo = () => {
        cgSvg.classList.remove('has-hover');
        cgSvg.querySelectorAll('.is-hl').forEach((el) => el.classList.remove('is-hl'));
        cgInfo.textContent = 'Hover a node to highlight its citation links · Click any node to open the paper.';
      };
      const highlightNode = (node) => {
        const nid = node.dataset.nid;
        cgSvg.classList.add('has-hover');
        cgSvg.querySelectorAll('.is-hl').forEach((el) => el.classList.remove('is-hl'));
        const connected = new Set([nid]);
        cgSvg.querySelectorAll('.cg-edge').forEach((edge) => {
          if (edge.dataset.src === nid || edge.dataset.dst === nid) {
            edge.classList.add('is-hl');
            connected.add(edge.dataset.src);
            connected.add(edge.dataset.dst);
          }
        });
        cgSvg.querySelectorAll('.cg-node').forEach((n) => {
          if (connected.has(n.dataset.nid)) n.classList.add('is-hl');
        });
        cgInfo.innerHTML = `<span class="mono">${esc(nid)}</span> — <strong>${esc(node.dataset.title)}</strong> <span class="subtle">(cited by ${node.dataset.in} · cites ${node.dataset.out})</span>`;
      };
      cgSvg.addEventListener('mouseover', (e) => {
        const node = e.target.closest('.cg-node');
        if (node) highlightNode(node);
      });
      cgSvg.addEventListener('mouseleave', resetInfo);
      cgSvg.addEventListener('focusin', (e) => {
        const node = e.target.closest('.cg-node');
        if (node) highlightNode(node);
      });
      cgSvg.addEventListener('focusout', resetInfo);
      cgSvg.addEventListener('click', (e) => {
        const node = e.target.closest('.cg-node');
        if (node) location.hash = 'paper/' + encodeURIComponent(node.dataset.nid);
      });
      cgSvg.addEventListener('keydown', (e) => {
        const node = e.target.closest('.cg-node');
        if (node && (e.key === 'Enter' || e.key === ' ')) {
          e.preventDefault();
          location.hash = 'paper/' + encodeURIComponent(node.dataset.nid);
        }
      });
    }

    let evalSeq = 0;
    $('#evalBtns').addEventListener('click', async (e) => {
      const btn = e.target.closest('button[data-s]');
      if (!btn) return;
      const myEval = ++evalSeq;
      const allBtns = [...document.querySelectorAll('#evalBtns button')];
      allBtns.forEach((b) => (b.disabled = true));
      $('#ev').innerHTML = '<div class="card empty-state">Running retrieval evaluation…</div>';
      try {
        const res = await api('/api/eval?set=' + encodeURIComponent(btn.dataset.s));
        if (seq !== navSeq || myEval !== evalSeq) return;
        $('#ev').innerHTML = `
          <div class="table-wrap">
            <table>
              <thead><tr><th>Mode</th><th class="n">Queries</th><th class="n">Recall@1</th><th class="n">Recall@5</th><th>Misses (expected paper not in top-5)</th></tr></thead>
              <tbody>
                ${Object.entries(res).map(([m, r]) => `<tr>
                  <td><span class="badge mono">${esc(m)}</span></td>
                  <td class="n">${r.n}</td>
                  <td class="n">${r.r1}</td>
                  <td class="n">${r.r5}</td>
                  <td class="w">${r.misses.length
                    ? r.misses.map((x) => `<div>${esc(x.q)} <span class="subtle">expected ${esc(x.want.join(', '))}, got ${esc(x.got.join(', '))}</span></div>`).join('')
                    : '<span class="badge badge-green">no misses</span>'}</td>
                </tr>`).join('')}
              </tbody>
            </table>
          </div>
        `;
      } catch (err) {
        if (seq !== navSeq || myEval !== evalSeq) return;
        $('#ev').innerHTML = `<div class="callout callout-error">${esc(err.message)}</div>`;
      } finally {
        if (seq === navSeq && myEval === evalSeq) {
          allBtns.forEach((b) => (b.disabled = false));
        }
      }
    });
  }

  /* ---------- View 5: MCP Calls Log ---------- */
  async function viewCalls(seq) {
    setCurrentLabel('Logs');
    const cs = await api('/api/calls');
    if (seq !== navSeq) return;

    const sessions = [];
    for (const c of cs) {
      let s = sessions.find((x) => x.pid === c.pid);
      if (!s) {
        s = { pid: c.pid, calls: [] };
        sessions.push(s);
      }
      s.calls.push(c);
    }

    const totalTok = cs.reduce((a, c) => a + (c.tokens || 0), 0);
    const avgMs = cs.length ? Math.round(cs.reduce((a, c) => a + (c.ms || 0), 0) / cs.length) : 0;
    const argTxt = (a = {}) => (a.query !== undefined
      ? `"${a.query}" ${a.mode || ''}${a.scope && a.scope !== 'all' ? ' ' + a.scope : ''}${a.tag ? ' tag=' + a.tag : ''}`.trim()
      : Object.entries(a)
        .filter(([k, v]) => v !== null && v !== undefined && !['max_tokens', 'limit', 'offset', 'top_k'].includes(k))
        .map(([k, v]) => (k === 'paper_id' ? v : `${k}=${Array.isArray(v) ? v.length + ' items' : v}`))
        .join(' · '));

    $('#app').innerHTML = `
      <div class="page-head">
        <div>
          <h2>MCP Call Log</h2>
          <p class="muted">Every <span class="mono">research-kb</span> tool call recorded in <span class="mono">logs/mcp_calls.jsonl</span>: query, matches, latency, and tokens returned to context.</p>
        </div>
        <button id="refreshCalls" type="button" class="btn">${ICONS.refresh}<span>Refresh</span></button>
      </div>

      <section class="kpi-grid kpi-grid-4" aria-label="Call log summary">
        <div class="kpi"><span class="kpi-label">Sessions</span><span class="kpi-val">${num(sessions.length)}</span></div>
        <div class="kpi"><span class="kpi-label">Calls</span><span class="kpi-val">${num(cs.length)}</span></div>
        <div class="kpi"><span class="kpi-label">Tokens Returned</span><span class="kpi-val">${num(totalTok)}</span></div>
        <div class="kpi"><span class="kpi-label">Avg Latency</span><span class="kpi-val">${num(avgMs)} ms</span></div>
      </section>

      ${sessions.length
        ? sessions.map((s) => {
          const sumTok = s.calls.reduce((a, c) => a + (c.tokens || 0), 0);
          const started = s.calls[s.calls.length - 1]?.ts || '';
          const cwd = s.calls[0]?.cwd || '';
          return `
            <section class="card session-card">
              <div class="session-head">
                <h3>Session <span class="mono">${esc(started)}</span></h3>
                <div class="session-stats">
                  ${cwd ? `<span class="badge mono">${esc(cwd)}</span>` : ''}
                  <span class="badge mono">${s.calls.length} ${pluralEn(s.calls.length, 'call', 'calls')}</span>
                  <span class="badge mono">${num(sumTok)} tokens</span>
                </div>
              </div>
              <div style="overflow-x:auto">
                <table>
                  <thead><tr><th>Time</th><th>Tool</th><th>Query</th><th class="n">Tokens</th><th class="n">ms</th><th>Result</th></tr></thead>
                  <tbody>
                    ${s.calls.map((c) => `<tr>
                      <td class="mono subtle">${esc((c.ts || '').slice(11))}</td>
                      <td><span class="badge mono">${esc(c.tool)}</span></td>
                      <td class="w">${esc(argTxt(c.args))}</td>
                      <td class="n">${num(c.tokens || 0)}</td>
                      <td class="n">${num(c.ms || 0)}</td>
                      <td class="w">${c.error
                        ? `<span class="badge badge-red">${esc(c.error)}</span>`
                        : c.found && c.found.length
                          ? `<div class="found-list">${c.found.map((f) => `<span>${esc(f)}</span>`).join('')}</div>`
                          : ''}</td>
                    </tr>`).join('')}
                  </tbody>
                </table>
              </div>
            </section>`;
        }).join('')
        : '<div class="card empty-state">No tool calls logged yet.</div>'}
    `;

    $('#refreshCalls').addEventListener('click', () => viewCalls(++navSeq));
  }

  /* ---------- View 6: Bookshelf (Real PDF Covers) ---------- */
  async function viewBookshelf(seq, force = false, saved = null) {
    if (saved) {
      state.bookQ = saved.bookQ ?? '';
      state.bookSort = saved.bookSort || 'modified';
      state.bookFilter = saved.bookFilter || 'all';
    }
    setCurrentLabel('Bookshelf');
    let books;
    try {
      books = await loadBookshelf(force);
    } catch (err) {
      if (seq !== navSeq) return;
      const hint = String(err.message || '').toLowerCase().includes('not found')
        ? 'The running dashboard/app.py process does not have /api/bookshelf yet — click "Restart" in the top right.'
        : err.message;
      $('#app').innerHTML = `<div class="callout callout-error">${esc(hint)}</div>`;
      return;
    }
    if (seq !== navSeq) return;

    const countLbl = `${books.length} ${pluralEn(books.length, 'book', 'books')}`;
    const showControls = books.length > 1;
    const indexedCnt = books.filter((b) => (b.indexed_chapters || 0) > 0).length;
    const pdfOnlyCnt = books.length - indexedCnt;

    $('#app').innerHTML = `
      <div class="shelf-head">
        <div class="shelf-title-row">
          <h2>Bookshelf</h2>
          <span id="shelfCount" class="mono subtle">${esc(countLbl)}</span>
        </div>
        <div class="shelf-controls">
          ${showControls ? `
            <div class="search-box shelf-search">
              ${ICONS.search}
              <input id="bookFilter" type="text" autocomplete="off" spellcheck="false" placeholder="Filter books…" aria-label="Filter books">
              <button id="clearBookF" type="button" class="clear-btn" title="Clear filter" aria-label="Clear filter" hidden>×</button>
              <kbd title="Press / to focus search">/</kbd>
            </div>
            <div id="bookSortHost"></div>` : ''}
          <button id="refreshShelf" type="button" class="btn btn-icon" title="Rescan bookshelf folder" aria-label="Rescan bookshelf folder">${ICONS.refresh}</button>
        </div>
      </div>
      ${showControls ? `
        <div class="chips" id="bookChips" role="group" aria-label="Bookshelf filter" style="margin-bottom:20px">
          <button type="button" class="chip" data-bf="all" aria-pressed="false">All<span class="chip-n">${books.length}</span></button>
          <button type="button" class="chip" data-bf="indexed" aria-pressed="false">Indexed<span class="chip-n">${indexedCnt}</span></button>
          <button type="button" class="chip" data-bf="pdf" aria-pressed="false">PDF only<span class="chip-n">${pdfOnlyCnt}</span></button>
        </div>` : ''}
      <div id="shelfBody"></div>
    `;

    const bodyEl = $('#shelfBody');
    const countEl = $('#shelfCount');
    const filterEl = $('#bookFilter');
    const clearEl = $('#clearBookF');

    let bookSortCtrl = null;
    if (showControls) {
      bookSortCtrl = mountGeistSelect($('#bookSortHost'), {
        id: 'bookSort',
        ariaLabel: 'Sort books by',
        prefix: 'Sort',
        options: [
          { value: 'modified', label: 'Recently Added' },
          { value: 'title', label: 'Title' },
          { value: 'pages', label: 'Pages' },
          { value: 'size', label: 'File Size' },
        ],
        value: state.bookSort,
        align: 'right',
        onChange: (val) => {
          state.bookSort = val;
          renderShelf();
        },
      });
    }

    if (filterEl) filterEl.value = state.bookQ;

    function renderShelf() {
      const needle = (state.bookQ || '').trim().toLowerCase();
      let list = books.filter((b) => {
        if (state.bookFilter === 'indexed' && !(b.indexed_chapters > 0)) return false;
        if (state.bookFilter === 'pdf' && b.indexed_chapters > 0) return false;
        if (needle && !`${b.title} ${b.author} ${b.filename}`.toLowerCase().includes(needle)) return false;
        return true;
      });
      list = [...list].sort((a, b) => {
        if (state.bookSort === 'title') return collator.compare(a.title, b.title);
        if (state.bookSort === 'pages') return (b.pages || 0) - (a.pages || 0) || collator.compare(a.title, b.title);
        if (state.bookSort === 'size') return (b.size_bytes || 0) - (a.size_bytes || 0) || collator.compare(a.title, b.title);
        return parseTs(b.modified) - parseTs(a.modified) || collator.compare(a.title, b.title);
      });

      if (bookSortCtrl) bookSortCtrl.setValue(state.bookSort);
      document.querySelectorAll('#bookChips button.chip').forEach((btn) => {
        const on = btn.dataset.bf === state.bookFilter;
        btn.classList.toggle('on', on);
        btn.setAttribute('aria-pressed', on ? 'true' : 'false');
      });
      setCurrentViewState({
        bookQ: state.bookQ,
        bookSort: state.bookSort,
        bookFilter: state.bookFilter,
      });

      if (clearEl) clearEl.hidden = !state.bookQ;
      countEl.textContent = (needle || state.bookFilter !== 'all')
        ? `${list.length} of ${books.length} ${pluralEn(books.length, 'book', 'books')}`
        : countLbl;

      if (!books.length) {
        bodyEl.innerHTML = '<div class="card empty-state">No PDF books found in <span class="mono">bookshelf/</span> yet. Drop a PDF file there and refresh.</div>';
        return;
      }
      if (!list.length) {
        bodyEl.innerHTML = '<div class="card empty-state">No matching books.</div>';
        return;
      }

      bodyEl.innerHTML = `
        <div class="shelf-grid">
          ${list.map((b) => `
            <a class="shelf-card" href="#bookshelf/${encodeURIComponent(b.slug)}">
              ${renderGeistBookCover(b)}
              <span class="shelf-name">${esc(b.title)}</span>
            </a>`).join('')}
        </div>`;
    }

    if (showControls) {
      $('#bookChips').addEventListener('click', (e) => {
        const b = e.target.closest('button.chip');
        if (!b) return;
        state.bookFilter = b.dataset.bf;
        renderShelf();
      });
    }
    if (filterEl) {
      filterEl.addEventListener('input', () => {
        state.bookQ = filterEl.value;
        renderShelf();
      });
      filterEl.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && filterEl.value) {
          state.bookQ = '';
          filterEl.value = '';
          renderShelf();
        }
      });
    }
    if (clearEl) {
      clearEl.addEventListener('click', () => {
        state.bookQ = '';
        filterEl.value = '';
        renderShelf();
        filterEl.focus();
      });
    }
    $('#refreshShelf').addEventListener('click', () => viewBookshelf(++navSeq, true));

    renderShelf();
  }

  /* ---------- View 7: Bookshelf Book Preview (#bookshelf/<slug>) ---------- */
  async function viewBookshelfItem(slug, seq, saved = null) {
    const book = await api('/api/bookshelf/item?slug=' + encodeURIComponent(slug));
    if (seq !== navSeq) return;
    setCurrentLabel(shortLabel(book.title || slug));

    const chapters = book.chapters || [];
    const pdfToc = book.pdf_toc || [];
    const pills = [
      book.year ? `<span class="book-meta-pill">${esc(book.year)}</span>` : '',
      book.pages ? `<span class="book-meta-pill">${num(book.pages)} ${pluralEn(book.pages, 'page', 'pages')}</span>` : '',
      book.size_bytes ? `<span class="book-meta-pill">${esc(fmtBytes(book.size_bytes))}</span>` : '',
      chapters.length
        ? `<span class="badge badge-amber mono">${chapters.length} indexed ${pluralEn(chapters.length, 'chapter', 'chapters')}</span>`
        : '<span class="book-meta-pill">PDF</span>',
    ].filter(Boolean).join('');

    $('#app').innerHTML = `
      ${renderBreadcrumb('#bookshelf', 'Bookshelf', book.filename)}

      <section class="book-hero">
        <div class="book-hero-cover">
          <a class="gbook gbook-lg gbook-angled" href="${esc(book.pdf_url)}" target="_blank" rel="noopener noreferrer" title="Open PDF in new tab" aria-label="Open ${esc(book.title)} PDF">
            <div class="gbook-rotator" style="--ratio:${Number(book.ratio || 0.72)}">
              <div class="gbook-back"></div>
              <div class="gbook-pages"></div>
              <div class="gbook-front">
                <img class="gbook-cover-img" src="${esc(book.cover_url)}" alt="${esc(book.title)} cover">
                <div class="gbook-bind-shadow"></div>
                <div class="gbook-bind"></div>
                <div class="gbook-sheen"></div>
              </div>
            </div>
          </a>
        </div>

        <div class="book-hero-info">
          <div>
            <h2>${esc(book.title)}</h2>
            ${book.author ? `<p class="book-hero-author">${esc(book.author)}</p>` : ''}
          </div>
          <div class="book-meta-pills">${pills}</div>
          <div class="book-hero-actions">
            <a id="openBookPdfBtn" class="btn btn-primary" href="${esc(book.pdf_url)}" target="_blank" rel="noopener noreferrer">Open PDF ↗</a>
          </div>
          <p class="subtle">Click the 3D cover or Open PDF to read directly from <span class="mono">bookshelf/${esc(book.filename)}</span>.</p>
        </div>
      </section>

      ${chapters.length ? `
        <section>
          <div class="chapters-head">
            <h3>Indexed Chapters <span class="subtle mono">(${chapters.length} · ${(Number(book.indexed_tokens || 0) / 1e6).toFixed(2)}M tokens)</span></h3>
            <div class="search-box shelf-search">
              ${ICONS.search}
              <input id="chFilter" type="text" autocomplete="off" spellcheck="false" placeholder="Filter chapters…" aria-label="Filter chapters">
              <button id="clearChF" type="button" class="clear-btn" title="Clear filter" aria-label="Clear filter" hidden>×</button>
            </div>
          </div>
          <div id="chaptersBody" class="card chapters-list"></div>
        </section>
      ` : pdfToc.length ? `
        <section>
          <div class="chapters-head">
            <h3>PDF Contents <span class="subtle mono">(${pdfToc.length} entries)</span></h3>
            <div class="search-box shelf-search">
              ${ICONS.search}
              <input id="chFilter" type="text" autocomplete="off" spellcheck="false" placeholder="Filter contents…" aria-label="Filter PDF contents">
              <button id="clearChF" type="button" class="clear-btn" title="Clear filter" aria-label="Clear filter" hidden>×</button>
            </div>
          </div>
          <div id="chaptersBody" class="card chapters-list"></div>
        </section>
      ` : ''}
    `;

    if (chapters.length || pdfToc.length) {
      const chBody = $('#chaptersBody');
      const chInput = $('#chFilter');
      const chClear = $('#clearChF');
      if (saved?.chQ) chInput.value = saved.chQ;

      function renderChapters() {
        const needle = chInput.value.trim().toLowerCase();
        chClear.hidden = !chInput.value;
        setCurrentViewState({ chQ: chInput.value });
        if (chapters.length) {
          const rows = needle
            ? chapters.filter((c) => `${c.title} ${c.id}`.toLowerCase().includes(needle))
            : chapters;
          if (!rows.length) {
            chBody.innerHTML = '<div class="empty-state">No matching chapters.</div>';
            return;
          }
          chBody.innerHTML = rows.map((c) => {
            const { badge, title } = splitChapterLabel(c.title, book.indexed_venue);
            const pdfLink = c.pdf_page
              ? `<a class="chapter-pdf-link" href="${esc(book.pdf_url)}#page=${c.pdf_page}" target="_blank" rel="noopener noreferrer" title="Open PDF at page ${c.pdf_page}">p. ${c.pdf_page} ↗</a>`
              : '';
            return `<div class="chapter-row">
              <a class="chapter-link" href="#paper/${encodeURIComponent(c.id)}">
                <span class="chapter-main">
                  <span class="chapter-badge">${esc(badge)}</span>
                  <span class="chapter-title">${esc(title)}</span>
                </span>
                <span class="chapter-stats">
                  <span>${num(c.tokens)} tok</span>
                  <span>${num(c.sections)} sec</span>
                </span>
              </a>
              ${pdfLink}
              <a class="chapter-arrow-link" href="#paper/${encodeURIComponent(c.id)}" aria-label="Open ${esc(title)}">→</a>
            </div>`;
          }).join('');
        } else {
          const rows = needle
            ? pdfToc.filter((t) => t.title.toLowerCase().includes(needle))
            : pdfToc;
          if (!rows.length) {
            chBody.innerHTML = '<div class="empty-state">No matching entries.</div>';
            return;
          }
          chBody.innerHTML = rows.map((t) => `
            <a class="chapter-row chapter-row-single" href="${esc(book.pdf_url)}#page=${t.page}" target="_blank" rel="noopener noreferrer">
              <span class="chapter-main">
                <span class="chapter-title">${esc(t.title)}</span>
              </span>
              <span class="chapter-pdf-link-plain">p. ${t.page} ↗</span>
            </a>`).join('');
        }
      }

      chInput.addEventListener('input', renderChapters);
      chInput.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && chInput.value) {
          chInput.value = '';
          renderChapters();
        }
      });
      chClear.addEventListener('click', () => {
        chInput.value = '';
        renderChapters();
        chInput.focus();
      });
      renderChapters();
    }
  }

  /* ---------- Read-Only Visual Knowledge Graph (Zero-Dep HTML5 Canvas) ---------- */
  const GRAPH_PALETTE = [
    '#3b82f6', // blue
    '#8b5cf6', // violet
    '#14b8a6', // teal
    '#f59e0b', // amber
    '#10b981', // emerald
    '#ec4899', // pink
    '#06b6d4', // cyan
    '#f97316', // orange
    '#6366f1', // indigo
    '#84cc16', // lime
  ];

  async function viewGraph(seq) {
    $('#app').innerHTML = '<div class="empty-state">Loading library graph…</div>';
    const data = await api('/api/library-graph');
    if (seq !== navSeq) return;

    const rawNodes = data.nodes || [];
    const rawEdges = data.edges || [];
    const topTags = data.top_tags || [];
    const stats = data.stats || {};

    if (!rawNodes.length) {
      $('#app').innerHTML = '<div class="card empty-state">No indexed records yet.</div>';
      return;
    }

    const colorMap = new Map();
    topTags.forEach((t, idx) => colorMap.set(t.tag, GRAPH_PALETTE[idx % GRAPH_PALETTE.length]));
    const colorFor = (tag) => colorMap.get(tag) || '#71717a';

    const gState = {
      q: '',
      kind: 'all', // all | paper | book
      showSem: true,
      showCite: true,
      showTag: false,
      activeTag: '',
      selectedId: null,
      hoveredId: null,
    };

    const legendBtns = topTags
      .map((t) => `<button type="button" class="chip" data-gtag="${esc(t.tag)}"><span class="graph-dot" style="background:${colorFor(t.tag)}"></span>${esc(t.tag)} <span class="chip-n">${t.count}</span></button>`)
      .join('');

    $('#app').innerHTML = `
      <div class="page-head">
        <div>
          <h1>Library Graph</h1>
          <p class="muted">${num(stats.papers)} papers · ${num(stats.books)} books · ${num(stats.cite_edges)} citations · ${num(stats.semantic_edges)} semantic links</p>
        </div>
      </div>
      <div class="graph-toolbar">
        <div class="search-box">
          ${ICONS.search}
          <input id="graphFilter" type="text" autocomplete="off" spellcheck="false" placeholder="Find node by title, tag, or ID…">
          <button id="graphClear" type="button" class="clear-btn" aria-label="Clear filter" hidden>×</button>
        </div>
        <div class="chip-sep" aria-hidden="true"></div>
        <button type="button" class="chip on" data-edge="semantic">Semantic <span class="chip-n">${num(stats.semantic_edges)}</span></button>
        <button type="button" class="chip on" data-edge="cite">Citations <span class="chip-n">${num(stats.cite_edges)}</span></button>
        <button type="button" class="chip" data-edge="tag">Tags <span class="chip-n">${num(stats.tag_edges)}</span></button>
        <div class="chip-sep" aria-hidden="true"></div>
        <button type="button" class="chip on" data-gkind="all">All</button>
        <button type="button" class="chip" data-gkind="paper">Papers</button>
        <button type="button" class="chip" data-gkind="book">Books</button>
        <button type="button" class="btn" id="graphFitBtn" style="margin-left:auto">Fit</button>
        <button type="button" class="btn" id="graphReheatBtn">Reset Layout</button>
      </div>
      <div class="graph-legend" id="graphLegend">
        <button type="button" class="chip on" data-gtag="">All Topics</button>
        ${legendBtns}
      </div>
      <div class="graph-shell" id="graphShell">
        <div class="graph-canvas-wrap" id="graphWrap">
          <canvas class="graph-canvas" id="graphCanvas"></canvas>
          <div class="graph-hint">Drag to pan · Scroll to zoom · Drag node to move · Double-click to open</div>
          <div class="graph-tooltip" id="graphTip" hidden></div>
        </div>
        <aside class="graph-inspector" id="graphInspector" hidden></aside>
      </div>
    `;

    const shell = $('#graphShell');
    const wrap = $('#graphWrap');
    const canvas = $('#graphCanvas');
    const tip = $('#graphTip');
    const insp = $('#graphInspector');
    const ctx = canvas.getContext('2d');

    // Deterministic PRNG for stable reproducible starting positions
    let seed = 42;
    const rand = () => {
      seed = (seed * 1664525 + 1013904223) >>> 0;
      return seed / 4294967296;
    };

    const tagAngle = new Map();
    topTags.forEach((t, i) => tagAngle.set(t.tag, (i / Math.max(1, topTags.length)) * Math.PI * 2));

    const nodes = rawNodes.map((n, i) => {
      const ang = tagAngle.has(n.primary_tag) ? tagAngle.get(n.primary_tag) : (i / Math.max(1, rawNodes.length)) * Math.PI * 2;
      const dist = n.kind === 'book' ? 110 + rand() * 80 : 190 + rand() * 140;
      const spread = (rand() - 0.5) * 0.72;
      const r = n.kind === 'book'
        ? Math.min(18, Math.max(11, 9 + Math.log10(Math.max(1000, n.tokens)) * 1.4))
        : Math.min(11, Math.max(4.5, 3.2 + Math.log10(Math.max(500, n.tokens)) * 1.1));
      return {
        ...n,
        x: Math.cos(ang + spread) * dist,
        y: Math.sin(ang + spread) * dist,
        vx: 0,
        vy: 0,
        r,
        deg: 0,
      };
    });

    const nodeById = new Map(nodes.map((n) => [n.id, n]));
    const edges = rawEdges
      .map((e) => ({ ...e, a: nodeById.get(e.source), b: nodeById.get(e.target) }))
      .filter((e) => e.a && e.b);

    // Count degrees for radius bump & inspector
    edges.forEach((e) => {
      if (e.kind === 'cite' || e.kind === 'semantic') {
        e.a.deg += 1;
        e.b.deg += 1;
      }
    });
    nodes.forEach((n) => {
      if (n.kind === 'paper') n.r = Math.min(12.5, n.r + Math.min(3.5, n.deg * 0.35));
    });

    function edgeVisible(e) {
      if (e.kind === 'semantic' && !gState.showSem) return false;
      if (e.kind === 'cite' && !gState.showCite) return false;
      if (e.kind === 'tag' && !gState.showTag) return false;
      return true;
    }

    function nodeMatches(n) {
      if (gState.kind !== 'all' && n.kind !== gState.kind) return false;
      if (gState.activeTag && n.primary_tag !== gState.activeTag) return false;
      const q = gState.q.trim().toLowerCase();
      if (q) {
        const hay = `${n.id} ${n.title} ${n.venue} ${(n.tags || []).join(' ')} ${n.year}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    }

    function neighborsOf(id) {
      const out = [];
      const seen = new Set();
      for (const e of edges) {
        if (!edgeVisible(e)) continue;
        let nb = null;
        let dir = '';
        if (e.a.id === id) { nb = e.b; dir = e.kind === 'cite' ? 'cites' : e.kind; }
        else if (e.b.id === id) { nb = e.a; dir = e.kind === 'cite' ? 'cited by' : e.kind; }
        if (nb && !seen.has(`${nb.id}:${dir}`)) {
          seen.add(`${nb.id}:${dir}`);
          out.push({ node: nb, kind: e.kind, label: dir, weight: e.weight });
        }
      }
      out.sort((x, y) => {
        const rank = (k) => (k === 'cite' ? 0 : k === 'semantic' ? 1 : 2);
        return rank(x.kind) - rank(y.kind) || (y.weight - x.weight);
      });
      return out;
    }

    // Theme-aware tokens read from CSS custom properties
    let themeColors = {};
    function syncThemeColors() {
      const cs = getComputedStyle(document.documentElement);
      const get = (k, fb) => (cs.getPropertyValue(k) || '').trim() || fb;
      themeColors = {
        bg: get('--bg-1', '#0a0a0a'),
        fg: get('--fg', '#ededed'),
        fgSec: get('--fg-secondary', '#a1a1a1'),
        border: get('--border-strong', '#444'),
        edgeSem: get('--border-strong', '#555'),
        edgeTag: get('--border', '#333'),
        cite: get('--blue', '#3b82f6'),
        labelBg: get('--bg-1', '#0a0a0a'),
      };
    }
    syncThemeColors();

    // Camera & HiDPI sizing
    let width = 800;
    let height = 560;
    let dpr = Math.min(2, window.devicePixelRatio || 1);
    let cam = { x: 0, y: 0, zoom: 1 };

    function resize() {
      const rect = wrap.getBoundingClientRect();
      width = Math.max(200, Math.floor(rect.width));
      height = Math.max(200, Math.floor(rect.height));
      dpr = Math.min(2, window.devicePixelRatio || 1);
      canvas.width = Math.floor(width * dpr);
      canvas.height = Math.floor(height * dpr);
      draw();
    }

    const toScreen = (wx, wy) => ({
      x: (wx - cam.x) * cam.zoom + width / 2,
      y: (wy - cam.y) * cam.zoom + height / 2,
    });
    const toWorld = (sx, sy) => ({
      x: (sx - width / 2) / cam.zoom + cam.x,
      y: (sy - height / 2) / cam.zoom + cam.y,
    });

    function fitView() {
      if (!nodes.length) return;
      let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
      for (const n of nodes) {
        if (n.x < minX) minX = n.x;
        if (n.x > maxX) maxX = n.x;
        if (n.y < minY) minY = n.y;
        if (n.y > maxY) maxY = n.y;
      }
      const pad = 70;
      const bw = Math.max(120, maxX - minX + pad * 2);
      const bh = Math.max(120, maxY - minY + pad * 2);
      cam.x = (minX + maxX) / 2;
      cam.y = (minY + maxY) / 2;
      cam.zoom = Math.max(0.22, Math.min(2.2, Math.min(width / bw, height / bh)));
      draw();
    }

    // Force simulation (cools cleanly to 0 CPU)
    let alpha = 1.0;
    let rafId = null;
    let dragNode = null;
    let panning = false;
    let panStart = { sx: 0, sy: 0, cx: 0, cy: 0 };
    let movedDist = 0;

    function tickPhysics() {
      const kRep = 4200;
      const kGrav = 0.018;
      const damping = 0.82;
      const nCount = nodes.length;

      for (let i = 0; i < nCount; i++) {
        const a = nodes[i];
        a.vx += -a.x * kGrav * alpha;
        a.vy += -a.y * kGrav * alpha;
        for (let j = i + 1; j < nCount; j++) {
          const b = nodes[j];
          let dx = b.x - a.x;
          let dy = b.y - a.y;
          let d2 = dx * dx + dy * dy;
          if (d2 < 1) { dx = 0.5; dy = 0.5; d2 = 0.5; }
          const dist = Math.sqrt(d2);
          const minSep = a.r + b.r + 14;
          let f = (kRep * alpha) / d2;
          if (dist < minSep) f += (minSep - dist) * 0.22;
          const fx = (dx / dist) * f;
          const fy = (dy / dist) * f;
          a.vx -= fx;
          a.vy -= fy;
          b.vx += fx;
          b.vy += fy;
        }
      }

      for (const e of edges) {
        const target = e.kind === 'cite' ? 78 : e.kind === 'semantic' ? 92 : 120;
        const strength = e.kind === 'cite' ? 0.055 : e.kind === 'semantic' ? 0.042 * e.weight : 0.009;
        let dx = e.b.x - e.a.x;
        let dy = e.b.y - e.a.y;
        const dist = Math.sqrt(dx * dx + dy * dy) || 1;
        const force = (dist - target) * strength * alpha;
        const fx = (dx / dist) * force;
        const fy = (dy / dist) * force;
        e.a.vx += fx;
        e.a.vy += fy;
        e.b.vx -= fx;
        e.b.vy -= fy;
      }

      for (const n of nodes) {
        if (n === dragNode) { n.vx = 0; n.vy = 0; continue; }
        n.vx *= damping;
        n.vy *= damping;
        n.x += Math.max(-24, Math.min(24, n.vx));
        n.y += Math.max(-24, Math.min(24, n.vy));
      }

      alpha *= 0.978;
    }

    function draw() {
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, width, height);

      const focusId = gState.hoveredId || gState.selectedId;
      const focusSet = new Set();
      if (focusId) {
        focusSet.add(focusId);
        for (const e of edges) {
          if (!edgeVisible(e)) continue;
          if (e.a.id === focusId) focusSet.add(e.b.id);
          else if (e.b.id === focusId) focusSet.add(e.a.id);
        }
      }
      const hasFilter = Boolean(gState.q.trim() || gState.activeTag || gState.kind !== 'all');

      // Draw edges
      for (const e of edges) {
        if (!edgeVisible(e)) continue;
        const bothMatch = !hasFilter || (nodeMatches(e.a) && nodeMatches(e.b));
        const inFocus = focusId && (e.a.id === focusId || e.b.id === focusId);
        if (focusId) {
          ctx.globalAlpha = inFocus ? 0.9 : 0.04;
        } else if (hasFilter) {
          ctx.globalAlpha = bothMatch ? (e.kind === 'cite' ? 0.72 : 0.36) : 0.03;
        } else {
          ctx.globalAlpha = e.kind === 'cite' ? 0.65 : e.kind === 'semantic' ? 0.24 : 0.14;
        }

        const p1 = toScreen(e.a.x, e.a.y);
        const p2 = toScreen(e.b.x, e.b.y);
        ctx.beginPath();
        ctx.moveTo(p1.x, p1.y);
        ctx.lineTo(p2.x, p2.y);
        ctx.strokeStyle = e.kind === 'cite' ? themeColors.cite : e.kind === 'semantic' ? themeColors.edgeSem : themeColors.edgeTag;
        ctx.lineWidth = e.kind === 'cite' ? (inFocus ? 2 : 1.35) : (inFocus ? 1.5 : 0.85);
        ctx.stroke();

        // Subtle arrow head for directed citation edges
        if (e.kind === 'cite' && (inFocus || (!focusId && bothMatch && cam.zoom >= 0.5))) {
          const ang = Math.atan2(p2.y - p1.y, p2.x - p1.x);
          const rr = e.b.r * Math.max(0.6, Math.min(1.25, cam.zoom)) + 3;
          const ax = p2.x - Math.cos(ang) * rr;
          const ay = p2.y - Math.sin(ang) * rr;
          ctx.beginPath();
          ctx.moveTo(ax, ay);
          ctx.lineTo(ax - Math.cos(ang - 0.42) * 6, ay - Math.sin(ang - 0.42) * 6);
          ctx.lineTo(ax - Math.cos(ang + 0.42) * 6, ay - Math.sin(ang + 0.42) * 6);
          ctx.closePath();
          ctx.fillStyle = themeColors.cite;
          ctx.fill();
        }
      }

      // Draw nodes
      ctx.textAlign = 'center';
      ctx.textBaseline = 'top';
      for (const n of nodes) {
        const p = toScreen(n.x, n.y);
        if (p.x < -60 || p.x > width + 60 || p.y < -60 || p.y > height + 60) continue;
        const match = nodeMatches(n);
        const inFocus = !focusId || focusSet.has(n.id);
        const isSel = n.id === gState.selectedId;
        const isHov = n.id === gState.hoveredId;
        const rad = n.r * Math.max(0.65, Math.min(1.3, cam.zoom));

        ctx.globalAlpha = (!inFocus || (hasFilter && !match)) ? 0.12 : 1;
        ctx.fillStyle = colorFor(n.primary_tag);

        if (n.kind === 'book') {
          // Rounded square distinguishes books cleanly from circular papers
          const s = rad * 1.65;
          const rx = p.x - s / 2;
          const ry = p.y - s / 2;
          ctx.beginPath();
          if (typeof ctx.roundRect === 'function') ctx.roundRect(rx, ry, s, s, 4);
          else ctx.rect(rx, ry, s, s);
          ctx.fill();
          ctx.lineWidth = isSel || isHov ? 2.5 : 1.5;
          ctx.strokeStyle = isSel || isHov ? themeColors.fg : themeColors.bg;
          ctx.stroke();
        } else {
          ctx.beginPath();
          ctx.arc(p.x, p.y, rad, 0, Math.PI * 2);
          ctx.fill();
          if (isSel || isHov) {
            ctx.lineWidth = 2.2;
            ctx.strokeStyle = themeColors.fg;
            ctx.stroke();
          } else {
            ctx.lineWidth = 1;
            ctx.strokeStyle = themeColors.bg;
            ctx.stroke();
          }
        }

        // Show crisp labels for books, focused/hovered/selected nodes, or zoomed-in matches
        const showLabel = n.kind === 'book' || isSel || isHov || (focusId && focusSet.has(n.id) && cam.zoom >= 0.65) || (cam.zoom >= 1.35 && match);
        if (showLabel && (!hasFilter || match || isSel || isHov)) {
          const lbl = n.title.length > 30 ? `${n.title.slice(0, 29).trimEnd()}…` : n.title;
          ctx.font = `${n.kind === 'book' || isSel || isHov ? '600' : '500'} 11px Geist, -apple-system, sans-serif`;
          ctx.fillStyle = themeColors.fg;
          ctx.fillText(lbl, p.x, p.y + rad + 4);
        }
      }
      ctx.globalAlpha = 1;
    }

    function stepLoop() {
      if (seq !== navSeq) { rafId = null; return; }
      if (alpha > 0.015) {
        tickPhysics();
        draw();
        rafId = requestAnimationFrame(stepLoop);
      } else {
        rafId = null;
        draw();
      }
    }

    function wake(newAlpha = 0.35) {
      alpha = Math.max(alpha, newAlpha);
      if (!rafId) rafId = requestAnimationFrame(stepLoop);
    }

    function hitTest(sx, sy) {
      for (let i = nodes.length - 1; i >= 0; i--) {
        const n = nodes[i];
        const p = toScreen(n.x, n.y);
        const rad = n.r * Math.max(0.65, Math.min(1.3, cam.zoom)) + 4;
        const dx = sx - p.x;
        const dy = sy - p.y;
        if (dx * dx + dy * dy <= rad * rad) return n;
      }
      return null;
    }

    function renderInspector() {
      const n = gState.selectedId ? nodeById.get(gState.selectedId) : null;
      if (!n) {
        insp.hidden = true;
        shell.classList.remove('has-inspector');
        resize();
        return;
      }
      const nbs = neighborsOf(n.id);
      const citeCnt = nbs.filter((x) => x.kind === 'cite').length;
      const semCnt = nbs.filter((x) => x.kind === 'semantic').length;
      const tagPills = (n.tags || []).map((t) => `<span class="badge">${esc(t)}</span>`).join('');
      const nbHtml = nbs.slice(0, 14).map((x) => `
        <button type="button" class="graph-nb-btn" data-nb="${esc(x.node.id)}">
          <span>${esc(x.node.title)}</span>
          <span class="badge ${x.kind === 'cite' ? 'badge-blue' : ''} mono">${x.kind === 'semantic' ? x.weight.toFixed(2) : esc(x.label)}</span>
        </button>`).join('') || '<div class="muted" style="font-size:12px">No visible connections.</div>';

      insp.innerHTML = `
        <div class="graph-insp-head">
          <div class="graph-insp-title">${esc(n.title)}</div>
          <button type="button" class="clear-btn" id="inspClose" aria-label="Close inspector">×</button>
        </div>
        <div class="graph-insp-meta">
          <span class="badge ${n.kind === 'book' ? 'badge-blue' : ''}">${n.kind === 'book' ? `Book · ${n.chapters} ch.` : 'Paper'}</span>
          ${n.year ? `<span class="mono">${esc(n.year)}</span>` : ''}
          ${n.venue && n.kind !== 'book' ? `<span>${esc(n.venue)}</span>` : ''}
        </div>
        ${tagPills ? `<div style="display:flex;flex-wrap:wrap;gap:4px">${tagPills}</div>` : ''}
        <div class="graph-insp-stats">
          <div class="graph-insp-stat"><strong>${num(Math.round(n.tokens / 1000))}k</strong><span>tokens</span></div>
          <div class="graph-insp-stat"><strong>${citeCnt}</strong><span>citations</span></div>
          <div class="graph-insp-stat"><strong>${semCnt}</strong><span>semantic</span></div>
        </div>
        <a class="btn btn-primary" href="${esc(n.href)}" style="justify-content:center">Open ${n.kind === 'book' ? 'Book' : 'Paper'} →</a>
        <div>
          <div class="muted" style="font-size:11px;text-transform:uppercase;letter-spacing:0.06em;margin-bottom:6px">Connected (${nbs.length})</div>
          <div class="graph-nb-list">${nbHtml}</div>
        </div>
      `;
      const wasHidden = insp.hidden;
      insp.hidden = false;
      shell.classList.add('has-inspector');
      if (wasHidden) resize();

      $('#inspClose', insp).addEventListener('click', () => {
        gState.selectedId = null;
        renderInspector();
        draw();
      });
      insp.querySelectorAll('.graph-nb-btn').forEach((btn) => {
        btn.addEventListener('click', () => {
          const target = nodeById.get(btn.dataset.nb);
          if (!target) return;
          gState.selectedId = target.id;
          cam.x = target.x;
          cam.y = target.y;
          renderInspector();
          draw();
        });
      });
    }

    function updateTooltip(n, sx, sy) {
      if (!n || dragNode || panning) { tip.hidden = true; return; }
      tip.innerHTML = `<div class="graph-tooltip-title">${esc(n.title)}</div>
        <div class="graph-tooltip-meta">
          <span>${n.kind === 'book' ? `Book (${n.chapters} ch.)` : 'Paper'}</span>
          ${n.year ? `<span class="mono">${esc(n.year)}</span>` : ''}
          <span class="mono">${esc(n.primary_tag)}</span>
        </div>`;
      tip.hidden = false;
      const left = Math.min(width - 240, Math.max(10, sx + 14));
      const top = Math.min(height - 76, Math.max(10, sy + 14));
      tip.style.left = `${left}px`;
      tip.style.top = `${top}px`;
    }

    // Pointer interactions
    canvas.addEventListener('pointerdown', (e) => {
      const rect = canvas.getBoundingClientRect();
      const sx = e.clientX - rect.left;
      const sy = e.clientY - rect.top;
      movedDist = 0;
      const hit = hitTest(sx, sy);
      canvas.setPointerCapture(e.pointerId);
      if (hit) {
        dragNode = hit;
        canvas.classList.add('is-dragging');
        tip.hidden = true;
      } else {
        panning = true;
        panStart = { sx, sy, cx: cam.x, cy: cam.y };
        canvas.classList.add('is-dragging');
      }
    });

    canvas.addEventListener('pointermove', (e) => {
      const rect = canvas.getBoundingClientRect();
      const sx = e.clientX - rect.left;
      const sy = e.clientY - rect.top;
      if (dragNode) {
        const w = toWorld(sx, sy);
        movedDist += Math.hypot(w.x - dragNode.x, w.y - dragNode.y) * cam.zoom;
        dragNode.x = w.x;
        dragNode.y = w.y;
        wake(0.18);
        return;
      }
      if (panning) {
        const dx = sx - panStart.sx;
        const dy = sy - panStart.sy;
        movedDist = Math.hypot(dx, dy);
        cam.x = panStart.cx - dx / cam.zoom;
        cam.y = panStart.cy - dy / cam.zoom;
        draw();
        return;
      }
      const hit = hitTest(sx, sy);
      const nextId = hit ? hit.id : null;
      canvas.classList.toggle('is-pointer', Boolean(hit));
      if (nextId !== gState.hoveredId) {
        gState.hoveredId = nextId;
        draw();
      }
      updateTooltip(hit, sx, sy);
    });

    function endPointer(e) {
      if (e.pointerId !== undefined) {
        try { canvas.releasePointerCapture(e.pointerId); } catch {}
      }
      const rect = canvas.getBoundingClientRect();
      const sx = e.clientX - rect.left;
      const sy = e.clientY - rect.top;
      if (movedDist < 5) {
        const hit = hitTest(sx, sy);
        gState.selectedId = hit ? hit.id : null;
        renderInspector();
        draw();
      }
      dragNode = null;
      panning = false;
      canvas.classList.remove('is-dragging');
    }

    canvas.addEventListener('pointerup', endPointer);
    canvas.addEventListener('pointercancel', endPointer);
    canvas.addEventListener('pointerleave', () => {
      if (!dragNode && !panning) {
        gState.hoveredId = null;
        tip.hidden = true;
        draw();
      }
    });

    canvas.addEventListener('dblclick', (e) => {
      const rect = canvas.getBoundingClientRect();
      const hit = hitTest(e.clientX - rect.left, e.clientY - rect.top);
      if (hit?.href) location.hash = hit.href.slice(1);
    });

    canvas.addEventListener('wheel', (e) => {
      e.preventDefault();
      const rect = canvas.getBoundingClientRect();
      const sx = e.clientX - rect.left;
      const sy = e.clientY - rect.top;
      const before = toWorld(sx, sy);
      const factor = e.deltaY < 0 ? 1.14 : 0.88;
      cam.zoom = Math.max(0.2, Math.min(3.5, cam.zoom * factor));
      cam.x = before.x - (sx - width / 2) / cam.zoom;
      cam.y = before.y - (sy - height / 2) / cam.zoom;
      draw();
    }, { passive: false });

    // Toolbar wiring
    const filterEl = $('#graphFilter');
    const clearBtn = $('#graphClear');
    filterEl.addEventListener('input', () => {
      gState.q = filterEl.value;
      clearBtn.hidden = !gState.q;
      draw();
    });
    clearBtn.addEventListener('click', () => {
      gState.q = '';
      filterEl.value = '';
      clearBtn.hidden = true;
      draw();
      filterEl.focus();
    });

    document.querySelectorAll('.graph-toolbar [data-edge]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const k = btn.dataset.edge;
        if (k === 'semantic') gState.showSem = !gState.showSem;
        else if (k === 'cite') gState.showCite = !gState.showCite;
        else if (k === 'tag') gState.showTag = !gState.showTag;
        btn.classList.toggle('on');
        if (gState.selectedId) renderInspector();
        draw();
      });
    });

    document.querySelectorAll('.graph-toolbar [data-gkind]').forEach((btn) => {
      btn.addEventListener('click', () => {
        gState.kind = btn.dataset.gkind;
        document.querySelectorAll('.graph-toolbar [data-gkind]').forEach((x) => x.classList.toggle('on', x === btn));
        draw();
      });
    });

    $('#graphLegend').addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-gtag]');
      if (!btn) return;
      gState.activeTag = btn.dataset.gtag;
      document.querySelectorAll('#graphLegend button[data-gtag]').forEach((x) => x.classList.toggle('on', x === btn));
      draw();
    });

    $('#graphFitBtn').addEventListener('click', fitView);
    $('#graphReheatBtn').addEventListener('click', () => {
      seed = 42;
      nodes.forEach((n, i) => {
        const ang = tagAngle.has(n.primary_tag) ? tagAngle.get(n.primary_tag) : (i / Math.max(1, nodes.length)) * Math.PI * 2;
        const dist = n.kind === 'book' ? 110 + rand() * 80 : 190 + rand() * 140;
        const spread = (rand() - 0.5) * 0.72;
        n.x = Math.cos(ang + spread) * dist;
        n.y = Math.sin(ang + spread) * dist;
        n.vx = 0;
        n.vy = 0;
      });
      alpha = 1.0;
      for (let i = 0; i < 80; i++) tickPhysics();
      fitView();
      wake(0.35);
    });

    // Resize & theme observers with proper teardown
    const ro = new ResizeObserver(() => resize());
    ro.observe(wrap);
    const mo = new MutationObserver(() => { syncThemeColors(); draw(); });
    mo.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });

    graphCleanup = () => {
      if (rafId) { cancelAnimationFrame(rafId); rafId = null; }
      ro.disconnect();
      mo.disconnect();
    };

    // Pre-settle layout synchronously for crisp first paint, then smoothly cool
    resize();
    for (let i = 0; i < 90; i++) tickPhysics();
    fitView();
    wake(0.35);
  }

  /* ---------- Global Command Palette (Ctrl+K / Cmd+K) ---------- */
  const CMDK_VIEWS = [
    { label: 'Papers', sub: 'Browse all records', href: '#papers' },
    { label: 'Bookshelf', sub: 'Real PDF book covers', href: '#bookshelf' },
    { label: 'Graph', sub: 'Visual library map', href: '#graph' },
    { label: 'Search', sub: 'Hybrid BM25 + semantic search', href: '#search' },
    { label: 'Checks', sub: 'Audit, cross-tier & citation graph', href: '#checks' },
    { label: 'Logs', sub: 'MCP tool call history', href: '#calls' },
  ];

  async function openCmdk() {
    if (cmdkClose) {
      cmdkClose();
      return;
    }
    const prevFocus = document.activeElement;
    const overlay = document.createElement('div');
    overlay.className = 'cmdk-overlay';
    overlay.setAttribute('role', 'dialog');
    overlay.setAttribute('aria-modal', 'true');
    overlay.setAttribute('aria-label', 'Command Palette');
    overlay.innerHTML = `
      <div class="cmdk-panel">
        <div class="cmdk-input-row">
          ${ICONS.search}
          <input id="cmdkInput" type="text" autocomplete="off" spellcheck="false" placeholder="Jump to paper, book, tag, or view…">
          <kbd>Esc</kbd>
        </div>
        <div id="cmdkList" class="cmdk-list" role="listbox"></div>
      </div>
    `;
    document.body.appendChild(overlay);

    const input = $('#cmdkInput', overlay);
    const listEl = $('#cmdkList', overlay);
    let items = [];
    let activeIdx = 0;

    function close() {
      overlay.remove();
      cmdkClose = null;
      if (prevFocus && typeof prevFocus.focus === 'function') prevFocus.focus();
    }
    cmdkClose = close;

    let ps = papersCache || [];
    let bs = bookshelfCache || [];

    function buildItems(raw) {
      const q = raw.trim().toLowerCase();
      const out = [];

      const views = q ? CMDK_VIEWS.filter((v) => `${v.label} ${v.sub}`.toLowerCase().includes(q)) : CMDK_VIEWS;
      if (views.length) {
        out.push({ group: 'Views' });
        views.forEach((v) => out.push({ kind: 'href', label: v.label, sub: v.sub, href: v.href }));
      }

      const books = q
        ? bs.filter((b) => `${b.title} ${b.author} ${b.filename}`.toLowerCase().includes(q)).slice(0, 6)
        : bs.slice(0, 4);
      if (books.length) {
        out.push({ group: 'Books' });
        books.forEach((b) => out.push({ kind: 'href', label: b.title, sub: `${b.pages} p.`, href: `#bookshelf/${encodeURIComponent(b.slug)}` }));
      }

      const papers = q
        ? ps.filter((p) => `${p.id} ${p.title} ${p.venue} ${(p.tags || []).join(' ')}`.toLowerCase().includes(q)).slice(0, 10)
        : ps.slice(0, 6);
      if (papers.length) {
        out.push({ group: 'Papers' });
        papers.forEach((p) => out.push({ kind: 'href', label: p.title, sub: p.id, href: `#paper/${encodeURIComponent(p.id)}` }));
      }

      const tagCounts = {};
      ps.forEach((p) => (p.tags || []).forEach((t) => { tagCounts[t] = (tagCounts[t] || 0) + 1; }));
      const tags = Object.entries(tagCounts)
        .filter(([t]) => !q || t.toLowerCase().includes(q))
        .sort((a, b) => b[1] - a[1] || collator.compare(a[0], b[0]))
        .slice(0, 6);
      if (tags.length) {
        out.push({ group: 'Tags' });
        tags.forEach(([t, cnt]) => out.push({ kind: 'tag', label: `#${t}`, sub: `${cnt} records`, tag: t }));
      }

      if (q) {
        out.push({ group: 'Library Search' });
        out.push({ kind: 'search', label: `Search library for "${raw.trim()}"`, sub: 'Hybrid BM25 + semantic', query: raw.trim() });
      }
      return out;
    }

    function activate(it) {
      if (!it) return;
      close();
      if (it.kind === 'href') {
        location.hash = it.href.slice(1);
      } else if (it.kind === 'tag') {
        state.tag = it.tag;
        state.filter = 'all';
        if (location.hash === '#papers' || !location.hash) route({ inPlace: true });
        else location.hash = 'papers';
      } else if (it.kind === 'search') {
        state.q = it.query;
        if (location.hash === '#search') route({ inPlace: true });
        else location.hash = 'search';
      }
    }

    function renderList() {
      const built = buildItems(input.value);
      items = built.filter((x) => x.kind);
      if (activeIdx >= items.length) activeIdx = Math.max(0, items.length - 1);
      let optIdx = 0;
      listEl.innerHTML = built.map((x) => {
        if (x.group) return `<div class="cmdk-group">${esc(x.group)}</div>`;
        const idx = optIdx++;
        const on = idx === activeIdx;
        return `<button type="button" class="cmdk-opt${on ? ' active' : ''}" role="option" aria-selected="${on ? 'true' : 'false'}" data-idx="${idx}">
          <span class="cmdk-opt-label">${esc(x.label)}</span>
          <span class="cmdk-opt-sub mono">${esc(x.sub || '')}</span>
        </button>`;
      }).join('') || '<div class="empty-state">No matches.</div>';
    }

    input.addEventListener('input', () => { activeIdx = 0; renderList(); });
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') { e.preventDefault(); close(); }
      else if (e.key === 'ArrowDown' && items.length) {
        e.preventDefault();
        activeIdx = (activeIdx + 1) % items.length;
        renderList();
        listEl.querySelector('.cmdk-opt.active')?.scrollIntoView({ block: 'nearest' });
      } else if (e.key === 'ArrowUp' && items.length) {
        e.preventDefault();
        activeIdx = (activeIdx - 1 + items.length) % items.length;
        renderList();
        listEl.querySelector('.cmdk-opt.active')?.scrollIntoView({ block: 'nearest' });
      } else if (e.key === 'Enter' && items.length) {
        e.preventDefault();
        activate(items[activeIdx]);
      }
    });

    listEl.addEventListener('mousemove', (e) => {
      const b = e.target.closest('.cmdk-opt');
      if (!b) return;
      const idx = +b.dataset.idx;
      if (idx !== activeIdx) {
        activeIdx = idx;
        listEl.querySelectorAll('.cmdk-opt').forEach((el, i) => {
          el.classList.toggle('active', i === activeIdx);
          el.setAttribute('aria-selected', i === activeIdx ? 'true' : 'false');
        });
      }
    });

    listEl.addEventListener('click', (e) => {
      const b = e.target.closest('.cmdk-opt');
      if (!b) return;
      activate(items[+b.dataset.idx]);
    });

    overlay.addEventListener('pointerdown', (e) => {
      if (e.target === overlay) close();
    });

    renderList();
    input.focus();

    if (!papersCache || !bookshelfCache) {
      const [loadedP, loadedB] = await Promise.all([
        loadPapers().catch(() => []),
        loadBookshelf().catch(() => []),
      ]);
      if (!overlay.isConnected) return;
      ps = loadedP;
      bs = loadedB;
      renderList();
    }
  }

  /* ---------- Theme Toggle (auto -> dark -> light) ---------- */
  const THEME_CYCLE = ['auto', 'dark', 'light'];
  const THEME_META = {
    auto: [ICONS.monitor, 'Theme: System (click to switch)'],
    dark: [ICONS.moon, 'Theme: Dark (click to switch)'],
    light: [ICONS.sun, 'Theme: Light (click to switch)'],
  };

  function currentTheme() {
    const t = document.documentElement.dataset.theme;
    return t === 'light' || t === 'dark' ? t : 'auto';
  }

  function syncThemeBtn() {
    const t = currentTheme();
    const btn = $('#themeBtn');
    const [icon, title] = THEME_META[t];
    btn.innerHTML = icon;
    btn.title = title;
  }

  $('#themeBtn').addEventListener('click', () => {
    const next = THEME_CYCLE[(THEME_CYCLE.indexOf(currentTheme()) + 1) % THEME_CYCLE.length];
    if (next === 'auto') {
      delete document.documentElement.dataset.theme;
      try { localStorage.removeItem('rkb-theme'); } catch {}
    } else {
      document.documentElement.dataset.theme = next;
      try { localStorage.setItem('rkb-theme', next); } catch {}
    }
    syncThemeBtn();
  });
  syncThemeBtn();

  /* ---------- Global Keyboard Shortcuts: Ctrl+K Command Palette & / search ---------- */
  $('#cmdkBtn').addEventListener('click', () => openCmdk());

  document.addEventListener('keydown', (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      openCmdk();
      return;
    }
    if (cmdkClose) return;
    if (e.key !== '/' || e.ctrlKey || e.metaKey || e.altKey) return;
    const tag = document.activeElement?.tagName;
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || document.activeElement?.isContentEditable) return;
    const target = $('#f') || $('#q') || $('#bookFilter') || $('#chFilter') || $('#graphFilter');
    if (target) {
      e.preventDefault();
      target.focus();
      target.select();
    }
  });

  /* ---------- Restart Server Button ---------- */
  $('#restartBtn').addEventListener('click', async () => {
    const btn = $('#restartBtn');
    btn.disabled = true;
    btn.textContent = 'Restarting…';
    try {
      const r = await fetch('/api/restart', { method: 'POST', cache: 'no-store' });
      if (!r.ok) {
        btn.disabled = false;
        btn.textContent = 'Restart';
        alert('Running server does not support /api/restart. Restart dashboard/app.py manually once — after that, this button will work automatically.');
        return;
      }
      const deadline = Date.now() + 12000;
      await new Promise((ok) => setTimeout(ok, 450));
      while (Date.now() < deadline) {
        try {
          const ping = await fetch('/api/papers', { cache: 'no-store' });
          if (ping.ok) {
            location.reload();
            return;
          }
        } catch {}
        await new Promise((ok) => setTimeout(ok, 300));
      }
      btn.disabled = false;
      btn.textContent = 'Restart';
      alert('Server did not respond within 12s. Check if dashboard/app.py is running.');
    } catch {
      btn.disabled = false;
      btn.textContent = 'Restart';
    }
  });

  /* ---------- Universal History Snapshot Manager ---------- */
  const snapshots = new Map();
  let histSeq = Date.now();
  let replaceTimer = null;

  function shortLabel(text, max = 38) {
    const clean = String(text || '').replace(/\s+/g, ' ').trim();
    if (!clean) return '';
    return clean.length > max ? `${clean.slice(0, max - 1).trimEnd()}…` : clean;
  }

  function defaultLabelFor(v, id) {
    if (v === 'bookshelf') return id ? shortLabel(id) : 'Bookshelf';
    if (v === 'graph') return 'Graph';
    if (v === 'search') return 'Search';
    if (v === 'checks') return 'Checks';
    if (v === 'calls') return 'Logs';
    if (v === 'paper') return shortLabel(id || 'Paper');
    return 'Papers';
  }

  function flushHistoryState(entryId) {
    if (replaceTimer) {
      clearTimeout(replaceTimer);
      replaceTimer = null;
    }
    const snap = snapshots.get(entryId);
    if (!snap) return;
    const copy = {
      entryId: snap.entryId,
      hash: snap.hash,
      label: snap.label,
      prevEntryId: snap.prevEntryId,
      prevLabel: snap.prevLabel,
      prevHash: snap.prevHash,
      scrollY: snap.scrollY || 0,
      viewState: snap.viewState ? { ...snap.viewState } : null,
    };
    try {
      history.replaceState(copy, '', location.href);
    } catch {}
  }

  function scheduleHistoryFlush(entryId) {
    if (replaceTimer) clearTimeout(replaceTimer);
    replaceTimer = setTimeout(() => {
      replaceTimer = null;
      flushHistoryState(entryId);
    }, 140);
  }

  function setCurrentLabel(label) {
    if (!currentEntryId) return;
    const snap = snapshots.get(currentEntryId);
    if (!snap || !label) return;
    snap.label = label;
    flushHistoryState(currentEntryId);
  }

  function setCurrentViewState(patch) {
    if (!currentEntryId || !patch) return;
    const snap = snapshots.get(currentEntryId);
    if (!snap) return;
    snap.viewState = { ...(snap.viewState || {}), ...patch };
    scheduleHistoryFlush(currentEntryId);
  }

  function renderBreadcrumb(fallbackHref, fallbackLabel, currentMono) {
    const snap = currentEntryId ? snapshots.get(currentEntryId) : null;
    const link = snap?.prevEntryId
      ? `<a href="${esc(snap.prevHash || fallbackHref)}" data-hist-back="1">← ${esc(snap.prevLabel || fallbackLabel)}</a>`
      : `<a href="${esc(fallbackHref)}">← ${esc(fallbackLabel)}</a>`;
    return `<div class="breadcrumb">${link}<span aria-hidden="true">/</span><span class="mono">${esc(currentMono)}</span></div>`;
  }

  window.addEventListener('scroll', () => {
    if (!currentEntryId || isNavigating) return;
    const snap = snapshots.get(currentEntryId);
    if (!snap) return;
    snap.scrollY = window.scrollY;
    scheduleHistoryFlush(currentEntryId);
  }, { passive: true });

  document.addEventListener('click', (e) => {
    const a = e.target.closest('a[data-hist-back="1"]');
    if (!a) return;
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    history.back();
  });

  /* ---------- Hash Router ---------- */
  function scrollToInstant(y = 0) {
    try {
      window.scrollTo({ top: y, left: 0, behavior: 'instant' });
    } catch {
      window.scrollTo(0, y);
    }
  }

  async function route(opts = {}) {
    const inPlace = Boolean(opts && opts.inPlace);
    closeOpenSelect();
    if (cmdkClose) cmdkClose();
    if (graphCleanup) {
      graphCleanup();
      graphCleanup = null;
    }
    if (replaceTimer) {
      clearTimeout(replaceTimer);
      replaceTimer = null;
    }

    const prevSnap = currentEntryId ? snapshots.get(currentEntryId) : null;
    if (prevSnap && !isNavigating) {
      prevSnap.scrollY = window.scrollY;
      snapshots.set(prevSnap.entryId, prevSnap);
    }

    isNavigating = true;
    const seq = ++navSeq;
    const raw = location.hash.slice(1) || 'papers';
    const slash = raw.indexOf('/');
    const v = slash === -1 ? raw : raw.slice(0, slash);
    const id = slash === -1 ? '' : decodeURIComponent(raw.slice(slash + 1));

    let restoreSnap = null;
    if (inPlace && currentEntryId) {
      restoreSnap = null;
    } else if (history.state && typeof history.state.entryId === 'number') {
      currentEntryId = history.state.entryId;
      restoreSnap = snapshots.get(currentEntryId) || { ...history.state };
      snapshots.set(currentEntryId, restoreSnap);
    } else {
      const nextId = ++histSeq;
      if (!location.hash) {
        try {
          history.replaceState(null, '', '#papers');
        } catch {}
      }
      const entry = {
        entryId: nextId,
        hash: location.hash || '#papers',
        label: defaultLabelFor(v, id),
        prevEntryId: prevSnap ? prevSnap.entryId : null,
        prevLabel: prevSnap ? prevSnap.label : '',
        prevHash: prevSnap ? prevSnap.hash : '',
        scrollY: 0,
        viewState: null,
      };
      snapshots.set(nextId, entry);
      currentEntryId = nextId;
      flushHistoryState(nextId);
      restoreSnap = null;
      scrollToInstant(0);
    }

    document.querySelectorAll('.nav a[data-v]').forEach((a) => {
      const on = a.dataset.v === v || (v === 'paper' && a.dataset.v === 'papers');
      a.classList.toggle('on', on);
      if (on) a.setAttribute('aria-current', 'page');
      else a.removeAttribute('aria-current');
    });

    const saved = restoreSnap?.viewState || null;
    try {
      if (v === 'paper') {
        const oh = pendingHeading;
        pendingHeading = null;
        await viewPaper(id, oh, seq, saved);
      } else if (v === 'bookshelf') {
        if (id) await viewBookshelfItem(id, seq, saved);
        else await viewBookshelf(seq, false, saved);
      } else if (v === 'graph') {
        await viewGraph(seq);
      } else if (v === 'search') {
        await viewSearch(seq, saved);
      } else if (v === 'checks') {
        await viewChecks(seq);
      } else if (v === 'calls') {
        await viewCalls(seq);
      } else {
        await viewPapers(seq, false, saved);
      }
      if (seq === navSeq) {
        await new Promise((r) => requestAnimationFrame(r));
        if (seq === navSeq) scrollToInstant(restoreSnap ? (restoreSnap.scrollY || 0) : 0);
      }
    } catch (err) {
      if (seq === navSeq) {
        $('#app').innerHTML = `<div class="callout callout-error">${esc(err.message)}</div>`;
      }
    } finally {
      if (seq === navSeq) isNavigating = false;
    }
  }

  window.addEventListener('hashchange', route);
  route();
})();
