// N-474: the bar, the panel and the cards drawn over the game during a manual control.
// Lives in a closed shadow root: the game's styles and scripts do not reach it, and it asks the game for nothing.
(function () {
  var C = window.__ikabotControl, B = '/__ikabot/panel/';
  if (!C || C.bar || !document.body) return;
  var K = ['wood', 'wine', 'marble', 'crystal', 'sulfur'], view = document.body.id;
  var NAMES = {wood: 'Madeira', wine: 'Vinho', marble: 'Mármore', crystal: 'Cristal', sulfur: 'Enxofre'};
  var COLORS = {wood: '#a8743a', wine: '#8a3b6b', marble: '#b9b3a6', crystal: '#6fb3d9', sulfur: '#e0b03c'};
  var P = Object.assign({fold: 0, open: 1, tab: 0, shut: {}}, C.prefs), A = null, W = null;
  var win = '', seg = 'res', spied = '', ask = null, from = '', to = '', toastText = '', dyeing = '', hintHtml = '', hintAt = null, picked = null, last = null;          // `last`: the city or the island touched last, kept for the panel of a phone

  var host = document.createElement('div'), shadow = host.attachShadow({mode: 'closed'}), root = document.createElement('div');
  var css = document.createElement('style');
  css.textContent = C.css; C.css = '';
  root.className = 'root'; shadow.append(css, root); document.body.appendChild(host);
  ['mousedown', 'mouseup', 'click', 'dblclick', 'wheel', 'touchstart', 'touchmove', 'touchend', 'keydown', 'keyup', 'keypress', 'contextmenu'].forEach(function (name) {
    host.addEventListener(name, function (e) { e.stopPropagation(); });           // the map must not move, no shortcut must fire
  });

  // -- small pieces
  function esc(v) { return String(v == null ? '' : v).replace(/[&<>"']/g, function (c) { return '&#' + c.charCodeAt(0) + ';'; }); }
  function icon(d, fill) { return '<svg viewBox="0 0 16 16" fill="' + (fill ? 'currentColor' : 'none') + '" stroke="currentColor" stroke-width="' + (fill ? 0 : 1.6) + '" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="' + d + '"/></svg>'; }
  var SHIELD = 'M8 1.2 13.6 3v4.6c0 3.5-2.3 5.9-5.6 7.2C4.7 13.500 2.400 11.100 2.400 7.600V3z';
  var I = {x: icon('M4 4l8 8M12 4l-8 8'), down: icon('M4 6l4 4 4-4'), right: icon('M3 8h10M9 4l4 4-4 4'), back: icon('M13 8H3M7 4L3 8l4 4'),
    fold: icon('M8 4L4 8l4 4M12.500 4l-4 4 4 4'), clock: icon('M8 1.800a6.200 6.200 0 100 12.400A6.200 6.200 0 008 1.800M8 4.800V8l2.200 1.600'),
    panel: icon('M2 3h12v10H2zM6.500 3v10'), grid: icon('M2.500 2.500h4.500v4.500H2.500zM9 2.500h4.500v4.500H9zM2.500 9h4.500v4.500H2.500zM9 9h4.500v4.500H9z'),
    hammer: icon('M9.500 5.500L3 12l1.500 1.500L11 7M7.500 3.500l3-1.500 3.500 3.500-1.500 2z'), ship: icon('M2 9.500h12l-2 4H4zM8 9V2l4 5.500H8'),
    wait: icon('M5.500 3v10M10.500 3v10'), warn: icon('M8 2l6.500 11.500h-13zM8 6.500v3M8 11.600v.1'), eye: icon('M1.500 8S4 3.500 8 3.500 14.500 8 14.500 8 12 12.500 8 12.500 1.500 8 1.500 8M8 6.300a1.700 1.700 0 100 3.400 1.700 1.700 0 000-3.400'),
    gem: icon('M4.500 2.500h7L14.500 6 8 14 1.500 6zM1.500 6h13'), war: icon(SHIELD, 1), clear: icon(SHIELD + 'M5.500 7.800l1.800 1.800 3.200-3.400'), unknown: icon(SHIELD)};
  function art(path, alt) { return '<img src="' + B + 'img/' + path.split('/').map(encodeURIComponent).join('/') + '" alt="' + esc(alt || '') + '"' + (alt ? ' title="' + esc(alt) + '"' : '') + '>'; }
  function res(k) { return art('resources/icon_' + (k === 'crystal' ? 'glass' : k) + '.png', NAMES[k] || 'Ouro'); }
  function dot(n) { return Math.round(n).toString().replace(/\B(?=(\d{3})+(?!\d))/g, '.'); }
  function short(n) { return n >= 1e6 ? (n / 1e6).toFixed(n >= 1e8 ? 0 : 1).replace('.', ',') + 'M' : n >= 1e4 ? Math.floor(n / 1000) + 'k' : dot(n); }
  function rate(n) { n = Math.round(n); return n ? '(' + (n > 0 ? '+' : '−') + dot(Math.abs(n)) + ')' : ''; }
  function span(s) { var m = Math.max(1, Math.round(s / 60)), h = Math.floor(m / 60), d = Math.floor(h / 24); return d ? d + 'd ' + h % 24 + 'h' : h ? h + 'h' + ('0' + m % 60).slice(-2) : m + 'min'; }
  function two(n) { return ('0' + n).slice(-2); }
  function when(at) {
    if (!at) return '';
    var d = new Date(at * 1000), near = Math.abs(d - Date.now()) < 72e6;
    return near ? two(d.getHours()) + ':' + two(d.getMinutes()) : two(d.getDate()) + '/' + two(d.getMonth() + 1);
  }
  function seen(at) { var d = new Date(at * 1000); return d.toDateString() === new Date().toDateString() ? when(at) : two(d.getDate()) + '/' + two(d.getMonth() + 1); }
  function number(id) { var e = document.getElementById(id); return e ? parseInt(e.textContent.replace(/\D/g, ''), 10) || 0 : null; }
  function button(action, text, more) { return '<button type="button" data-a="' + action + '" ' + (more || '') + '>' + text + '</button>'; }
  function shut(key) { return P.shut[key] ? ' class="shut"' : ''; }
  function section(key, title, body) { return '<section' + shut(key) + '>' + button('shut', esc(title) + I.down, 'class="sec" data-k="' + key + '" aria-expanded="' + !P.shut[key] + '"') + (P.shut[key] ? '' : body) + '</section>'; }

  // -- what the page shows
  function game() { try { return ikariam.getScreen() || {}; } catch (e) { return {}; } }
  function cityId() {
    var id = window.bgViewData && bgViewData.currentCityId, pick = '';
    try { pick = ikariam.model.relatedCityData.selectedCity.replace('city_', ''); } catch (e) { /* another page */ }
    return String(view === 'city' && id || pick || '');
  }
  function mine() { return A && (A.cities.find(function (c) { return c.id === cityId(); }) || A.cities[0]); }
  function origin() { return A && (A.cities.find(function (c) { return c.id === from; }) || mine()); }
  function isle() { var d = game().data || {}; return {x: +d.xCoord || 0, y: +d.yCoord || 0, name: d.name || '', cities: d.cities || []}; }
  function trip(city, x, y) {                                                       // the same count as the hub's (travel.py)
    var d = Math.hypot(city.x - x, city.y - y), a = city.archive;
    return Math.ceil(Math.max(.5, d) * 1200 * (a > 0 && d >= 2 ? 1 / (1 + .02637 * Math.pow(a, 1.053) * d / (d + 20.107)) : 1));
  }
  function nearest(x, y) { return A.cities.reduce(function (best, c) { var s = trip(c, x, y); return !best || s < best.s ? {c: c, s: s} : best; }, null); }
  function friend(id) { return W && W.friends.find(function (f) { return f[0] === String(id); }); }
  function target(id) { return W && W.targets.find(function (t) { return t.id === String(id); }); }
  function shield(t) { return !t.seen ? '<span class="soft">' + I.unknown + '</span>' : t.units.length ? '<span class="bad">' + I.war + '</span>' : '<span class="good">' + I.clear + '</span>'; }
  var BLUE = '<span class="blue">' + I.war + '</span>';
  var STATE = {queue: 'na fila de saque', raid: 'em saque', vacation: 'de férias', skip: 'marcado para não roubar'};
  function state(t) { return STATE[t.state] || (t.state === 'done' ? 'saqueada ' + seen(t.done) : ''); }
  function free(t) { return !t.state || t.state === 'done'; }

  // -- panel
  function stock(city, k) {
    var r = city.res[k], live = city.id === cityId() ? number('js_GlobalMenu_' + k) : null, have = live === null ? r.have : live;
    var held = Math.min(r.need, have);
    return {have: have, held: held, free: have - held, miss: Math.max(0, r.need - have - r.way), come: r.come, at: r.at};
  }
  function cityTab() {
    var c = mine(), miss = 0, w = c.work;
    var list = K.map(function (k) {
      var s = stock(c, k); miss += s.miss;
      return '<li>' + res(k) + '<b' + (s.held && !s.free ? ' class="bad"' : '') + '>' + dot(s.free) + '</b><span class="h" title="Reservado para obra">' + (s.held ? I.hammer + dot(s.held) : '') + '</span>'
        + (s.miss || s.come ? '<small><span class="bad">' + (s.miss ? 'faltam ' + dot(s.miss) : '') + '</span><span class="good">' + (s.come ? '+' + dot(s.come) + (s.at ? ' · ' + when(s.at) : '') : '') + '</span></small>' : '') + '</li>';
    }).join('');
    var ships = number('js_GlobalMenu_freeTransporters'), big = number('js_GlobalMenu_freeFreighters');
    return section('free', 'Livre para gastar', '<ul class="res">' + list + '</ul>' + (miss ? (ask && ask.kind === 'send' ? asking() : '<div style="margin-top:6px;display:flex">' + button('ask', I.ship + 'Mandar o que falta', 'class="btn" data-k="send" data-id="' + c.id + '"') + '</div>') : ''))
      + (w ? section('work', w.end ? 'Em obra' : 'Próxima obra', '<div class="work">' + (w.img ? art(w.img) : '') + '<div><b>' + esc(w.name) + ' ' + (w.from || 'novo') + ' → ' + w.to + '</b><small class="soft">' + (w.end ? 'pronta ' + when(w.end) : w.seconds ? span(w.seconds) : '') + '</small></div></div>') : '')
      + section('ships', 'Navios livres', '<div class="ships"><span>' + art('units/barco_mercante.png', 'Barco Mercante') + '<b>' + dot(ships === null ? A.ships.free : ships) + '</b></span><span>' + art('units/cargueiro.png', 'Cargueiro') + '<b>' + dot(big === null ? A.ships.big : big) + '</b></span></div>');
  }
  function row(ico, text, right, cls) { return '<li class="' + (cls || '') + '">' + ico + '<span>' + text + '</span><b>' + (right || '') + '</b></li>'; }
  function accountTab() {
    var out = A.attacks.map(function (a) { return row(I.war, (a.pirate ? 'Assalto pirata' : 'Ataque') + (a.city ? ' em ' + esc(a.city) : ' a caminho'), when(a.at), 'bad'); });
    A.warnings.forEach(function (w) {
      out.push(w.kind === 'wine' ? row(I.warn, 'Vinho acabando em ' + esc(w.city), span(w.hours * 3600), 'bad') : row(I.warn, NAMES[w.res] + ' enchendo em ' + esc(w.city), w.pct + '%'));
    });
    var moves = A.moves.slice(0, 6).map(function (m) {
      return row(m.back ? I.back : m.raid ? I.gem : I.ship, m.back ? esc(m.from) + ' ← ' + esc(m.to) : esc(m.from) + ' → ' + esc(m.to), m.at ? when(m.at) : '…');
    });
    if (A.moves.length > 6) moves.push(row('', 'mais ' + (A.moves.length - 6), ''));
    var jobs = A.jobs.map(function (j) { return row(I.clock, esc(j.name), when(j.at)); });
    if (A.held) jobs.unshift(row(I.wait, A.held === 1 ? '1 job esperando você sair' : A.held + ' jobs esperando você sair', ''));
    return (out.length ? '<section><ul class="rows">' + out.join('') + '</ul></section>' : '')
      + (moves.length ? section('moves', 'No mar', '<ul class="rows">' + moves.join('') + '</ul>') : '')
      + (jobs.length ? section('jobs', 'Próximos jobs', '<ul class="rows">' + jobs.join('') + '</ul>') : '')
      + section('all', 'Todas as cidades', '<div class="tot">' + K.concat('gold').map(function (k) { var t = A.totals[k] || [0, 0]; return '<span>' + res(k) + '<div><b>' + (t[0] >= 1e6 ? short(t[0]) : dot(t[0])) + '</b><small class="soft">' + (rate(t[1]) || '&nbsp;') + '</small></div></span>'; }).join('') + '</div>') + looks();
  }
  // the ones the game itself uses (own, ally, treaty) come last
  var DYES = [['#7b3fa0', 'Roxo'], ['#d98a1f', 'Âmbar'], ['#d1548f', 'Rosa'], ['#1f8f8a', 'Turquesa'], ['#3f4650', 'Grafite'], ['#59b4e6', 'Celeste'], ['#7a4a25', 'Marrom'], ['#efe8d6', 'Branco'], ['#a8174a', 'Carmim'], ['#2f6fd0', 'Azul'], ['#5f9a2f', 'Verde'], ['#e6c02f', 'Amarelo']];
  function who(name) { return String(name || '').trim().toLowerCase(); }
  function dye(name) { return A && A.roofs && A.roofs[who(name)] || ''; }
  function drop(name, label) { var c = dye(name); return button('dyes', '<i' + (c ? ' style="background:' + c + '"' : '') + '></i>', 'class="drop" data-k="' + esc(who(name)) + '" aria-expanded="' + (dyeing === who(name)) + '" aria-label="' + esc(label) + '" title="' + esc(label) + '"'); }
  function dyes(name) {
    if (!name || dyeing !== who(name)) return '';
    var now = dye(name);
    return '<div class="dyes">' + DYES.map(function (d) { return button('dye', '', 'style="background:' + d[0] + '" class="' + (now === d[0] ? 'on' : '') + '" data-k="' + d[0] + '" aria-label="' + d[1] + '" title="' + d[1] + '"'); }).join('') + button('dye', 'Original', 'class="none_' + (now ? '' : ' on') + '" data-k=""') + '</div>';
  }
  function looks() {
    var t = A.theme || {};
    return section('looks', 'Aparência', '<div class="look"><span>Opacidade</span><input type="range" data-i="op" min="40" max="100" step="5" value="' + (P.op || 100) + '" aria-label="Opacidade" style="--v:' + ((P.op || 100) - 40) / .6 + '%"><b>' + (P.op || 100) + '%</b></div>'
      + (t.accent || t.image || (t.back || []).length ? '<div class="look"><span>Tema da conta</span>' + button('theme', '<i></i>', 'class="switch" role="switch" aria-checked="' + !P.plain + '" aria-label="Tema da conta"') + '</div>' : '')
      + '<div class="look"><span>Níveis no mapa</span>' + button('levels', '<i></i>', 'class="switch" role="switch" aria-checked="' + !P.nolv + '" aria-label="Níveis no mapa"') + '</div>'
      + '<div class="look"><span>Telhados coloridos</span>' + button('roofs', '<i></i>', 'class="switch" role="switch" aria-checked="' + !P.noroof + '" aria-label="Telhados coloridos"') + '</div>'
      + (P.noroof ? '' : '<div class="look"><span>Cor desta conta</span>' + drop(A.name, 'Cor desta conta') + '</div>' + dyes(A.name)));
  }
  function light(c) { return (.299 * parseInt(c.slice(1, 3), 16) + .587 * parseInt(c.slice(3, 5), 16) + .114 * parseInt(c.slice(5, 7), 16)) / 255; }
  function paint() {                                                                 // the colours the player gave to this account in the hub
    var t = !P.plain && A && A.theme || {}, set = function (k, v) { if (v) root.style.setProperty(k, v); else root.style.removeProperty(k); };
    var back = t.back && t.back.length === 2 ? t.back : null, l = t.accent ? light(t.accent) : 1, flag = function (c, on) { root.classList.toggle(c, !!on); };
    set('--op', (P.op || 100) + '%'); set('--ac', t.accent);
    set('--hi', l < .5 ? 'color-mix(in srgb,' + t.accent + ' ' + Math.round((1 - .5) / (1 - l) * 100) + '%,#fff)' : '');         // a dark accent is lifted to show on the dark bar
    flag('tinted', t.accent); flag('night', t.night); flag('dressed', t.image); flag('solid', back); flag('deep', back && (light(back[0]) + light(back[1])) / 2 < .5);
    set('--pic', t.image ? 'url("' + B + 'theme?v=' + t.image + '")' : ''); set('--c1', back && back[0]); set('--c2', back && back[1]);
  }
  function islandTab() {
    var here = isle(), near = nearest(here.x, here.y);
    var rows = here.cities.map(function (c) {
      var id = String(c.id), t = target(id), f = friend(id);
      if (!(+c.id > 0) || A.cities.some(function (m) { return m.id === id; }) || !(t || f)) return null;
      return {v: f ? 1e15 : t.total, h: '<li>' + button('spy', (f ? BLUE : shield(t)) + '<span><b>' + esc(c.name) + '</b><small class="soft">' + esc(c.ownerName) + (f ? ' · amigo' : state(t) ? ' · ' + state(t) : '') + '</small></span><b>' + (f ? '' : short(t.total)) + '</b>', 'data-id="' + id + '"') + '</li>'};
    }).filter(Boolean).sort(function (a, b) { return b.v - a.v; });
    return '<section><div class="kv"><b>' + esc(here.name) + ' [' + here.x + ':' + here.y + ']</b><span class="soft">' + esc(near.c.name) + ' <b>' + (near.c.x === here.x && near.c.y === here.y ? 'aqui' : span(near.s)) + '</b></span></div></section>'
      + section('isle', 'Espionadas', rows.length ? '<ul class="list">' + rows.map(function (r) { return r.h; }).join('') + '</ul>' : '<div class="soft">Nenhuma nesta ilha</div>');
  }
  function islands() {
    var o = origin(), by = {};
    (W ? W.targets : []).forEach(function (t) {
      if (!free(t) || t.old) return;
      var k = t.x + ':' + t.y, i = by[k] || (by[k] = {k: k, x: t.x, y: t.y, total: 0, war: 0, seen: 1, list: []});
      i.total += t.total; i.list.push(t); if (t.units.length) i.war = 1; if (!t.seen) i.seen = 0;
    });
    return Object.keys(by).map(function (k) { by[k].s = trip(o, by[k].x, by[k].y); return by[k]; });
  }
  function mapTab() {
    var o = origin(), at = /(\d{1,3})\D+(\d{1,3})/.exec(to);
    var near = islands().filter(function (i) { return i.total >= 2e5; }).sort(function (a, b) { return a.s - b.s; }).slice(0, 7);
    return section('calc', 'Distância', '<div class="calc"><select data-i="from" aria-label="De">' + A.cities.map(function (c) { return '<option value="' + c.id + '"' + (c === o ? ' selected' : '') + '>' + esc(c.name) + '</option>'; }).join('') + '</select>' + I.right + '<input data-i="to" aria-label="Para" inputmode="text" placeholder="83:72" value="' + esc(to) + '"><b>' + (at ? span(trip(o, +at[1], +at[2])) : '–') + '</b></div>')
      + section('near', 'Para roubar, perto de ' + o.name, near.length ? '<ul class="near">' + near.map(function (i) { return '<li>' + button('goto', (i.war ? '<span class="bad">' + I.war + '</span>' : i.seen ? '<span class="good">' + I.clear + '</span>' : '<span class="soft">' + I.unknown + '</span>') + '<span>' + i.k + '</span><b>' + short(i.total) + '</b><i>' + span(i.s) + '</i>', 'data-id="' + i.k + '"') + '</li>'; }).join('') + '</ul>' : '<div class="soft">Nenhuma espionagem com saque</div>');
  }
  function panel() {
    var here = view === 'island' ? ['Ilha', islandTab] : view === 'worldmap_iso' ? ['Mapa', mapTab] : ['Cidade', cityTab], on = P.tab ? 1 : 0;
    var top = A && A.cities.length && !on ? touched() : '', body = !A ? '<div class="none">Carregando…</div>' : !A.cities.length ? '<div class="none">A conta ainda não foi lida</div>' : on ? accountTab() : top + here[1]();
    return '<div class="card panel"><div class="tabs">' + button('tab', here[0], 'data-k="0" class="' + (on ? '' : 'on') + '"') + button('tab', 'Conta', 'data-k="1" class="' + (on ? 'on' : '') + '"') + button('panel', I.x, 'class="x" aria-label="Fechar"') + '</div><div class="body">' + body + '</div>'
      + '<div class="foot2">' + button('win', I.grid + 'Minhas cidades', 'class="btn" data-k="cities"') + button('win', I.war + 'Tropas', 'class="btn" data-k="foes" title="Tropas inimigas"') + '</div></div>';
  }

  // -- a city of somebody else
  function asking() {
    var p = ask.plan, head = {raid: 'Roubar', spy: 'Espionar', send: 'Mandar o que falta'}[ask.kind];
    if (ask.done) return '<div class="say good">' + I.clear + esc(ask.done) + '</div>';
    if (ask.error) return '<div class="ask"><div class="say bad">' + I.warn + '<span>' + esc(ask.error) + '</span></div><div class="two">' + button('no', 'Voltar', 'class="btn"') + '</div></div>';
    if (!p) return '<div class="soft">Conferindo…</div>';
    return '<div class="ask">' + (p.from ? '<div class="kv"><span>De ' + esc(p.from) + '</span><b>' + (p.trip ? span(p.trip) : '') + '</b></div>' : '') + (p.text ? '<div class="soft">' + esc(p.text) + '</div>' : '')
      + (p.old ? '<div class="bad"><b>Leitura vencida</b></div>' : '') + (p.place ? '<div class="soft">' + p.place + 'º da fila</div>' : '')
      + (p.units.length ? '<div class="us">' + p.units.map(function (u) { return '<span>' + (u[0] ? art(u[0], u[2]) : esc(u[2])) + dot(u[1]) + '</span>'; }).join('') + '</div>' : '')
      + (p.sends || []).map(function (s) { return '<div class="sends"><small class="soft">' + esc(s.from) + '</small><div>' + Object.keys(s.res).map(function (k) { return '<span>' + res(k) + dot(s.res[k]) + '</span>'; }).join('') + '</div></div>'; }).join('')
      + '<div class="two">' + button('no', 'Voltar', 'class="btn"') + button('yes', head, 'class="btn go"' + (ask.busy ? ' disabled' : '')) + '</div></div>';
  }
  function cityInfo(id) {
    var t = target(id), f = friend(id), c = isle().cities.find(function (x) { return String(x.id) === id; }) || {}, own = A.cities.find(function (x) { return x.id === id; });
    if (own) {
      var men = own.troops.concat(own.fleet), w = own.work;
      return {name: own.name, owner: A.name, ally: '', mark: '', body: '<section>' + five(K.map(function (k) { return own.res[k].have; })) + '</section>'
        + (w ? '<section><div class="work">' + (w.img ? art(w.img) : '') + '<div><b>' + esc(w.name) + ' ' + (w.from || 'novo') + ' → ' + w.to + '</b><small class="soft">' + (w.end ? 'pronta ' + when(w.end) : 'próxima obra') + '</small></div></div></section>' : '')
        + (men.length ? '<section>' + tiles(men) + '</section>' : '')};
    }
    var name = (t && t.name) || c.name || 'Cidade', owner = (t && t.owner) || c.ownerName || (f && f[3]) || '', o, body = '';
    var mark = f ? BLUE : t ? shield(t) : '<span class="soft">' + I.eye + '</span>';
    if (f) body = '<section><div class="say blue">' + BLUE + 'Amigo, não roubar</div></section>';
    if (t) {
      o = nearest(t.x, t.y);
      body += '<section><div class="big"><b>' + short(t.total) + '</b><span>' + (state(t) || 'para roubar') + '</span></div>' + (t.total ? '<div class="mix">' + K.map(function (k, i) { return t.res[i] ? '<i style="flex:' + t.res[i] + ';background:' + COLORS[k] + '"></i>' : ''; }).join('') + '</div>' : '') + five(t.res) + '</section>'
        + '<section>' + (!t.seen ? '<div class="soft">Tropas não espionadas</div>' : t.units.length ? tiles(t.units) : '<div class="say good">' + I.clear + 'Sem tropas</div>') + '</section>'
        + '<section><div class="foot"><span>muralha<b>' + (t.wall == null ? '?' : t.wall) + '</b></span><span>de ' + esc(o.c.name) + '<b>' + span(o.s) + '</b></span><span>lida<b class="' + (t.old ? 'bad' : '') + '">' + seen(t.read) + '</b></span></div></section>';
    } else if (!f) body = '<section class="soft">' + (W ? 'Ainda não espionada' : 'Carregando…') + '</section>';
    if (!f && W) body += '<section>' + (ask && ask.kind !== 'send' ? asking() : '<div style="display:flex;gap:6px">' + button('ask', I.eye + (t ? 'Espionar de novo' : 'Espionar'), 'class="btn" data-k="spy" data-id="' + id + '"') + (t && free(t) ? button('ask', I.gem + 'Roubar', 'class="btn go" data-k="raid" data-id="' + id + '"') : '') + '</div>') + '</section>';
    return {name: name, owner: owner, ally: t && t.ally || '', mark: mark, body: body};
  }
  function tiles(units) { return '<div class="tile">' + units.map(function (u) { return '<span>' + (u[0] ? art(u[0], u[2]) : '<small>' + esc(u[2]) + '</small>') + dot(u[1]) + '</span>'; }).join('') + '</div>'; }
  function crown(i, close) { return '<div>' + i.mark + '<b>' + esc(i.name) + '</b>' + (i.owner && !P.noroof ? drop(i.owner, 'Cor dos telhados de ' + i.owner) : '') + (close || '') + '</div><small>' + esc(i.owner) + (i.ally ? ' [' + esc(i.ally) + ']' : '') + '</small>'; }
  function paints(i) { return i.owner && !P.noroof && dyeing === who(i.owner) ? '<section>' + dyes(i.owner) + '</section>' : ''; }
  function spyCard() {
    var i = cityInfo(spied);
    return '<div class="card spy" style="left:296px;top:204px"><header>' + crown(i, button('nospy', I.x, 'class="x" aria-label="Fechar"')) + '</header><div class="body">' + paints(i) + i.body + '</div></div>';
  }
  function touched() {                                                                 // on a phone the panel covers the card: it starts by what was touched
    if (!last || !root.classList.contains('ph')) return '';
    if (view === 'island') { var i = cityInfo(last); return '<section class="sel">' + crown(i) + '</section>' + paints(i) + i.body; }
    return view === 'worldmap_iso' ? islandCard(last, 'panel') : '';
  }
  function five(list) { return '<div class="five">' + K.map(function (k, i) { return '<span>' + res(k) + short(list[i]) + '</span>'; }).join('') + '</div>'; }

  // -- windows
  function cap(r) { var p = r.cap ? Math.min(100, 100 * r.have / r.cap) : 0; return p; }
  function citiesWin() {
    var phone = root.classList.contains('ph'), body, sum = K.map(function (k) { return [0, 0]; });
    A.cities.forEach(function (c) { K.forEach(function (k, i) { sum[i][0] += c.res[k].have; sum[i][1] += c.res[k].rate; }); });
    if (seg === 'res' && phone) body = A.cities.map(function (c) { return '<section><div class="kv"><b>' + esc(c.name) + '</b><small class="soft">' + c.x + ':' + c.y + '</small></div><div class="five" style="margin-top:6px">' + K.map(function (k) { return '<span>' + res(k) + short(c.res[k].have) + '<small>' + (rate(c.res[k].rate) || '&nbsp;') + '</small></span>'; }).join('') + '</div></section>'; }).join('');
    else if (seg === 'res') body = '<table class="grid"><tr><th></th>' + K.map(function (k) { return '<th>' + res(k) + '</th>'; }).join('') + '<th class="soft">Armazém</th></tr>' + A.cities.map(function (c) {
      var most = Math.max.apply(0, K.map(function (k) { return cap(c.res[k]); }));
      return '<tr><td><b>' + esc(c.name) + '</b><small>' + c.x + ':' + c.y + '</small></td>' + K.map(function (k) { return '<td>' + dot(c.res[k].have) + '<small>' + (rate(c.res[k].rate) || '&nbsp;') + '</small></td>'; }).join('') + '<td>' + dot(c.res.wood.cap) + '<span class="cap"><i class="' + (most >= 90 ? 'hot' : '') + '" style="width:' + most + '%"></i></span></td></tr>';
    }).join('') + '<tr class="sum"><td>Total</td>' + sum.map(function (s) { return '<td>' + dot(s[0]) + '<small>' + (rate(s[1]) || '&nbsp;') + '</small></td>'; }).join('') + '<td></td></tr></table>';
    else {
      var army = seg === 'army', cols = {};
      A.cities.forEach(function (c) { if (army) c.troops.concat(c.fleet).forEach(function (u) { cols[u[0] || u[2]] = u[2]; }); else Object.keys(c.buildings).forEach(function (p) { var b = c.buildings[p]; cols[b[1] || b[0]] = b[0]; }); });
      var keys = Object.keys(cols);
      body = keys.length ? '<div class="wide"><table class="grid"><tr><th></th>' + keys.map(function (k) { return '<th class="c">' + (/\.png$/.test(k) ? art(k, cols[k]) : '<small>' + esc(k) + '</small>') + '</th>'; }).join('') + '</tr>' + A.cities.map(function (c) {
        return '<tr><td><b>' + esc(c.name) + '</b></td>' + keys.map(function (k) { var v = army ? c.troops.concat(c.fleet).filter(function (u) { return (u[0] || u[2]) === k; }).map(function (u) { return dot(u[1]); }) : c.levels[k] || []; return '<td class="c">' + (v.join(' ') || '<span class="soft">·</span>') + '</td>'; }).join('') + '</tr>';
      }).join('') + '</table></div>' : '<div class="none">Nenhuma tropa nas cidades</div>';
    }
    return '<div class="card win"><header><b>' + (phone ? 'Cidades' : 'Minhas cidades') + '</b><div class="seg">' + [['res', 'Recursos'], ['build', 'Edifícios'], ['army', 'Tropas']].map(function (s) { return button('seg', s[1], 'data-k="' + s[0] + '" class="' + (seg === s[0] ? 'on' : '') + '"'); }).join('') + '</div>' + button('nowin', I.x, 'class="x" aria-label="Fechar"') + '</header><div class="body">' + body + '</div></div>';
  }
  function foesWin() {
    var here = view === 'island' ? isle() : mine(), by = {};
    (W ? W.targets : []).forEach(function (t) { (by[t.x + ':' + t.y] = by[t.x + ':' + t.y] || []).push(t); });
    var body = Object.keys(by).map(function (k) { var t = by[k][0], n = nearest(t.x, t.y); return {k: k, d: Math.hypot(t.x - here.x, t.y - here.y), n: n, list: by[k].sort(function (a, b) { return b.total - a.total; })}; })
      .sort(function (a, b) { return a.d - b.d; }).slice(0, 8).map(function (i) {
        return '<div class="isl">' + i.k + '<span>' + (i.n.c.x + ':' + i.n.c.y === i.k ? esc(i.n.c.name) + ' está aqui' : span(i.n.s) + ' de ' + esc(i.n.c.name)) + '</span></div>' + i.list.map(function (t) {
          return button('spy', shield(t) + '<span><b>' + esc(t.name) + '</b><small>' + esc(t.owner) + '</small></span><span class="us">' + (t.units.map(function (u) { return '<span>' + (u[0] ? art(u[0], u[2]) : esc(u[2])) + dot(u[1]) + '</span>'; }).join('') || '<small>' + (t.seen ? 'sem tropas' : 'não espionadas') + '</small>') + '</span><span class="r"><small>muralha ' + (t.wall == null ? '?' : t.wall) + '</small></span><b>' + short(t.total) + '</b>', 'class="foe" data-id="' + t.id + '"');
        }).join('');
      }).join('');
    return '<div class="card win foes"><header><b>Tropas inimigas</b>' + button('nowin', I.x, 'class="x" aria-label="Fechar"') + '</header><div class="body">' + (body || '<div class="none">' + (W ? 'Nenhuma espionagem ainda' : 'Carregando…') + '</div>') + '</div></div>';
  }

  // -- bar
  function face() { return A && A.avatar ? '<img class="face" src="' + B + 'avatar" alt="">' : '<span class="face">' + esc(A ? A.initials : '') + '</span>'; }
  function left() { return C.left === null ? null : Math.max(0, Math.round(C.left - (Date.now() - C.at) / 1000)); }
  function bar() {
    var hits = A ? A.attacks.length : 0, alarm = hits ? '<span class="dot">' + hits + '</span>' : '', s = left(), late = s !== null && s <= 300;
    if (P.fold) return button('fold', face() + alarm, 'class="mini' + (late ? ' late' : '') + '" aria-label="Abrir a barra"');
    return '<div class="bar">' + button('attack', face() + '<span>' + esc(A ? A.name : '') + '</span>' + alarm, 'class="who"') + (C.bad ? '<span class="noproxy">' + I.warn + 'Sem proxy</span>' : '')
      + button('panel', I.panel + 'Painel', 'class="' + (P.open ? 'on' : '') + '"') + button('renew', '', 'class="clock" title="Tempo sem uso até encerrar. Clique para renovar."')
      + button('end', 'Encerrar', 'class="end"') + button('fold', I.fold, 'class="fold" aria-label="Recolher"') + '</div>';
  }
  var lateBefore = null, title = '';
  function tick() {
    var s = left(), late = s !== null && s <= 300, e = root.querySelector('.clock');
    if (late !== lateBefore) {
      if (late) title = document.title; else if (title) document.title = title;
      if (lateBefore !== null || late) { lateBefore = late; draw(); return; }
      lateBefore = late;
    }
    var left5 = s === null ? '' : Math.floor(s / 60) + ':' + two(s % 60);
    if (late) document.title = '(' + left5 + ') ' + title;
    if (!e) return;
    e.hidden = s === null; e.style.display = s === null ? 'none' : ''; e.className = 'clock' + (late ? ' late' : '');
    var html = I.clock + (late ? left5 + ' · Continuar' : Math.ceil((s || 0) / 60) + ' min');
    if (e.dataset.t !== html) { e.dataset.t = html; e.innerHTML = html; }
  }

  var scrolled = {}, shown = '';
  function draw() {
    if (drag && drag.on) return;                                                       // not under the finger: it is drawn when it lands
    var before = {};
    root.querySelectorAll('.card').forEach(function (e) { e.classList.remove('new'); before[e.className] = 1; var b = e.querySelector('.body'); if (b) scrolled[e.className] = b.scrollTop; });
    var focus = shadow.activeElement && shadow.activeElement.dataset.i, caret = focus && shadow.activeElement.selectionStart;
    var phone = root.classList.contains('ph'), body = '', ready = A && A.cities.length;
    var spy = ready && spied, big = ready && win;
    // on a phone one thing at a time, over the others
    var pick = phone && view === 'worldmap_iso' && !spy && !big && islandCard(picked, true);
    if (pick) body += pick;
    if (P.open && !P.fold && !(phone && (spy || big || pick))) body += panel();
    if (big && !(phone && spy)) body += win === 'cities' ? citiesWin() : foesWin();
    if (spy) body += spyCard();
    root.innerHTML = body + bar() + (toastText ? '<div class="toast">' + esc(toastText) + '</div>' : '') + '<div class="slot"></div>';
    root.querySelectorAll('.card').forEach(function (e) { var b = e.querySelector('.body'), t = b && scrolled[e.className]; if (t) b.scrollTop = t; move(e, key(e)); raise(e); if (!before[e.className]) e.classList.add('new'); });
    var low = root.querySelector('.bar,.mini'); if (low) move(low, 'bar');
    if (focus) { var f = root.querySelector('[data-i="' + focus + '"]'); if (f) { f.focus(); if (caret != null && f.setSelectionRange) f.setSelectionRange(caret, caret); } }
    var open = dyeing && root.querySelector('.body .dyes'); if (open && shown !== dyeing) { shown = dyeing; open.scrollIntoView({block: 'nearest'}); } else if (!dyeing) shown = '';
    showHint(); tick();
  }
  function keep() { post('prefs', {prefs: JSON.stringify({fold: P.fold, open: P.open, tab: P.tab, shut: P.shut, place: P.place, op: P.op, plain: P.plain, nolv: P.nolv, noroof: P.noroof})}).catch(function () {}); }
  function toast(text) { toastText = text; draw(); setTimeout(function () { if (toastText === text) { toastText = ''; draw(); } }, 4500); }

  // -- talking to the hub
  function get(path) { return fetch(B + path, {credentials: 'same-origin'}).then(function (r) { if (!r.ok) throw r; return r.json(); }); }
  function post(path, data) {
    return fetch(B + path, {method: 'POST', credentials: 'same-origin', headers: {'X-Requested-With': 'panel'}, body: new URLSearchParams(data)}).then(function (r) {
      return r.status === 204 ? {} : r.json().catch(function () { return {error: 'O hub não respondeu. Tente de novo.'}; });
    });
  }
  function readAccount() { return get('account').then(function (d) { A = d; store('a', d); paint(); marks(); draw(); }).catch(function () {}); }
  function readWorld() {
    return get('world').then(function (d) {
      d.targets = d.targets.map(function (r) {                                       // sent as rows: there are thousands
        return {id: r[0], x: r[1], y: r[2], name: r[3], owner: r[4], ally: r[5], res: r[6], total: r[7], seen: r[9], wall: r[10], read: r[11], old: r[12], state: r[13], done: r[14],
          units: r[8].map(function (u) { var k = d.units[u[0]]; return [k[0], u[1], k[1]]; })};
      });
      d.land = {}; (d.islands || []).forEach(function (i) { d.land[i[0] + ':' + i[1]] = i; });
      W = d; marks(); draw();
    }).catch(function () {});
  }
  function store(k, v) { try { sessionStorage.setItem('xp-' + k, JSON.stringify(v)); } catch (e) { /* full or off */ } }
  function stored(k) { try { return JSON.parse(sessionStorage.getItem('xp-' + k)); } catch (e) { return null; } }
  function question(kind, id) {
    var mine_ = ask = {kind: kind, id: id}; draw();
    get('plan/' + kind + '?city=' + encodeURIComponent(id)).then(function (d) { if (d.error) mine_.error = d.error; else mine_.plan = d; }, function () { mine_.error = 'O hub não respondeu. Tente de novo.'; })
      .then(function () { if (ask === mine_) draw(); });
  }
  function confirmed() {
    var a = ask; if (!a || !a.plan || a.busy) return;
    a.busy = 1; draw();
    post('do/' + a.kind, {city: a.id, stamp: a.plan.stamp}).then(function (d) { if (d.ok) a.done = d.ok; else { a.error = d.error || 'Não foi criado.'; a.plan = null; } }, function () { a.error = 'O hub não respondeu. Confira em Jobs antes de repetir.'; a.plan = null; })
      .then(function () { a.busy = 0; draw(); if (a.done) { readAccount(); readWorld(); } });
  }

  var acts = {
    panel: function () { P.open = P.open ? 0 : 1; if (root.classList.contains('ph')) { if (spied || win || picked) { if (spied || picked) P.tab = 0; P.open = 1; spied = win = ''; picked = null; } } keep(); },
    tab: function (e) { P.tab = +e.dataset.k; ask = null; keep(); }, shut: function (e) { var k = e.dataset.k; if (P.shut[k]) delete P.shut[k]; else P.shut[k] = 1; keep(); },
    fold: function () { P.fold = P.fold ? 0 : 1; keep(); }, attack: function () { P.open = 1; P.tab = 1; spied = win = ''; keep(); },
    win: function (e) { win = win === e.dataset.k ? '' : e.dataset.k; front = 'win'; if (win) spied = ''; }, nowin: function () { win = ''; }, seg: function (e) { seg = e.dataset.k; },
    nopick: function () { picked = null; }, enter: function () { location.href = '?view=island&islandId=' + (picked || last).id; },
    spy: function (e) { spied = last = e.dataset.id; front = 'spy'; ask = null; if (view !== 'island' || root.classList.contains('ph')) win = ''; }, nospy: function () { spied = ''; ask = null; },
    ask: function (e) { question(e.dataset.k, e.dataset.id); }, no: function () { ask = null; }, yes: confirmed,
    'goto': function (e) { var xy = e.dataset.id.split(':'); to = e.dataset.id; var url = '?view=worldmap_iso&islandX=' + xy[0] + '&islandY=' + xy[1]; if (window.ajaxHandlerCall) ajaxHandlerCall(url); else location.href = url; },
    theme: function () { P.plain = P.plain ? 0 : 1; paint(); keep(); },
    roofs: function () { P.noroof = P.noroof ? 0 : 1; dyeing = ''; roofs(); keep(); },
    dyes: function (e) { dyeing = dyeing === e.dataset.k ? '' : e.dataset.k; },
    dye: function (e) {
      var p = dyeing, c = e.dataset.k, was = A.roofs[p]; A.roofs[p] = c; store('a', A); roofs();
      post('roof', {player: p, color: c}).then(function (d) { if (d.error) throw d.error; }).catch(function (why) { A.roofs[p] = was; roofs(); toast(typeof why === 'string' ? why : 'O hub não respondeu. Tente de novo.'); });
    },
    levels: function () { P.nolv = P.nolv ? 0 : 1; marks(); keep(); },
    renew: function () { C.beat(true); }, end: function () { C.end(); }
  };
  root.addEventListener('click', function (e) {
    var b = e.target.closest('[data-a]'); if (!b || b.disabled || Date.now() - dragged < 250) return;
    acts[b.dataset.a](b); draw();
  });
  root.addEventListener('input', function (e) {
    if (e.target.dataset.i !== 'op') return;
    P.op = +e.target.value; e.target.style.setProperty('--v', (P.op - 40) / .6 + '%'); e.target.nextElementSibling.textContent = P.op + '%'; paint();
  });
  root.addEventListener('input', function (e) { if (e.target.dataset.i === 'to') { to = e.target.value; draw(); } });
  root.addEventListener('change', function (e) { if (e.target.dataset.i === 'op') keep(); });
  root.addEventListener('change', function (e) { if (e.target.dataset.i === 'from') { from = e.target.value; draw(); } });

  // -- everything can be dragged: by any point with the mouse, a card by its top or its foot with the finger (the rest scrolls)
  var place = P.place || (P.place = {}), drag = null, dragged = 0;
  var front = '';                                                                     // the one touched last stays over the others
  function raise(e) { e.style.zIndex = key(e) === front ? 2 : ''; }
  var HANDLE = '.card>header,.tabs,.foot2,.spy>header,.bar,.mini';
  function key(e) { return e.classList.contains('card') ? e.className.split(' ')[1] : 'bar'; }
  function fixed(k) { return root.classList.contains('ph') && k !== 'bar' || root.classList.contains('ph') && !P.fold; }      // on a phone they rise from below
  function move(e, k) {
    var p = place[k], w = root.clientWidth, h = root.clientHeight; if (!p || fixed(k)) return;
    var y = Math.max(0, Math.min(p[1], h - (k === 'bar' ? e.offsetHeight : 200)));
    e.style.right = e.style.bottom = 'auto'; e.style.top = y + 'px'; e.style.left = Math.max(0, Math.min(p[0], w - e.offsetWidth)) + 'px';
    if (k !== 'bar') e.style.maxHeight = h - y - 8 + 'px';
  }
  root.addEventListener('pointerdown', function (e) {
    var card = e.target.closest('.card'); if (card) { front = key(card); root.querySelectorAll('.card').forEach(raise); }
    var t = e.target, free = e.pointerType === 'mouse' && card && !t.closest('input,select') && !(getComputedStyle(t).overflowY === 'auto' && e.offsetX >= t.clientWidth);
    var h = e.button === 0 && (t.closest(HANDLE) || free && card), c = h && (h.closest('.card') || h);
    if (!c || fixed(key(c))) return;
    var r = c.getBoundingClientRect(), s = r.width / c.offsetWidth;
    drag = {c: c, k: key(c), h: h, id: e.pointerId, s: s, x: e.clientX, y: e.clientY, dx: (e.clientX - r.left) / s, dy: (e.clientY - r.top) / s, on: false};
  });
  addEventListener('pointermove', function (e) {                                       // the whole window: a quick hand leaves the piece behind
    if (!drag || e.pointerId !== drag.id) return;
    if (!drag.on) { if (Math.hypot(e.clientX - drag.x, e.clientY - drag.y) < 6) return; drag.on = true; root.classList.add('dragging'); }
    var o = root.getBoundingClientRect();
    place[drag.k] = [Math.round((e.clientX - o.left) / drag.s - drag.dx), Math.round((e.clientY - o.top) / drag.s - drag.dy)]; move(drag.c, drag.k);
  }, true);
  ['pointerup', 'pointercancel'].forEach(function (n) { addEventListener(n, function () {
    if (!drag) return;
    var moved = drag.on; drag = null; root.classList.remove('dragging');
    if (moved) { dragged = Date.now(); keep(); draw(); }
  }, true); });
  root.addEventListener('mousedown', function (e) { if (e.target.closest(HANDLE) && !e.target.closest('input,select')) e.preventDefault(); });       // no native drag, no selection
  root.addEventListener('dblclick', function (e) {                                     // back to where it is born
    var h = e.target.closest('.card>header,.tabs,.foot2'); if (!h || e.target.closest('button')) return;
    delete place[key(h.closest('.card'))]; keep(); draw();
  });

  // -- what is written in the game's own pieces: small, and only what is missing there
  function tag(el, text, css) { var s = document.createElement('span'); s.dataset.xp = 1; s.style.cssText = css; s.innerHTML = text; el.appendChild(s); return s; }
  function clean(el) { el.querySelectorAll('[data-xp]').forEach(function (s) { s.remove(); }); }
  function production() {
    var m = window.ikariam && ikariam.model; if (!m || !document.getElementById('resources_wood')) return;
    var good = {1: 'wine', 2: 'marble', 3: 'crystal', 4: 'sulfur'}[+m.producedTradegood], per = {wood: +m.resourceProduction * 3600, wine: -(+m.wineSpendings || 0)};
    if (good) per[good] = (per[good] || 0) + m.tradegoodProduction * 3600;
    K.forEach(function (k) {
      var li = document.getElementById('resources_' + (k === 'crystal' && !document.getElementById('resources_crystal') ? 'glass' : k)), n = document.getElementById('js_GlobalMenu_' + k), c = A && mine();
      if (!li || !n) return;
      if (n.nextElementSibling && n.nextElementSibling.dataset.xp) n.nextElementSibling.remove();
      if (Math.round(per[k] || 0)) n.after(tag(document.createElement('i'), rate(per[k]), 'position:absolute;left:32px;top:18px;font-size:9px;line-height:11px;color:' + (per[k] > 0 ? '#5d7a2c' : '#a3261a') + ';font-weight:normal;white-space:nowrap'));
      var table = li.querySelector('.tooltip tbody'); if (!table || !c) return;
      clean(table);
      var s = stock(c, k), r = c.res[k], last = document.getElementById('js_GlobalMenu_branchOffice_' + k), hour = per[k] || 0, all = A.totals[k], moved = [];
      last = last && last.closest('tr');
      function line(name, value, bold) {
        var tr = document.createElement('tr'); tr.className = 'altTooltip'; tr.dataset.xp = 1;
        tr.innerHTML = '<td class="smallFont"' + (value ? '' : ' colspan="2"') + '>' + (bold ? '<b>' + name + '</b>' : name) + '</td>' + (value ? '<td class="rightText" style="white-space:nowrap">' + value + '</td>' : '');
        if (last) last.after(tr); else table.appendChild(tr);
        last = tr;
      }
      if (hour > 0 && r.cap > s.have) line('Armazém cheio em:', span((r.cap - s.have) / hour * 3600));
      if (hour < 0 && s.have) line('Acaba em:', span(s.have / -hour * 3600));
      if (all && A.cities.length > 1) line('Em todas as cidades:', dot(all[0]));
      if (s.held) { line('Reservado para obra:', dot(s.held)); line('Livre:', dot(s.free)); }
      A.moves.forEach(function (m) {
        var n = m.cargo && m.cargo[k], here = m.ends && m.ends.indexOf(c.id), other = m.back ? [m.to, m.from] : [m.from, m.to];
        if (n && here >= 0) moved.push([(here ? 'Para ' + esc(other[1]) : 'De ' + esc(other[0])) + ':', (here ? '−' : '+') + dot(n) + (m.at ? ' · ' + when(m.at) : '')]);
      });
      if (moved.length) { line('Movimentos:', '', true); moved.slice(0, 5).forEach(function (m) { line('&nbsp;&nbsp;' + m[0], m[1]); }); if (moved.length > 5) line('&nbsp;&nbsp;mais ' + (moved.length - 5), ''); }
      else if (s.come) line('A caminho:', dot(s.come) + (s.at ? ' · ' + when(s.at) : ''));
    });
  }
  function shields() {
    isle().cities.forEach(function (c, i) {
      var title = document.getElementById('js_cityLocation' + i + 'TitleText'), t = target(c.id), f = friend(c.id);
      if (!title) return;
      if (title.previousElementSibling && title.previousElementSibling.dataset.xp) title.previousElementSibling.remove();
      if (!(f || (t && t.seen))) return;
      title.before(tag(document.createElement('i'), (f ? I.war : t.units.length ? I.war : I.clear).replace('<svg ', '<svg width="11" height="11" '), 'display:inline-block;vertical-align:-1px;margin-right:3px;color:' + (f ? '#2f5f8a' : t.units.length ? '#a3261a' : '#2d7a43')));
    });
  }
  var flags = {};
  function levels(tile, l, k) {                                                      // each number on the piece the map already draws
    var old = tile.querySelector('[data-lv]'), id = l ? k + ' ' + l.slice(2).join() : '';
    if (old && old.dataset.lv === id) return;
    if (old) old.remove();
    if (!l) return;
    var e = document.createElement('span'), good = tile.querySelector('.tradegood'), wonder = tile.querySelector('.wonder'), count = tile.querySelector('.cities');
    var css = 'position:absolute;z-index:1001;pointer-events:none;white-space:nowrap;font:bold 10px/10px Arial,sans-serif;color:#fff6dc;text-shadow:0 0 2px #2b1a05,0 1px 1px #2b1a05,0 0 3px #2b1a05;';
    function put(x, y, html) { return '<span style="' + css + 'left:' + x + 'px;top:' + y + 'px">' + html + '</span>'; }
    e.dataset.lv = id; e.style.cssText = 'position:absolute;inset:0;pointer-events:none';
    if (wonder && l[5]) e.innerHTML += put(wonder.offsetLeft + wonder.offsetWidth - 3, wonder.offsetTop + wonder.offsetHeight - 10, l[5]);
    if (good && l[4]) e.innerHTML += put(good.offsetLeft + good.offsetWidth - 5, good.offsetTop + good.offsetHeight - 9, l[4]);
    if (count && good && l[2]) {                                                     // the map draws no forest: a piece like the luxury good's, across the counter
      var w = good.offsetWidth, h = good.offsetHeight, x = good.offsetLeft > count.offsetLeft ? count.offsetLeft - w - 3 : count.offsetLeft + count.offsetWidth + 3, y = good.offsetTop;
      if (wonder && x < wonder.offsetLeft + wonder.offsetWidth && x + w > wonder.offsetLeft && y < wonder.offsetTop + wonder.offsetHeight) { x = count.offsetLeft; y = count.offsetTop - h - 2; }       // never over the monument
      e.innerHTML += res('wood').replace('<img ', '<img style="position:absolute;z-index:1000;left:' + x + 'px;top:' + y + 'px;width:' + w + 'px;height:' + h + 'px;object-fit:contain;pointer-events:none" ') + put(x + w - 5, y + h - 9, l[2]);
    }
    tile.appendChild(e);
  }
  function plant() {                                                                 // the map reuses its tiles while it is dragged
    document.querySelectorAll('[data-lv],[data-xp]').forEach(function (e) {          // an island that became sea takes nothing of ours with it
      if (/\boceanTile\b/.test(e.parentElement.className)) e.remove();
    });
    document.querySelectorAll('.islandTile').forEach(function (tile) {
      var at = /\[(\d+):(\d+)\]/.exec(tile.title || tile.dataset.was || ''), k = at ? at[1] + ':' + at[2] : '', f = tile.querySelector('[data-xp]');
      levels(tile, P.nolv ? null : W.land[k], k);
      if (!flags[k]) { if (f) f.remove(); return; }
      if (!f) tag(tile, '<img src="/cdn/all/both/world/fahne_gelb_l.png" width="22" height="40" alt="">', 'position:absolute;left:119px;top:4px;pointer-events:none;z-index:1');
    });
  }
  // -- the roofs: a style sheet of ours over the game's, with the same pictures repainted
  var painted = null, dressed = '';
  function picture(e) { var m = e && /url\("?([^")]+)/.exec(getComputedStyle(e).backgroundImage); return m ? m[1] : ''; }
  function roofs() {
    var R = window.__ikabotRoofs, list = [], look = '', mine_;
    if (!R || !A) return;
    if (!P.noroof && view === 'island') isle().cities.forEach(function (c, i) {
      var e = document.getElementById('cityLocation' + i), color = e && c.type === 'city' && !/\blevel0\b/.test(e.className) && dye(c.ownerName);
      if (color) list.push([i, color, /\banimated\b/.test(e.className) ? '_animated' : '']);
    });
    if (!P.noroof && view === 'city') {
      mine_ = A.cities.some(function (c) { return c.id === cityId(); });
      var color = dye((game().data || {}).ownerName || (mine_ ? A.name : ''));
      if (color) document.querySelectorAll('#locations>.building:not(.buildingGround)').forEach(function (e) { list.push([e.id, color, e.className + !!e.closest('.animated')]); });
    }
    look = list.join('|');
    if (look === dressed) return;
    dressed = look;
    if (!painted) { painted = document.createElement('style'); document.head.appendChild(painted); }
    var own = painted.sheet, jobs = [], set = function (where, image) { jobs.push(image.then(function (u) { return u ? where + '{background-image:url(' + u + ')!important}' : ''; }, function () { return ''; })); };
    if (view === 'city' && own) own.disabled = true;                                   // what the game itself shows there
    list.forEach(function (x) {
      if (view === 'island') {
        var at = '#cityLocation' + x[0], all = '/cdn/all/both/img/island/', n = x[2];
        set(at + ' .island_feature_img:not(.hover)', R.city(all + 'city_red' + n + '.png', all + 'city_blue' + n + '.png', x[1]));
        set(at + ' .hover', R.city(all + 'hover/city_red' + n + '_glow.png', all + 'hover/city_blue' + n + '_glow.png', x[1]));
      } else {
        var e = document.getElementById(x[0]), base = picture(e.querySelector('.buildingimg'));                // the glow on hover is only an outline
        if (base) set('#' + x[0] + ' .buildingimg', R.building(base, x[1]));
      }
    });
    if (own) own.disabled = false;
    Promise.all(jobs).then(function (rules) { if (dressed === look) painted.textContent = rules.join('\n'); });
  }
  function marks() {
    production(); roofs();
    if (view === 'island' && W) shields();
    if (view === 'worldmap_iso' && W && A && A.cities.length) { flags = {}; islands().forEach(function (i) { if (i.total >= 5e5) flags[i.k] = i; }); plant(); }
  }

  // -- hover: the cost of a building, the cities of an island
  var hushed = [];
  function hush(el) {                                                                // the game's own little label would sit on top of the card
    hushed.forEach(function (e) { if (!e.title && e.dataset.was) e.title = e.dataset.was; delete e.dataset.was; }); hushed = [];
    if (el) [el].concat([].slice.call(el.querySelectorAll('[title]'))).forEach(function (e) { if (e.title) { e.dataset.was = e.title; e.title = ''; hushed.push(e); } });
  }
  function showHint() {
    var slot = root.querySelector('.slot'); if (!slot) return;
    slot.innerHTML = hintHtml;
    var e = slot.firstChild; if (!e || !hintAt) return;
    var w = e.offsetWidth, h = e.offsetHeight;
    e.style.left = Math.min(hintAt.x + 18, innerWidth - w - 8) + 'px';
    e.style.top = Math.max(8, Math.min(hintAt.y - h / 2, innerHeight - h - 8)) + 'px';
  }
  function building(el) {
    var c = mine(), b = c && el && view === 'city' && cityId() === c.id && c.buildings[el.dataset.id], need = b && b[3];
    if (!need || !Object.keys(need).length) return '';
    return '<div class="card hint"><header><b>' + esc(b[0]) + ' ' + (b[2] + 1) + '</b><span>' + I.clock + span(b[4]) + '</span></header><section><ul class="res">' + K.filter(function (k) { return need[k]; }).map(function (k) {
      var gap = need[k] - stock(c, k).have; return '<li>' + res(k) + '<b>' + dot(need[k]) + '</b><small style="grid-column:auto" class="' + (gap > 0 ? 'bad' : 'good') + '">' + (gap > 0 ? 'faltam ' + dot(gap) : 'tem') + '</small></li>';
    }).join('') + '</ul></section></div>';
  }
  function place_(el) {                                                                // what the map's own tile says of an island
    var text = el ? el.title || el.dataset.was || '' : '', at = /\[(\d+):(\d+)\]/.exec(text), w = at && el.querySelector('.wonder'), g = game(), id = '';
    if (!at) return null;
    try { id = g.islands[el.mapX][el.mapY][0]; } catch (e) { /* the game changed: no button to enter */ }
    return {name: text.split('[')[0].trim(), x: +at[1], y: +at[2], wonder: w ? (/wonder(\d+)/.exec(w.className) || [])[1] : '', id: +id || 0};
  }
  function islandCard(p, pinned) {
    if (!p || !A || !A.cities.length || !W && !pinned) return '';
    if (!W) return pinned === 'panel' ? '<section class="sel"><div><b>' + esc(p.name) + '</b></div><small>Carregando…</small></section>' : '<div class="card pin isle"><header><b>' + esc(p.name) + ' <small>' + p.x + ':' + p.y + '</small></b><span></span>' + button('nopick', I.x, 'class="x" aria-label="Fechar"') + '</header><div class="body"><section class="soft">Carregando…</section></div></div>';
    var x = p.x, y = p.y, n = nearest(x, y), l = W.land[x + ':' + y], most = pinned ? 20 : 3;
    var list = W.targets.filter(function (t) { return t.x === x && t.y === y; }).sort(function (a, b) { return a.old - b.old || b.total - a.total; });
    var mates = W.friends.filter(function (f) { return f[1] === x && f[2] === y; }).map(function (f) { return f[3]; }).filter(function (v, i, all) { return all.indexOf(v) === i; });
    var body = (l ? '<section class="lv"><span>' + res('wood') + '<b>' + l[2] + '</b></span><span>' + res(K[l[3]]) + '<b>' + l[4] + '</b></span>' + (p.wonder ? '<span><img class="god" src="/cdn/all/both/world/w' + p.wonder + '.png" alt="Monumento"><b>' + l[5] + '</b></span>' : '') + '</section>' : '')
      + (mates.length ? '<section><div class="say blue">' + BLUE + '<span>' + esc(mates.slice(0, 3).join(', ')) + (mates.length > 3 ? ' +' + (mates.length - 3) : '') + '</span></div></section>' : '')
      + list.slice(0, most).map(function (t) {
        var html = '<div class="line"><span>' + esc(t.name) + ' <small class="soft">' + esc(t.owner) + '</small></span><span style="display:flex;align-items:center;gap:5px;flex:none">' + shield(t) + short(t.total) + '</span></div>'
          + (t.old ? '<small class="bad">leitura vencida · ' + seen(t.read) + '</small>' : state(t) ? '<small class="soft">' + state(t) + '</small>' : '') + five(t.res);
        return '<section' + (t.old ? ' class="past"' : '') + '>' + (pinned ? button('spy', html, 'class="row" data-id="' + t.id + '"') : html) + '</section>';
      }).join('')
      + (list.length > most ? '<section class="soft">mais ' + (list.length - most) + '</section>' : '');
    if (pinned === 'panel') return '<section class="sel"><div><b>' + esc(p.name) + '</b><span>' + x + ':' + y + '</span></div><small>' + esc(n.c.name) + ' · ' + (n.c.x === x && n.c.y === y ? 'aqui' : span(n.s)) + '</small></section>' + (body || '<section class="soft">Nada espionado aqui</section>') + (p.id ? '<section>' + button('enter', 'Entrar na ilha' + I.right, 'class="btn go" style="width:100%"') + '</section>' : '');
    return '<div class="card ' + (pinned ? 'pin' : 'hint') + ' isle"><header><b>' + esc(p.name) + ' <small>' + x + ':' + y + '</small></b><span>' + esc(n.c.name) + ' <b style="font-size:12.5px">' + (n.c.x === x && n.c.y === y ? 'aqui' : span(n.s)) + '</b></span>'
      + (pinned ? button('nopick', I.x, 'class="x" aria-label="Fechar"') : '') + '</header>'
      + (pinned ? '<div class="body">' + (body || '<section class="soft">Nada espionado aqui</section>') + '</div>' + (p.id ? '<div class="foot2">' + button('enter', 'Entrar na ilha' + I.right, 'class="btn go"') + '</div>' : '') : body) + '</div>';
  }
  function island(el) { return islandCard(place_(el)); }
  var over = null, waiting = 0;
  document.addEventListener('mouseover', function (e) {
    if (root.classList.contains('ph') || !(e.target instanceof Element)) return;
    var el = view === 'city' ? e.target.closest('#locations>[id^=position]') : view === 'worldmap_iso' ? e.target.closest('.islandTile') : null;
    if (el === over) return;
    over = el; clearTimeout(waiting); hintAt = {x: e.clientX, y: e.clientY};
    if (hintHtml) { hintHtml = ''; showHint(); }
    hush();
    if (el) rest();
  }, true);
  function rest() {                                                                    // only for who stops on it: passing by opens nothing
    clearTimeout(waiting);
    waiting = setTimeout(function () { if (!over) return; hintHtml = view === 'city' ? building(over) : island(over); if (hintHtml) hush(over); showHint(); }, 550);
  }
  document.addEventListener('mousemove', function (e) {
    if (!over) return;
    if (!hintHtml && hintAt && Math.abs(e.clientX - hintAt.x) + Math.abs(e.clientY - hintAt.y) > 4) rest(); else if (!hintHtml) return;
    hintAt = {x: e.clientX, y: e.clientY};
  }, {capture: true, passive: true});
  document.addEventListener('mousedown', function () { clearTimeout(waiting); over = null; if (hintHtml) { hintHtml = ''; showHint(); } }, true);

  // -- a finger has no hover: a touch on an island opens its card (the game marks it, and a second touch enters)
  document.addEventListener('click', function (e) {
    if (view !== 'worldmap_iso' || !root.classList.contains('ph') || !(e.target instanceof Element)) return;
    var p = place_(e.target.closest('.islandTile')); if (!p) return;
    picked = last = p; spied = win = ''; draw();
  }, true);

  // -- a city chosen in the island
  document.addEventListener('click', function (e) {
    var a = view === 'island' && e.target instanceof Element && e.target.closest('[id^=js_cityLocation] , [id^=cityLocation]');
    var n = a && /ityLocation(\d+)/.exec(a.id), c = n && isle().cities[+n[1]];
    if (!c || !(+c.id > 0) || !A) return;
    var id = String(c.id); ask = null;
    front = 'spy';
    last = id; if (root.classList.contains('ph')) win = '';
    spied = A.cities.some(function (m) { return m.id === id; }) && !root.classList.contains('ph') ? '' : id;
    draw();
  }, true);

  // -- size: a phone shows the game zoomed out, and the panel keeps the size of the screen
  function fit() {
    var v = window.visualViewport, small = Math.min(screen.width, screen.height) < 600 && matchMedia('(pointer: coarse)').matches || innerWidth < 600;
    if (root.classList.contains('ph') !== small) { root.classList.toggle('ph', small); draw(); }
    if (!small || !v) { root.style.cssText = ''; paint(); return; }
    var w = Math.min(innerWidth < innerHeight ? Math.min(screen.width, screen.height) : Math.max(screen.width, screen.height), 480), s = v.width / w;
    root.style.cssText = 'inset:auto;left:0;top:0;width:' + w + 'px;height:' + v.height / s + 'px;transform-origin:0 0;transform:translate(' + v.offsetLeft + 'px,' + v.offsetTop + 'px) scale(' + s + ')';
    paint();
  }
  if (window.visualViewport) ['resize', 'scroll'].forEach(function (n) { visualViewport.addEventListener(n, fit); });
  addEventListener('resize', function () { fit(); if (Object.keys(place).length) draw(); });

  C.bar = true;
  var tagOff = document.getElementById('ikabot-control-pill'); if (tagOff) tagOff.remove();
  A = stored('a'); draw(); fit(); marks();
  readAccount(); readWorld();
  setInterval(tick, 1000);
  setInterval(function () { if (!document.hidden) readAccount(); }, 60000);
  setInterval(function () { if (!document.hidden) readWorld(); }, 300000);
  setInterval(function () { if (view === 'worldmap_iso') plant(); else roofs(); }, 600);
})();
