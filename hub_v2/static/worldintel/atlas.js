(() => {
  const root = document.getElementById('atlas');
  if (!root) return;
  const cfg = root.dataset;
  const elements = new Map([...root.querySelectorAll('[id]')].map(item => [item.id, item]));
  const el = id => id === 'atlas' ? root : elements.get(id),
    val = id => el(id).value,
    num = id => +val(id),
    on = id => el(id).checked,
    resNames = ['Mármore', 'Vinho', 'Cristal', 'Enxofre', 'Madeira'],
    images = ['marble', 'wine', 'glass', 'sulfur', 'wood'].map(n => cfg.resources + 'icon_' + n + '.png'),
    image = i => '<img src="' + images[i] + '" alt="' + resNames[i] + '">',
    gods = ['Hefesto', 'Poseidon', 'Atena', 'Hermes', 'Ares', 'Hades', 'Deméter', 'Colosso'],
    fold = s => s.normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase(),
    coord = i => i.x + ':' + i.y,
    opt = (k, n) => '<option value="' + k + '">' + n + '</option>';
  const monuments = ['hephaestus', 'poseidon', 'athena', 'hermes', 'ares', 'hades', 'demeter', 'colossus']
    .map(n => cfg.icons + n + '.png'),
    mon = j => j === 8 ? '' : '<img class="godpic" alt="" src="' + monuments[j] + '">';
  gods.forEach((g, i) => el('god').innerHTML += opt(i, g));
  for (const [field, pic] of [
      ['material', image],
      ['god', mon]
    ]) {
    const select = el(field);
    select.classList.add('rich');
    if (CSS.supports('appearance', 'base-select')) {
      const button = document.createElement('button');
      button.innerHTML = '<selectedcontent></selectedcontent>';
      select.prepend(button);
      Array.from(select.options).slice(1).forEach((o, j) => {
        o.insertAdjacentHTML('afterbegin', pic(j));
        o.firstChild.alt = ''
      })
    }
  }
  let islands = [],
    lookup = new Map(),
    found = [],
    chosen = null,
    origin = null,
    matched = null;
  let layer = 'res',
    tab = cfg.tab === 'map' ? 'map' : 'list',
    cx = 50,
    cy = 50,
    scale = 1,
    page = 1;
  let searchId = 0,
    searchTimer, revision, statsVersion = 0,
    threshold = 0,
    viewVersion = 0;
  const escapeText = value => String(value ?? '').replace(/[&<>"']/g, c => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;'
  } [c]));
  const fmt = n => Number(n).toLocaleString('pt-BR');
  const error = message => {
    el('failure').textContent = message;
    el('failure').hidden = !message
  };
  async function api(params = {}, address = cfg.api, html = false) {
    const url = new URL(address, location.href);
    for (const [k, v] of Object.entries(params)) url.searchParams.set(k, v);
    const response = await fetch(url, {
      headers: {
        'X-Requested-With': 'fetch'
      },
      cache: 'no-store'
    });
    if (!response.ok || response.redirected) throw Error('Falha na consulta');
    return html ? response.text() : response.json()
  }
  let myCities, allyTags;
  async function reload() {
    if (root.ariaBusy === 'true') return;
    root.ariaBusy = 'true';
    error('');
    try {
      const data = await api();
      const mine = new Set(data.mine),
        allies = new Set(data.allies);
      myCities = new Set(data.own);
      allyTags = new Set(data.tags);
      const previous = chosen?.sid,
        from = origin?.sid,
        to = destination?.sid;
      revision = data.revision;
      islands = data.rows.map(([pk, sid, x, y, name, resource, level, wood, mir, gl, helios, free, stamp],
        id) => ({
        pk,
        id,
        sid,
        x,
        y,
        name: escapeText(name),
        kind: [4, 1, 0, 2, 3][resource] ?? 4,
        level,
        wood,
        god: [8, 0, 5, 6, 2, 3, 4, 1, 7][mir] ?? 8,
        gl,
        helios,
        free,
        updated: stamp,
        stamp: stamp ? stamp.slice(8,10) + '/' + stamp.slice(5,7) + ' ' + stamp.slice(11) : '',
        own: mine.has(pk),
        ally: allies.has(pk),
        recent: !!stamp
      }));
      if (!islands.length) {
        el('count').textContent = 'Coleta sem ilhas';
        el('pair').hidden = true;
        return
      }
      el('pair').hidden = false;
      lookup = new Map(islands.map(i => [i.pk, i]));
      chosen = islands.find(i => i.sid === previous) || islands.find(i => i.own) || islands[0];
      origin = islands.find(i => i.sid === from) || null;
      destination = islands.find(i => i.sid === to) || chosen;
      if (!previous) {
        cx = chosen.x;
        cy = chosen.y
      }
      if (layer === 'spy') await spyData();
      if (newsOn) await loadNews();
      if (camp) {
        camp = null;
        if (campOn) {
          await loadCampaign();
          campUI();
          if (camp) setDay(day)
        }
      }
      await search();
      if (newsOn && !newsShown) {
        newsShown = true;
        const first = news.find(n => coord(n) === cfg.at) || news[0];
        first ? pickNews(news.indexOf(first)) : newsCard();
        if (news.length > 1) fitNews()          // all of them in sight, the one clicked with its route
      }
    } catch (e) {
      error('Não foi possível atualizar o mapa. Recarregue a página para tentar novamente.')
    } finally {
      root.ariaBusy = 'false'
    }
  }
  async function search() {
    const seq = ++searchId,
      q = val('q').trim();
    try {
      const result = q ? await api({q}) : null;
      if (seq !== searchId) return;
      if (result?.revision && result.revision !== revision && root.ariaBusy !== 'true') return reload();
      const ids = result ? new Set(result.matches) : null;
      if (seq !== searchId) return;
      matched = ids;
      page = 1;
      apply()
    } catch (e) {
      if (seq === searchId) error('Não foi possível concluir a busca.')
    }
  }
  async function loadCities(items) {
    const missing = items.filter(i => !i.people);
    if (!missing.length) return;
    const current = revision;
    const {
      cities, revision: serverRevision
    } = await api({
      ids: missing.map(i => i.pk).join(',')
    });
    if (revision !== current) return;
    if (serverRevision && serverRevision !== current) return reload();
    for (const i of missing) i.people = [];
    for (const [pk, id, city, level, owner, tag] of cities) {
      const i = lookup.get(pk);
      if (!i || !missing.includes(i)) continue;
      i.people.push({
        city: escapeText(city),
        level,
        name: escapeText(owner),
        query: encodeURIComponent(owner),
        tag: escapeText(tag),
        own: myCities.has(id),
        ally: allyTags.has(tag)
      })
    }
  }

  const dist = i => origin ? Math.hypot(i.x - origin.x, i.y - origin.y) : 0,
    /* N-379: the same rule as espionage/services/travel.py (archive = Sea Chart Archive of the origin) */
    archive = d => num('archive') > 0 && d >= 2 ? 1 / (1 + 0.02637 * num('archive') ** 1.053 * d / (d + 20.107)) : 1,
    seconds = i => i === origin ? 0 : Math.ceil(dist(i) * 72000 / Math.max(1, num('speed')) * archive(dist(i))),
    duration = t => [Math.floor(t / 3600), Math.floor(t / 60) % 60, t % 60].map(v => String(v).padStart(2,
      '0')).join(':'),
    match = (i, p) => fold([p.name, p.city, p.tag].join(' ')).includes(fold(val('q').trim()));

  function toggle(id, button) {
    let a = el(id);
    a.hidden = !a.hidden;
    button.setAttribute('aria-expanded', !a.hidden)
  }

  function clearFilters() {
    for (const input of root.querySelectorAll('.filters input,.filters select,#intel input,#intel select'))
      input.tagName === 'SELECT' ? input.selectedIndex = 0 : input.value = '';
    search()
  }

  function show(t) {
    tab = t;
    el('tlist').classList.toggle('on', tab === 'list');
    el('tmap').classList.toggle('on', tab === 'map');
    el('map').hidden = tab !== 'map';
    el('list').hidden = tab !== 'list';
    el('swap').innerHTML = tab === 'map' ? '<i class="bi bi-list-ul"></i> Ver em lista' :
      '<i class="bi bi-map"></i> Ver no mapa';
    if (islands.length) {
      campUI();
      apply();
      if (t === 'map') {
        cx = chosen.x;
        cy = chosen.y;
        draw()
      }
    }
  }

  function choose(k) {
    chosen = islands[k];
    if (travel && origin) destination = chosen;
    apply(true);
    if (innerWidth < 941) el('side').scrollIntoView({
      behavior: 'smooth',
      block: 'start'
    })
  }
  async function inspectIsland() {
    const island = chosen;
    el('reportIcon').innerHTML = mon(island.god) || image(island.kind);
    el('atlasTitle').innerHTML = island.name + ' [' + coord(island) + ']<small>Cidades e espionagem · ' +
      resNames[island.kind] + ' ' + island.level + ' · Serraria ' + island.wood + ' · ' +
      (gods[island.god] || 'Sem milagre') + ' ' + island.gl + '</small>';
    const target = el('atlasContent');
    target.textContent = 'Carregando relatórios…';
    el('profile').showModal();
    try {
      const detail = await api({
        island: island.sid, report: 1
      }, cfg.island, true);
      if (chosen !== island) return;
      target.innerHTML = detail;
      target.onclick = event => {
        const button = event.target.closest('[data-status]');
        if (!button) return;
        for (const other of target.querySelectorAll('[data-status]')) other.classList.toggle('on',button === other);
        for (const entry of target.querySelectorAll('[data-read]')) {
          entry.hidden = !!button.dataset.status && !entry.dataset.read.split(' ').includes(button.dataset.status);
        }
        target.querySelector('.report-list').scrollTop = 0;
      };
      window.htmx?.process(target)
    } catch (e) {
      target.textContent = 'Falha ao consultar esta ilha.'
    }
  }

  function personLink(p) {
    const url = escapeText(cfg.player) + '&amp;owner_name=' + p.query;
    return cityFlag(p) + (p.name ? '<a class="inklink" href="' + url + '">' + p.name + '</a>' : '—') + (p
      .tag ? ' <small>[' + p.tag + ']</small>' : '')
  }

  // Left out (chosen from the HTMX list): targets of these alliances and players leave every count of the island
  const excluded = new Map();   // "tag:-CA-" / "player:123" -> label
  let leftOut = '';
  function recount() {
    const tags = new Set(), players = new Set();
    for (const key of excluded.keys()) {
      const [kind, value] = [key.slice(0, key.indexOf(':')), key.slice(key.indexOf(':') + 1)];
      (kind === 'tag' ? tags : players).add(kind === 'tag' ? value.toUpperCase() : value)
    }
    leftOut = [...excluded.keys()].join('|');
    for (const i of islands) {
      const b = i.base;
      if (!b || !excluded.size || (!b.tags && !b.owners)) {
        i.stats = b;
        continue
      }
      const s = {...b};
      const take = ([t, v, e, n, r, rich, stock]) => {
        s.t -= t; s.v -= v; s.e -= e; s.n -= n; s.r -= r; s.rich -= rich; s.stock -= stock
      };
      for (const [tag, row] of Object.entries(b.tags || {}))
        if (tags.has(tag.toUpperCase())) take(row);
      // a player whose alliance is already out was taken with it
      for (const [owner, [tag, ...row]] of Object.entries(b.owners || {}))
        if (players.has(owner) && !(tag && tags.has(tag.toUpperCase()))) take(row);
      i.stats = s
    }
  }

  function chips() {
    el('exclChips').innerHTML = [...excluded].map(([key, label]) => '<span class="excl-chip">' + escapeText(label) +
      '<button type="button" data-unexcl="' + escapeText(key) + '" aria-label="Voltar a mostrar ' + escapeText(label) +
      '">×</button></span>').join('')
  }

  function passesSpy(i) {
    if (layer !== 'spy') return true;
    const s = i.stats;
    if (!s) return false;
    const key = val('spyFilter');
    return s.stock >= num('minStock') && s.t >= num('minTargets') && s.rich >= num('minRich') && (!key || (key === 'done' ? s.t && s.t ===
      s.v : key === 'none' ? !s.t : s[key] > 0))
  }
  async function spyData() {
    const version = ++statsVersion;
    el('spyLegend').textContent = 'Carregando relatórios de espionagem…';
    try {
      const data = await api({summary: 1}, cfg.stats);
      if (version !== statsVersion) return;
      threshold = data.rich_threshold;
      const byId = new Map(data.islands.map(([sid, x, y, res, mir, cities, helios, t, v, e, n, r,
        rich, ring, days, stock = 0, tags = 0, owners = 0]) => [String(sid), {
          stock,
          t,
          v,
          e,
          n,
          r,
          rich,
          tags: tags || null,
          owners: owners || null
        }]));
      for (const i of islands) i.base = byId.get(i.sid);
      recount();
      el('coverage').textContent = 'Rica = cidade alvo com leitura válida e estoque ≥ ' + fmt(threshold) +
        ' · Resumo de ' + data.built
    } catch (e) {
      el('spyAdvanced').hidden = false;
      el('coverage').textContent = 'Falha ao carregar espionagem. Selecione a aba novamente.'
    }
  }

  // ── Campaign: rings around the cities the campaign spies from, day by day, and readings per day ──
  let campOn = false, camp = null, day = 0, lastDay = 0, playing = null;
  const reasons = [['new', 'Novas', '#4f86b9'], ['old_rule', 'Venceu em 48 h', '#b7a58a'], ['rich', 'Rico vencido',
    '#c99c4e'], ['poor', 'Pobre vencido', '#8bb07a'], ['failed', 'Anterior falhou', '#bb5143'], ['early',
    'Antes de vencer', '#7d5ba6']];
  const past = () => campOn && camp && day < lastDay;
  const readBy = (i, d) => (i.reads || []).filter(x => x <= d).length;

  async function loadCampaign() {
    el('campaign').hidden = false;
    el('campaign').innerHTML = '<small>Carregando a campanha…</small>';
    try {
      const data = await api({}, cfg.stats);
      const bySid = new Map(data.islands.map(r => [String(r[0]), r]));
      for (const i of islands) {
        const r = bySid.get(i.sid);
        i.ring = r ? r[13] : null;
        i.reads = r ? r[14] : [];
      }
      camp = data;
      lastDay = data.days.length;
      day = lastDay;
      el('dayRange').max = lastDay;
      el('dayRange').value = lastDay
    } catch (e) {
      camp = null;
      el('campaign').innerHTML = '<small>Falha ao carregar a campanha. Tente de novo.</small>'
    }
  }

  function frontier() {
    if (!camp || !camp.houses.length) return null;
    const tot = {}, read = {};
    for (const i of islands) {
      const t = i.base?.t || 0;
      if (i.ring == null || !t) continue;
      tot[i.ring] = (tot[i.ring] || 0) + t;
      read[i.ring] = (read[i.ring] || 0) + readBy(i, day)
    }
    const keys = Object.keys(tot).map(Number).sort((a, b) => a - b);
    if (!keys.length) return null;
    return {ring: keys.find(k => read[k] / tot[k] < .9) ?? keys[keys.length - 1], tot, read, keys}
  }

  function campaignCard() {
    const box = el('campaign');
    if (!camp) return;
    if (!camp.campaign) {
      box.innerHTML = '<h3><i class="bi bi-bullseye"></i> Campanha</h3><small>Nenhuma campanha de espionagem do mundo neste servidor.</small>';
      return
    }
    const sum = {t: 0, v: 0, e: 0, n: 0, r: 0, rich: 0};
    for (const i of islands) if (i.base) for (const k in sum) sum[k] += i.base[k] || 0;
    const tile = (n, label, color) => '<div><b>' + fmt(n) + '</b><small><i style="background:' + color + '"></i>' + label +
      '</small></div>';
    const fr = frontier(), w = camp.ring_width;
    box.innerHTML = '<div class="barline"><h3 class="grow"><i class="bi bi-bullseye"></i> Campanha</h3><small>desde ' +
      camp.campaign.started + (camp.runner ? ' · ' + escapeText(camp.runner) : '') + '</small></div>' +
      '<div class="camp-tiles">' + tile(sum.t, 'Alvos', '#2b6690') + tile(sum.v, 'Válidos', '#74e4aa') + tile(sum.e,
        'Vencidos', '#ff9478') + tile(sum.n, 'Nunca lidos', '#8fd7ff') + tile(sum.r, 'Espionando', '#ab9bf9') +
      tile(sum.rich, 'Ricos', '#ffd45a') + '</div>' + (fr ? '<div class="barline"><b class="grow">Anéis</b><small>' +
        (day < lastDay ? 'em ' + camp.days[day] : 'hoje') + '</small></div>' + fr.keys.map(k => {
          const pct = Math.round(100 * fr.read[k] / fr.tot[k]);
          return '<div class="camp-ring' + (k === fr.ring ? ' front' : '') + '"><span>' + k * w + '–' + (k + 1) * w +
            '</span><div class="bar" title="' + fmt(fr.read[k]) + ' de ' + fmt(fr.tot[k]) + ' alvos"><span style="width:' +
            pct + '%"></span></div><span style="text-align:right">' + pct + '%</span></div>'
        }).join('') : '')
  }

  function chart() {
    const box = el('rereads');
    if (!camp || !camp.rereads.length) {
      box.hidden = true;
      return
    }
    box.hidden = false;
    const n = camp.rereads.length, H = 134, W = Math.max(300, box.clientWidth - 28), bw = W / n;
    const total = d => reasons.reduce((a, [k]) => a + d[k], 0);
    const max = Math.max(1, ...camp.rereads.map(total));
    let bars = '';
    camp.rereads.forEach((d, j) => {
      let y = H;
      if (j === day) bars += '<rect x="' + j * bw + '" y="0" width="' + bw + '" height="' + H + '" fill="#4f86b91f"/>';
      for (const [k, , color] of reasons) {
        const h = d[k] / max * (H - 4);
        if (!h) continue;
        y -= h;
        bars += '<rect x="' + (j * bw + bw * .15) + '" y="' + y + '" width="' + bw * .7 + '" height="' + h + '" fill="' + color +
          '"/>'
      }
      if (n <= 31 || j % Math.ceil(n / 15) === 0) bars += '<text x="' + (j * bw + bw / 2) + '" y="' + (H + 12) +
        '" font-size="9" text-anchor="middle" fill="' + (j === day ? '#2d2a24' : '#6f6b63') + '"' + (j === day ?
          ' font-weight="700"' : '') + '>' + camp.days[j].slice(0, 2) + '</text>';
      bars += '<rect class="day" data-day="' + j + '" x="' + j * bw + '" y="0" width="' + bw + '" height="' + (H + 14) +
        '" fill="transparent"><title>' + camp.days[j] + ' · ' + fmt(total(d)) + ' leituras</title></rect>'
    });
    box.innerHTML = '<div class="barline legend"><b class="grow">Leituras de estoque por dia</b>' + reasons.map(([k,
      label, color]) => '<span class="key"><i style="background:' + color + '"></i>' + label + ' <b>' + fmt(camp.rereads
      .reduce((a, d) => a + d[k], 0)) + '</b></span>').join('') + '</div><svg viewBox="0 0 ' + W + ' ' + (H + 16) +
      '" preserveAspectRatio="none">' + bars + '</svg>'
  }

  function setDay(d) {
    day = Math.max(0, Math.min(lastDay, d));
    el('dayRange').value = day;
    if (day >= lastDay) {
      el('dayName').textContent = 'Agora';
      el('dayInfo').textContent = 'situação atual dos alvos'
    } else {
      const read = islands.reduce((a, i) => a + readBy(i, day), 0);
      el('dayName').textContent = camp.days[day] + ' · dia ' + (day + 1) + ' de ' + camp.days.length;
      el('dayInfo').textContent = fmt(read) + ' alvos lidos · +' + fmt(camp.rereads[day]?.new || 0) + ' no dia'
    }
    campaignCard();
    chart();
    draw()
  }

  function campUI() {
    const show = campOn && layer === 'spy';
    el('campBtn').classList.toggle('on', campOn);
    el('campBtn').setAttribute('aria-pressed', campOn);
    el('campaign').hidden = !show;
    el('timeline').hidden = !(show && camp?.campaign && tab === 'map');
    el('rereads').hidden = !(show && camp?.rereads?.length);
    if (!show && playing) play()
  }

  async function toggleCampaign() {
    campOn = !campOn;
    if (campOn && !camp) await loadCampaign();
    campUI();
    if (campOn && camp) setDay(day);
    else draw()
  }

  function play() {
    if (playing) {
      clearInterval(playing);
      playing = null;
      el('play').innerHTML = '<i class="bi bi-play-fill"></i>';
      return
    }
    if (!camp?.campaign) return;
    if (day >= lastDay) setDay(0);
    el('play').innerHTML = '<i class="bi bi-pause-fill"></i>';
    playing = setInterval(() => {
      if (!root.isConnected || day >= lastDay) return play();
      setDay(day + 1)
    }, 700)
  }
  const vacancy = i => i.free >= 4 ? '#76e4bb' : i.free ? '#ffda87' : '#8395a2';
  const spyKeys = [
    ['#ffd45a', 'Rica'],
    ['#ab9bf9', 'Em andamento'],
    ['#ff9478', 'Vencida'],
    ['#8fd7ff', 'Nunca lida'],
    ['#74e4aa', 'Válida'],
    ['#9aaab5', 'Sem alvo']
  ];

  function spyColor(i) {
    if (past()) {
      const t = i.base?.t || 0;
      if (!t) return '#9aaab5';
      const share = readBy(i, day) / t;
      if (!share) return '#efe2c4';
      return 'rgb(' + Math.round(150 - 60 * share) + ',' + Math.round(120 + 90 * share) + ',' + Math.round(110 - 30 *
        share) + ')'
    }
    const s = i.stats;
    return spyKeys[!s ? 5 : s.rich ? 0 : s.r ? 1 : s.e ? 2 : s.n ? 3 : s.v ? 4 : 5][0]
  }

  function legend(compact, overview, palette) {
    const key = ([color, text]) => '<span class="key"><i style="background:' + color + '"></i>' + text +
      '</span>';
    let entries = [];
    if (layer === 'spy') {
      el('spyLegend').innerHTML = spyKeys.map(key).join('');
      entries = ['<b>' + (compact ? 'Número = alvos' : 'Leituras válidas / alvos') + '</b>'];
    }
    else if (overview || layer === 'free') entries = ['<b>Vagas livres</b>', ...[
      ['#76e4bb', '4 ou mais'],
      ['#ffda87', '1 a 3'],
      ['#8395a2', 'Lotada']
    ].map(key)];
    else if (compact) entries = ['<b>Número = vagas</b>', ...palette.map((c, j) => key([c, resNames[j]]))];
    else entries = [layer === 'res' ? 'Monumento e nível · Recursos e níveis' : 'Milagre e nível'];
    if (on('mine')) entries.push(
      '<span class="flag own"><i class="bi bi-house-fill"></i> Minha cidade</span>');
    if (on('ally')) entries.push(
      '<span class="flag friend"><i class="bi bi-shield-fill"></i> Minha aliança</span>');
    if (!compact && on('changes')) entries.push(key(['#22cb9a', 'Atualizada após coleta']));
    entries.push(key(['#ffdc78', 'Seleção']));
    if (ready() && on('route')) entries.push('◯ Rota · ' + coord(origin) + ' → ' + coord(destination));
    el('legend').innerHTML = entries.join('')
  }

  function apply(keep = false) {
    if (!islands.length) return;
    if (layer === 'spy' && leftOut !== [...excluded.keys()].join('|')) recount();
    if (!keep) page = 1;
    el('rIcon').innerHTML = val('material') ? image(num('material')) : '<i class="bi bi-gem"></i>';
    el('gIcon').innerHTML = val('god') ? mon(num('god')) : '<i class="bi bi-bank"></i>';

    found = islands.filter(i => (!matched || matched.has(i.pk)) && passesSpy(i) && (val('material') ===
      '' || i.kind === num('material')) && i.free >= num('free') && (val('god') === '' || i.god === num(
      'god')) && i.level >= num('minlevel') && i.wood >= num('minwood') && i.gl >= num('mingod') && (!
      travel || !origin || !num('maxtime') || seconds(i) <= num('maxtime') * 60) && (!travel || !
      origin || !num('maxdist') || dist(i) <= num('maxdist')) && (!val('helios') || +i.helios === num(
      'helios')) && (!val('recent') || +i.recent === num('recent')));
    const n = [...el('extra').querySelectorAll('input,select')].filter(e => e.tagName === 'SELECT' ? e
      .selectedIndex : e.value).length;
    el('nextra').textContent = n ? '(' + n + ')' : '';
    if (found.length && ((!found.includes(chosen) && !chosen?.own) || (matched && found.length === 1 && !keep))) {
      chosen = found[0];
      cx = chosen.x;
      cy = chosen.y
    }
    el('count').textContent = fmt(found.length) + ' de ' + fmt(islands.length) + ' ilhas';
    el('basis').textContent = 'Coleta de ' + cfg.date;
    el('empty').hidden = !!found.length;
    el('side').hidden = !found.length && !travel && !newsOn;
    el('people').hidden = el('detail').hidden = el('inspect').hidden = !found.length;
    el('list').hidden = tab === 'map' || !found.length;
    updateTrip();
    el('listSpy').hidden = layer !== 'spy';
    if (tab === 'map') draw();
    const seq = ++viewVersion;
    if (!found.length) return;
    const list = tab === 'list' ? pageItems() : [];
    const items = [...new Set([chosen, ...list])];
    detail();
    if (tab === 'list') renderRows(list);
    const missing = items.filter(i => !i.people);
    if (!missing.length) return;
    Promise.all([loadCities(missing.slice(0, 40)), loadCities(missing.slice(40))]).then(() => {
      if (seq !== viewVersion) return;
      detail();
      if (tab === 'list') renderRows(list)
    }).catch(() => {
      if (seq === viewVersion) error('Falha ao carregar as cidades. Atualize a consulta.')
    })
  }

  function pageItems() {
    const order = {
      time: (a, b) => seconds(a) - seconds(b),
      level: (a, b) => b.level - a.level,
      free: (a, b) => b.free - a.free,
      new: (a, b) => b.updated.localeCompare(a.updated),
      rich: (a, b) => (b.stats?.rich || 0) - (a.stats?.rich || 0)
    };
    const data = found.slice().sort(order[val('order')] || ((a, b) => a.x - b.x || a.y - b.y));
    el('listname').textContent = 'Ilhas · ' + page + '/' + Math.ceil(data.length / 40);
    el('prev').disabled = page <= 1;
    el('next').disabled = page * 40 >= data.length;
    return data.slice((page - 1) * 40, page * 40)
  }

  function renderRows(items) {
    const headers = ['Ilha', 'Jogadores', 'Recursos', 'Milagre', 'Vagas'];
    if (layer === 'spy') headers.push('Ricas / alvos');
    if (travel && origin) headers.push('Viagem');
    el('cols').innerHTML = '<tr>' + headers.map(t => '<th>' + t + '</th>').join('') + '</tr>';
    el('rows').innerHTML = items.map(i => {
      const people = i.people?.slice().sort((a, b) => Number(match(i, b)) - Number(match(i, a)));
      const owners = people?.map(p => '<div class="town">' + personLink(p) + '</div>') || [];
      const more = owners.length > 3 ? '<details><summary>Mais ' + (owners.length - 3) + '</summary>' +
        owners.slice(3).join('') + '</details>' : '';
      const link = '<button class="inklink" data-choose="' + i.id + '">' + i.name + ' [' + coord(i) +
        ']</button>';
      return '<tr class="' + (i === chosen ? 'current' : '') + '"><td class="isle-cell">' + link + (i.stamp ?
          '<div><small>Atualizada ' + i.stamp + '</small></div>' : '') + '</td><td class="people-cell">' + (people ?
          (owners.length ? owners.slice(0, 3).join('') + more : '<small class="muted">Sem cidades</small>') :
          'Carregando…') + '</td><td><span class="inline">' + image(i.kind) + ' ' + i
        .level + ' ' + image(4) + ' ' + i.wood + '</span></td><td>' + mon(i.god) + (gods[i.god] ||
          'Sem milagre') + ' · ' + i.gl + '</td><td>' + i.free + '</td>' + (layer === 'spy' ? '<td>' + (i
          .stats ? i.stats.rich + ' / ' + i.stats.t : '–') + '</td>' : '') + (travel && origin ? '<td>' + duration(
          seconds(i)) + '</td>' : '') + '</tr>'
    }).join('')
  }

  function detail() {
    const i = chosen;
    el('detail').innerHTML =
      '<div class="barline"><span class="overline grow">Ilha selecionada</span><span class="chip">' + i
      .free + (i.free === 1 ? ' vaga livre' : ' vagas livres') +
      '</span></div><h2 style="margin:5px 0 11px">' + i.name +
      ' <span style="color:var(--mut);font-weight:500">[' + coord(i) + ']</span></h2><div class="two">' + [
        [i.kind, resNames[i.kind], i.level],
        [4, 'Serraria', i.wood]
      ].map(([r, t, v]) => '<div class="metric">' + image(r) + '<div><small>' + t + '</small><b>Nv. ' + v +
        '</b></div></div>').join('') +
      '</div><div class="barline" style="margin-top:11px"><b class="grow">' + mon(i.god) + ' ' + (gods[i
        .god] || 'Sem milagre') + ' · Nv. ' + i.gl + '</b><small><i class="bi bi-sun"></i> Hélios ' + (i
        .helios ? 'ativo' : 'ausente') + '</small></div>';
    const stat = i.stats;
    if (layer === 'spy' && stat) {
      el('detail').innerHTML += '<div class="spy-summary"><div>Cobertura dos alvos <b>' +
        stat.v + ' / ' + stat.t + '</b></div><progress value="' + stat.v + '" max="' + (stat.t||1) +
        '"></progress><div><span>Ricas · '+stat.rich+'</span><span>Vencidas · '+stat.e+
        '</span><span>Sem leitura · '+stat.n+'</span></div><strong>Estoque válido · '+fmt(stat.stock)+'</strong></div>';
    }
    el('people').innerHTML = '<div class="rule barline"><b class="grow">Cidades ' + (i.people?.length ??
      '') + '</b><small>' + (i.stamp ? 'Atualizada ' + i.stamp : 'Coleta ' + cfg.date) + '</small></div>' +
      (i.people ? '<div class="cities" style="max-height:300px;overflow:auto">' + i.people.slice().sort((a,
        b) => Number(match(i, b)) - Number(match(i, a))).map(m =>
        '<div class="barline minirow"><div class="grow">' + personLink(m) + '</div><small>' + m.city +
        ' · ' + m.level + '</small></div>').join('') + '</div>' : 'Carregando…')
  }

  const sea = el('ocean');

  function zoom(f) {
    scale = Math.max(.18, Math.min(2.8, scale * f));
    draw()
  }
  let travel = false,
    destination = null,
    endpoint = 0,
    matches = [],
    limit = 40;
  const ready = () => travel && origin && destination;
  const cityFlag = p => p.own ?
    '<span class="flag own" title="Minha cidade"><i class="bi bi-house-fill"></i> Minha</span>' : p.ally ?
    '<span class="flag friend" title="Minha aliança"><i class="bi bi-shield-fill"></i> Aliada</span>' : '';

  function expandMap() {
    if(!islands.length)return;
    const big = el('pair').classList.toggle('big');

    el('pair').querySelector('.bi-fullscreen,.bi-fullscreen-exit').className = 'bi bi-' + (big ?
      'fullscreen-exit' : 'fullscreen');
    draw()
  }
  root.addEventListener('keydown', e => {
    if (e.key === 'Escape' && !root.querySelector('dialog[open]') && el('pair').classList.contains(
        'big')) expandMap()
  });

  function trip(enable) {
    travel = enable;
    el('trip').hidden = !enable;
    el('tripToggle').setAttribute('aria-expanded', enable);
    el('arrow').className = 'bi bi-chevron-' + (enable ? 'up' : 'down');
    if (enable && !origin) destination = chosen;
    if (!enable) {
      el('maxtime').value = el('maxdist').value = '';
      el('order').value = 'default'
    }
    apply()
  }

  function openPoint(which) {
    endpoint = which;
    el('pickTitle').textContent = which ? 'Escolher destino' : 'Escolher origem';
    el('findIsland').value = '';
    searchPoint();
    el('picker').showModal();
    el('findIsland').focus()
  }
  let pointTimer, pointSeq = 0;

  function searchPoint() {
    const q = val('findIsland').trim(),
      seq = ++pointSeq;
    clearTimeout(pointTimer);
    const present = items => {
      matches = items;
      limit = 40;
      el('choices').scrollTop = 0;
      renderChoices()
    };
    if (!q) return present(islands.slice().sort((a, b) => Number(b.own) - Number(a.own)));
    el('choices').textContent = 'Buscando…';
    pointTimer = setTimeout(async () => {
      try {
        const ids = new Set((await api({
          q
        })).matches);
        if (seq === pointSeq) present(islands.filter(i => ids.has(i.pk)))
      } catch (e) {
        el('choices').textContent = 'Falha ao buscar ilhas.'
      }
    }, 220)
  }

  function renderChoices() {
    el('results').textContent = matches.length.toLocaleString('pt-BR') + ' ilhas';
    el('choices').innerHTML = matches.slice(0, limit).map(i =>
      '<button class="barline w-full" onclick="this.closest(&quot;#atlas&quot;).actions.setPoint(' + i
      .id + ')">' + image(i.kind) + '<b>' + coord(i) + '</b><span class="grow">' + i.name + '</span>' + (i
        .own ? cityFlag({
          own: true
        }) : '') + mon(i.god) + '<small>' + i.free + (i.free === 1 ? ' vaga' : ' vagas') +
      '</small></button>').join('') + (limit < matches.length ?
      '<button class="inklink w-full" onclick="this.closest(&quot;#atlas&quot;).actions.loadMore()">Mostrar mais</button>' :
      matches.length ? '' : 'Nenhuma ilha encontrada.')
  }

  function setPoint(id, which = endpoint) {
    if (which) destination = islands[id];
    else origin = islands[id];
    el('picker').close();
    apply();
    if (ready() && tab === 'map') center()
  }

  function exchange() {
    if (ready()) {
      [origin, destination] = [destination, origin];
      apply();
      center()
    }
  }

  function updateTrip() {
    el('from').textContent = '';
    el('order').querySelector('[value=time]').disabled = !travel || !origin;
    if (!travel) return;
    el('points').innerHTML = [origin, destination].map((i, j) => '<div class="barline"><b class="grow">' + (
        j ? 'Destino' : 'Origem') +
      '</b><button class="inklink" onclick="this.closest(&quot;#atlas&quot;).actions.setPoint(' + chosen
      .id + ',' + j + ')">Usar ' + coord(chosen) +
      '</button></div><button class="form-input endpt" onclick="this.closest(&quot;#atlas&quot;).actions.openPoint(' +
      j + ')">' + (i ? image(i.kind) + '<span class="grow">' + i.name + ' [' + coord(i) + ']</span>' :
        '<span class="grow">Escolher ilha</span>') + '<i class="bi bi-search"></i></button>').join('');
    const i = destination;
    if (!ready()) {
      el('time').textContent = 'Escolha uma origem para calcular a viagem.';
      return
    }
    if (origin === i) {
      el('time').textContent = 'Escolha ilhas diferentes para a viagem.';
      return
    }
    el('time').innerHTML = '<div class="barline"><b class="grow">' + coord(origin) + ' → ' + coord(i) +
      '</b><strong style="font-size:18px">' + duration(seconds(i)) + '</strong></div>' + dist(i).toFixed(2)
      .replace('.', ',') + ' un. · Ida e volta ' + duration(seconds(i) * 2) +
      '<br>Estimativa sem bônus nem carregamento';
    el('from').textContent = coord(origin) + ' → ' + coord(i) + ' · ' + duration(seconds(i))
  }

  /* N-440: every island that changed, with the trip from my nearest city */
  let newsOn = !!cfg.at,
    newsShown = false,
    news = [],
    newsHours = Math.max(24, cfg.since ? Math.ceil((Date.now() / 1000 - cfg.since) / 3600) : 0);
  const newsAt = i => newsOn ? news.find(n => n.island === i) : null;
  async function loadNews() {
    const at = new Map(islands.map(i => [coord(i), i]));
    news = (await api({
      changes: newsHours
    })).changes.map(n => ({
      ...n,
      island: at.get(coord(n)),
      home: n.near && at.get(coord(n.near))
    }));
    newsCard()
  }

  function newsCard() {
    const box = el('newsCard');
    box.hidden = !newsOn;
    el('newsBtn').setAttribute('aria-pressed', newsOn);
    if (!newsOn) return;
    box.innerHTML = '<div class="barline"><h3 class="grow">Mudanças <small>' + news.length + (news.length === 1 ? ' ilha' :
        ' ilhas') + '</small></h3><div class="wm-seg">' + [
        [24, '24 h'],
        [168, '7 dias']
      ].map(([h, t]) => '<button class="' + (h === 168 ? newsHours >= 168 : newsHours < 168 ? 'on' : '') + (h === 168 &&
        newsHours >= 168 ? ' on' : '') + '" onclick="this.closest(&quot;#atlas&quot;).actions.newsPeriod(' + h + ')">' + t +
      '</button>').join('') + '</div></div>' + (news.length ? '<div class="news-list">' + news.map((n, k) =>
        '<button class="news-row' + (n.island && n.island === chosen ? ' on' : '') + '" onclick="this.closest(&quot;#atlas&quot;).actions.pickNews(' +
        k + ')"><span class="barline"><b class="grow">[' + coord(n) + '] ' + (n.island?.name || '') + '</b>' + (n.near ?
          '<b class="news-time"><i class="bi bi-clock"></i> ' + n.near.time + '</b>' : '') + '</span>' + n.lines.map(line =>
          '<span class="news-line">' + escapeText(line) + '</span>').join('') + '<small class="barline"><span class="grow">' + (n
          .near ? '<i class="bi bi-house-fill"></i> ' + escapeText(n.near.city) + ' [' + coord(n.near) + '] · ' + escapeText(n.near
            .player) : '') + '</span><span>' + n.at + '</span></small></button>').join('') + '</div>' + (news.length > 1 ?
        '<button class="btn btn-secondary btn-sm w-full" onclick="this.closest(&quot;#atlas&quot;).actions.fitNews()"><i class="bi bi-arrows-fullscreen"></i> Ver as ' +
        news.length + ' no mapa</button>' : '') : '<div class="notice">Nenhuma mudança no período.</div>')
  }

  function pickNews(k) {
    const n = news[k];
    if (!n) return;
    if (!n.island) return newsCard();
    chosen = destination = n.island;
    if (n.home && n.home !== n.island) {
      origin = n.home;
      el('archive').value = n.near.archive;
      trip(true);
      center()
    } else {
      origin = null;
      trip(false);
      center()
    }
    if (tab !== 'map') show('map');
    newsCard();
    if (innerWidth < 941 && newsShown) el('map').scrollIntoView({
      behavior: 'smooth',
      block: 'start'
    })
  }

  function fitNews() {
    const spots = news.flatMap(n => n.near ? [n, n.near] : [n]);
    if (!spots.length) return;
    if (tab !== 'map') show('map');
    const xs = spots.map(s => s.x),
      ys = spots.map(s => s.y),
      base = unit / scale,
      [x1, x2, y1, y2] = [Math.min(...xs), Math.max(...xs), Math.min(...ys), Math.max(...ys)];
    cx = (x1 + x2) / 2;
    cy = (y1 + y2) / 2;
    scale = Math.max(.18, Math.min(1, (sea.clientWidth - 60) / (base * (x2 - x1 + 1.4)), (sea.clientHeight - 50) / (base * (y2 -
      y1 + 1.4))));
    draw()
  }
  async function toggleNews() {
    newsOn = !newsOn;
    if (newsOn) {
      el('side').hidden = false;
      await loadNews().catch(() => error('Não foi possível ler as mudanças.'));
      fitNews()
    } else newsCard();
    apply(true)
  }
  async function newsPeriod(hours) {
    newsHours = hours;
    await loadNews().catch(() => error('Não foi possível ler as mudanças.'));
    fitNews()
  }

  function center() {
    if(!chosen)return;
    if (ready() && tab === 'map') {
      cx = (origin.x + destination.x) / 2;
      cy = (origin.y + destination.y) / 2;
      const base = unit / scale;
      scale = Math.min(1, (sea.clientWidth - 55) / (base * (Math.abs(origin.x - destination.x) + 1)), (sea
        .clientHeight - 48) / (base * (Math.abs(origin.y - destination.y) + 1)))
    } else {
      cx = chosen.x;
      cy = chosen.y;
      scale = 1
    }
    draw()
  }


  let unit = 60,
    drag = null,
    skip = false;

  function draw() {
    if (tab !== 'map' || !islands.length || !root.isConnected || !sea.clientWidth) return;
    let w = sea.clientWidth,
      h = sea.clientHeight;
    unit = Math.min((w - 15) / (w < 470 ? 5.5 : 10.2), h / (w < 470 ? 6 : 7.45)) * scale;
    let x = v => w / 2 + (v - cx) * unit,
      y = v => h / 2 + (v - cy) * unit;
    let s =
      '<defs><pattern id="ripples" width="57" height="33" patternUnits="userSpaceOnUse"><path d="M4 6q4 3 9 0t8 0M27 23q4 3 9 0t9 0" stroke="#b5eaff" opacity=".11" fill="none"/></pattern><linearGradient id="terrain" x2=".6" y2="1"><stop stop-color="#cedc7a"/><stop offset=".55" stop-color="#81ae59"/><stop offset="1" stop-color="#578444"/></linearGradient></defs><rect width="100%" height="100%" fill="url(#ripples)"/>';
    for (let a = 1; a <= 100; a++) {
      let lines = 'stroke="#b3e5ef" opacity=".16"',
        style = 'fill="#e7f4ff" opacity=".8" font-size="10" text-anchor="middle"';
      if (x(a) > 26 && x(a) < w - 10) s += '<path d="M' + x(a - .5) + ' 0v' + h + '" ' + lines + '/>' + (on(
          'coords') && (unit > 26 || a % 5 === 0) ? '<text x="' + x(a) + '" y="14" ' + style + '>' + a +
        '</text>' : '');
      if (y(a) > 20 && y(a) < h - 6) s += '<path d="M0 ' + y(a - .5) + 'h' + w + '" ' + lines + '/>' + (on(
          'coords') && (unit > 26 || a % 5 === 0) ? '<text x="12" y="' + (y(a) + 4) + '" ' + style + '>' +
        a + '</text>' : '')
    }
    if (newsOn && on('route')) for (const n of news) if (n.near && !(ready() && n.island === destination && n.home === origin))
      s += '<path d="M' + x(n.near.x) + ' ' + y(n.near.y) + ' L' + x(n.x) + ' ' + y(n.y) +
        '" stroke="#ffe293" stroke-dasharray="2 5" stroke-width="1.8" opacity=".75"/>';
    if (ready() && on('route') && origin !== destination) {
      let d = 'M' + x(origin.x) + ' ' + y(origin.y) + ' L' + x(destination.x) + ' ' + y(destination.y);
      s += '<path d="' + d + '" stroke="#153752" stroke-width="5" opacity=".7"/><path d="' + d +
        '" stroke="#ffe293" stroke-dasharray="6 5" stroke-width="2.5"/>';
    }
    const ringFront = campOn && camp && layer === 'spy' ? frontier() : null;
    if (ringFront) {
      const rad = (ringFront.ring + 1) * camp.ring_width * unit;
      for (const [hx, hy] of camp.houses) s += '<circle pointer-events="none" cx="' + x(hx) + '" cy="' + y(hy) + '" r="' + rad +
        '" fill="#ffecbe" fill-opacity=".07" stroke="#ffe2a0" stroke-opacity=".6" stroke-width="1.5" stroke-dasharray="6 5"/>'
    }
    let paths = ['M-19 2L-15-7 -9-9 -7-14 4-13 9-7 16-8 20-3 17 6 8 8 2 14 -8 11 -16 12Z',
      'M-18-3L-9-11 -3-10 3-15 12-11 13-6 20 2 15 10 7 9 4 13 -11 9 -19 5Z',
      'M-20 2L-16-5 -5-8 -1-14 6-11 13-12 18-4 13 2 19 7 8 12 0 9 -8 13 -16 9Z'
    ];
    let labels = '',
      selectedSet = new Set(found);
    const palette = ['#ebedf6', '#d997f2', '#62def8', '#f2cb4c', '#cb9761'];
    const nearest = unit >= 22;            // islands stay pictures longer before turning into dots (Rodrigo, 19/12)
    // Keep badges within their own cell while zooming out.
    const iconUnit = Math.max(54, unit);
    const iconScale = unit / iconUnit;
    s += '<defs>' + ['#28dfff', '#2eff99'].map((color, j) => '<radialGradient id="halo' + j +
      '"><stop offset="32%" stop-color="' + color + '"/><stop offset="66%" stop-color="' + color +
      '" stop-opacity=".93"/><stop offset="82%" stop-color="' + color +
      '" stop-opacity=".46"/><stop offset="100%" stop-color="' + color +
      '" stop-opacity="0"/></radialGradient>').join('') + '</defs>';
    s += '<defs>' + [...images, ...monuments].map((src, k) => '<symbol viewBox="0 0 40 40" id="pic' + k +
      '"><image width="40" height="40" href="' + src + '"/></symbol>').join('') + '</defs>';
    const pic = (k, x, y, size) => '<use href="#pic' + k + '" x="' + x + '" y="' + y + '" width="' + size +
      '" height="' + size + '"/>';

    const compact = !nearest;
    const overview = unit < 14;

    const dotSize = Math.min(unit * .66, 26),
      half = dotSize / 2;
    for (let i of islands) {
      let a = x(i.x),
        b = y(i.y),
        told = newsAt(i),
        active = selectedSet.has(i) || i.own || told,  // my islands never fade out with a filter
        sel = active && i === chosen,
        home = ready() && on('route') && (i === origin || i === destination),
        r = Math.min(1.45, iconUnit / 65) * (sel || home ? 1.12 : .98);
      if (!active && !on('dim') && !home) continue;
      let pad = compact ? half : unit * .45;
      if (b < 15 + pad || b > h - pad || a < 20 + pad || a > w - pad) continue;
      const own = i.own && on('mine'),
        ally = i.ally && on('ally'),
        marked = own || ally;
      const glow = (j, offset, size) => '<ellipse pointer-events="none" cx="' + offset + '" cy="0" rx="' +
        size + '" ry="' + size * .9 + '" fill="url(#halo' + j + ')"/>';
      const radius = compact ? unit * .52 : Math.min(iconUnit * .53, 48);
      const halo = (own ? glow(0, ally ? -radius * .24 : 0, ally ? radius * .82 : radius) : '') + (ally ?
        glow(1, own ? radius * .24 : 0, own ? radius * .82 : radius) : '');
      const tip = coord(i) + ' · ' + i.free + ' vagas · ' + (gods[i.god] || 'Sem milagre') + ' ' + i.gl +
        ' · ' + resNames[i.kind] + ' ' + i.level + ' · Serraria ' + i.wood + (i.own ? ' · Minha cidade' :
          '') + (i.ally ? ' · Minha aliança' : '');
      if (compact) {
        const c = layer === 'spy' ? spyColor(i) : overview || layer === 'free' ? vacancy(i) : palette[i
          .kind];
        const value = layer === 'spy' ? (past() ? i.base?.t || '–' : i.stats?.t || '–') : i.free;
        s += '<g data-id="' + i.id + '" class="isle" transform="translate(' + a + ' ' + b + ')" opacity="' +
          (active || home ? 1 : .15) + '"><title>' + tip + '</title>' + halo + '<rect x="' + (-half) +
          '" y="' + (-half) + '" width="' + dotSize + '" height="' + dotSize + '" rx="' + Math.min(5, half *
            .4) + '" fill="' + c + '" stroke="' + (sel ? '#ffdf77' : home ? '#fff' : '#172b4266') +
          '" stroke-width="' + (sel || home ? 2.7 : 1) + '"/>';
        if (!overview) s +=
          '<text font-size="11" text-anchor="middle" font-weight="700" y="4" fill="#183443">' + value +
          '</text>';
        if (marked)
          for (const j of [0, 1])
            if (j ? ally : own) s += '<circle r="' + Math.max(1.6, Math.min(5, unit * .16)) + '" cx="' + (
                j ? half : -half) + '" cy="' + (-half) + '" fill="' + (j ? '#00a665' : '#0077ed') +
              '" stroke="white" stroke-width="1.3"/>';
        if (sel || home) s += '<circle r="' + (unit * .47) + '" fill="none" stroke="' + (sel ? '#ffe072' :
          'white') + '" stroke-width="2"/>';
        s += '</g>';
        continue;
      }

      let land = paths[i.id % 3],
        txt = {
          free: i.free + ' vagas',
          god: (gods[i.god] || 'Sem milagre').slice(0, 3) + ' ' + i.gl,
          spy: past() ? (i.base?.t ? readBy(i, day) + '/' + i.base.t : '–') : i.stats?.t ? i.stats.v + '/' + i.stats.t : '–'
        } [layer];
      s += '<g class="isle" transform="translate(' + a + ' ' + b + ') scale(' + iconScale + ')" opacity="' + (active || home ? 1 :
        .22) + '" ' + (active ? 'tabindex="0" role="button" aria-label="' + i.name + ' ' + coord(i) +
        '" data-id="' + i.id + '"' : '') + '><title>' + tip + '</title>' + halo;
      if (sel || home) s += '<circle r="' + (26 * r) + '" fill="#ffffff19" stroke="' + (sel ? '#ffdc78' :
        '#effaff') + '" stroke-width="2.4"/>';
      s += '<g transform="scale(' + r + ')"><path d="' + land +
        '" fill="#20556b" stroke="#65cbc9" stroke-width="5" opacity=".55" transform="translate(0 2)"/><path d="' +
        land + '" stroke="#937042" stroke-width="2" transform="translate(0 3)"/><path class="land" d="' +
        land +
        '" fill="url(#terrain)" stroke="#edd69b" stroke-width="2"/><path d="M-15 4l3-6 4 6m14-8 4-5 3 5M-8 8l2-3 3 4" fill="#34663e"/><circle cx="14" cy="5" r="2" fill="#d3b167"/></g>';
      if (layer === 'spy') {
        const color = past() && (i.reads || []).includes(day) ? '#ffffff' : spyColor(i);
        const size = Math.min(40, iconUnit * .57);
        const y = Math.min(28, iconUnit * .30);
        s += '<path d="'+land+'" transform="scale('+r+')" stroke="'+color+'" stroke-width="3.5" fill="none"/>';
        s += pic(i.god === 8 ? i.kind : 5 + i.god, -size/2, -size*.69, size);
        s += '<g transform="translate(0 '+y+')"><rect x="-18" y="-8" width="36" height="16" rx="7" stroke="'+color+
          '" stroke-width="1.5" fill="#12374c"/><text text-anchor="middle" font-size="11" font-weight="700" fill="white" y="4">'+txt+'</text></g>';
        if (i.stats?.rich && !(own && ally)) s += '<g transform="translate('+Math.min(24, iconUnit*.29)+' -8)"><circle r="7.6" fill="#865516" stroke="#ffe892"/><path fill="#ffdc55" d="M0 -6 L1.7 -2 6 -2 2.6 1 3.7 5 0 2.7 -3.7 5 -2.6 1 -6 -2 -1.7 -2Z"/></g>';
      } else if (layer === 'res' || layer === 'god') {
        const general = layer === 'res',
          z = Math.min(49, iconUnit * .62);
        s += '<g class="deity">' + pic(i.god === 8 ? i.kind : 5 + i.god, -z / 2, -z * .64 + (sel || home ?
          4 : 0), z) + '</g>';
        s += '<text class="maplabel" text-anchor="middle" x="' + (own && ally ? z * .28 : z * .39) +
          '" y="7">' + i.gl + '</text>';
        const saw = general && on('woodLevel'),
          mine = general && on('labels'),
          yy = Math.min(iconUnit * .311, 31);
        if (saw || mine) {
          const width = saw && mine ? 58 : 30;
          s += '<g transform="translate(0 ' + yy + ') scale(' + Math.min(1.15, iconUnit / 62) + ')"><rect x="' +
            (-width / 2) + '" y="-8" width="' + width +
            '" height="16" rx="6" fill="#11384e" opacity=".96"/>';
          if (mine) s += pic(i.kind, saw ? -28 : -14, -7, 14) + '<text x="' + (saw ? -7 : 7) +
            '" y="4" text-anchor="middle" class="maplabel">' + i.level + '</text>';
          if (saw) s += '<g class="wood">' + pic(4, mine ? 1 : -14, -7, 14) + '<text x="' + (mine ? 22 :
            7) + '" y="4" text-anchor="middle" font-size="11" font-weight="700" fill="#ffe29c">' + i.wood +
            '</text></g>';
          s += '</g>';
        }
        if (iconUnit > 88 && general) s += '<text class="maplabel" y="-31" text-anchor="middle">' + (sel ||
          home ? '' : coord(i) + ' · ') + i.free + (i.free === 1 ? ' vaga' : ' vagas') + '</text>';
      } else s += '<rect x="-22" y="-10" width="44" height="20" rx="7" fill="' + (layer === 'spy' ?
          spyColor(i) : vacancy(i)) + '"/><text y="4" class="maplabel" text-anchor="middle">' + txt +
        '</text>';
      if (marked) {
        const badge = (mine, x) => '<g transform="translate(' + x + ' -6) scale(' + Math.min(1.12, iconUnit /
            64) + ')"><circle r="14" fill="url(#halo' + (mine ? 0 : 1) + ')"/><circle r="9.6" fill="' + (
            mine ? '#0066d6' : '#008451') + '" stroke="white" stroke-width="1.5"/><path fill="white" d="' +
          (mine ? 'M-6 0L0-6 6 0H5V5H1.5V1H-1.5V5H-5V0Z' : 'M0-6L5-4V0Q5 4 0 6Q-5 4-5 0V-4Z') + '"/></g>';
        const offset = Math.min(28, iconUnit * .31);
        if (own) s += badge(true, -offset);
        if (ally) s += badge(false, own ? offset : -offset);
      }
      if (i.recent && on('changes') && !marked && !(layer === 'spy' && i.stats?.rich)) s += '<circle cx="' + (16 * r) + '" cy="' + (-12 * r) +
        '" r="4" stroke="#effff4" fill="#22cb9a" stroke-width="1.4"/>';
      if (sel || home) {
        s += '<circle r="' + (22 * r) + '" fill="transparent"/>';
        if (!told) labels += '<g pointer-events="none" transform="translate(' + a + ' ' + (b - (unit > 88 ? 16 : unit *
            .33)) + ') scale(' + iconScale + ')"><rect x="-19" y="-8" rx="5" width="38" height="16" fill="' + (sel ? '#ffe393' :
            '#f6fbfb') +
          '"/><text font-size="10" font-weight="700" fill="#17374b" text-anchor="middle" y="3">' + coord(
          i) + '</text></g>'
      }
      s += '</g>'
    }
    if (newsOn) for (const n of news) {
      const text = coord(n) + (n.near ? ' · ' + n.near.time : ''),
        wide = text.length * 6.1 + 14,
        up = Math.max(15, Math.min(unit * .5, 40));
      labels += '<g pointer-events="none" transform="translate(' + x(n.x) + ' ' + y(n.y) + ')"><circle r="' + Math.max(7, unit *
          .47) + '" fill="none" stroke="#ff9d5c" stroke-width="2.6"/><g transform="translate(0 ' + (-up) + ')"><rect x="' + (-wide /
          2) + '" y="-9" width="' + wide + '" height="18" rx="7" fill="' + (n.island === chosen ? '#ffe393' : '#fff') +
        '" stroke="#d9702c" stroke-width="1.4"/><text y="4" text-anchor="middle" font-size="11" font-weight="700" fill="#17374b">' +
        text + '</text></g></g>'
    }
    if (campOn && camp && layer === 'spy') for (const [hx, hy, n] of camp.houses) {
      const r = Math.max(7, Math.min(12, unit * .2));
      labels += '<g pointer-events="none" transform="translate(' + x(hx) + ' ' + y(hy) + ')"><title>Espiões saem daqui (' + n +
        ')</title><circle r="' + r + '" fill="#17324a" stroke="white" stroke-width="2"/><text y="4" text-anchor="middle" font-size="' +
        Math.max(9, r) + '" font-weight="700" fill="white">' + n + '</text></g>'
    }
    sea.innerHTML = s + labels;
    legend(compact, overview, palette);
  }
  let frame;
  function scheduleDraw() {
    if (!frame) frame = requestAnimationFrame(() => { frame = null; draw() });
  }
  sea.addEventListener('wheel', e => {
    if (e.ctrlKey || e.metaKey || !e.deltaY) return;
    e.preventDefault();
    const rect = sea.getBoundingClientRect(),
      prev = scale;
    const delta = e.deltaY * (e.deltaMode === 1 ? 18 : e.deltaMode === 2 ? 240 : 1);
    scale = Math.min(2.8, Math.max(.18, prev * Math.exp(-Math.max(-170, Math.min(170, delta)) *
    .0019)));
    const shift = (1 - prev / scale) / unit;
    cx = Math.min(100, Math.max(1, cx + (e.clientX - rect.left - rect.width / 2) * shift));
    cy = Math.min(100, Math.max(1, cy + (e.clientY - rect.top - rect.height / 2) * shift));
    unit *= scale / prev;
    scheduleDraw()
  }, {
    passive: false
  });
  sea.onpointerdown = e => {
    skip = false;
    drag = [e.clientX, e.clientY, cx, cy]
  };
  sea.onpointerup = sea.onpointercancel = () => drag = null;
  sea.onpointermove = e => {
    if (!drag) return;
    let dx = e.clientX - drag[0],
      dy = e.clientY - drag[1];
    if (Math.abs(dx) + Math.abs(dy) > 4) {
      sea.setPointerCapture(e.pointerId);
      skip = true;
      cx = Math.min(100, Math.max(1, drag[2] - dx / unit));
      cy = Math.min(100, Math.max(1, drag[3] - dy / unit));
      scheduleDraw()
    }
  };
  sea.onclick = e => {
    let g = e.target.closest('[data-id]');
    const i = g && islands[+g.dataset.id];
    // the zoom and the view stay where they are: the click only selects
    if (i && !skip && newsAt(i)) return pickNews(news.indexOf(newsAt(i)));
    if (i && !skip && (found.includes(i) || i.own)) choose(i.id)
  };
  sea.onkeydown = e => {
    let g = e.target.closest('[data-id]');
    if (g && ['Enter', ' '].includes(e.key)) {
      e.preventDefault();
      choose(+g.dataset.id)
    }
  };
  el('layers').onclick = async e => {
    const button = e.target.closest('[data-layer]');
    if (!button) return;
    layer = button.dataset.layer;
    for (const b of el('layers').children) b.classList.toggle('on', b === button);
    el('intel').hidden = layer !== 'spy';
    el('order').querySelector('[value=rich]').hidden = layer !== 'spy';
    if (layer === 'spy') await spyData();
    if (layer !== 'spy' && val('order') === 'rich') el('order').value = 'default';
    campUI();
    apply()
  };
  el('exclList').addEventListener('click', e => {
    const b = e.target.closest('[data-excl]');
    if (!b) return;
    excluded.set(b.dataset.excl + ':' + b.dataset.value, b.dataset.label);
    el('exclQ').value = '';
    el('exclList').innerHTML = '';
    chips();
    apply();
    el('exclQ').focus()
  });
  el('excl').addEventListener('click', e => {
    const b = e.target.closest('[data-unexcl]');
    if (b) {
      excluded.delete(b.dataset.unexcl);
      chips();
      apply();
      return
    }
    if (e.target.closest('.excl-box')) el('exclQ').focus()
  });
  el('exclQ').addEventListener('keydown', e => {
    if (e.key === 'Backspace' && !e.target.value && excluded.size) {
      excluded.delete([...excluded.keys()].pop());
      chips();
      apply()
    }
    if (e.key === 'Escape') el('exclList').innerHTML = '';
    if (e.key === 'Enter') {
      e.preventDefault();
      el('exclList').querySelector('[data-excl]')?.click()
    }
  });
  document.addEventListener('click', e => {
    if (root.isConnected && !e.target.closest('#excl')) el('exclList').innerHTML = ''
  });
  el('dayRange').addEventListener('input', e => setDay(+e.target.value));
  el('rereads').addEventListener('click', e => {
    const bar = e.target.closest('[data-day]');
    if (bar) setDay(+bar.dataset.day)
  });
  root.addEventListener('input', e => {
    if (['findIsland', 'exclQ', 'dayRange'].includes(e.target.id) || !e.target.id) return;
    if (e.target.id === 'q') {
      clearTimeout(searchTimer);
      searchId++;
      searchTimer = setTimeout(search, 240);
      return
    }
    if (['maxtime', 'maxdist'].includes(e.target.id) && e.target.value && !origin) {
      trip(true);
      openPoint(0);
      return
    }
    if (['maxtime', 'maxdist'].includes(e.target.id) && e.target.value && !travel) trip(true);
    apply()
  });
  el('rows').onclick = e => {
    const btn = e.target.closest('[data-choose]');
    if (btn) choose(+btn.dataset.choose)
  };

  function turn(offset) {
    page += offset;
    el('rows').parentNode.parentNode.scrollTop = 0;
    apply(true)
  }
  root.actions = {
    clearFilters,
    toggle,
    swap: () => show(tab === 'map' ? 'list' : 'map'),
    hideOptions: () => el('options').hidden = true,
    zoom,
    center,
    expandMap,
    reload,
    prevPage: () => turn(-1),
    nextPage: () => turn(1),
    toggleTrip: () => trip(!travel),
    exchange,
    closeDialog: btn => btn.closest('dialog').close(),
    searchPoint,
    useCurrent: () => setPoint(chosen.id),
    setPoint,
    openPoint,
    loadMore: () => {
      limit += 40;
      renderChoices()
    },
    inspectIsland,
    toggleCampaign,
    play,
    pickNews,
    fitNews,
    toggleNews,
    newsPeriod
  };
  if (cfg.resource) el('material').value = ({
    1: 1,
    2: 0,
    3: 2,
    4: 3
  })[cfg.resource] ?? '';
  for (const t of ['map', 'list']) el('t' + t).onclick = e => {
    if (e.ctrlKey || e.metaKey) return;
    e.preventDefault();
    e.stopPropagation();
    show(t)
  };
  show(tab);
  new ResizeObserver(() => draw()).observe(sea);
  reload();

})();
