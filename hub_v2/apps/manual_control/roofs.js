// The colour of the roofs, and only of them (N-479). Nothing here reads or changes the game: it repaints, in this browser,
// the pictures the game already sent.
window.__ikabotRoofs = (function () {
  'use strict';
  // Roofs the red alone does not tell, drawn over the game's own pictures: `add` is roof even when it is orange, brown or
  // pale; `cut` is red but no roof (doors, targets, a carpet); `only` leaves the rest of the picture as it is.
  var SHAPES = {
    townhall: {add: [[14, 66, 62, 33, 72, 34, 62, 50, 34, 70], [48, 68, 68, 54, 90, 60, 70, 72, 58, 72], [63, 84, 96, 64, 110, 72, 78, 90]]},
    temple: {add: [[58, 57, 60, 50, 100, 33, 108, 36, 74, 55]]},
    warehouse: {add: [[34, 65, 62, 49, 67, 52, 50, 64], [44, 62, 58, 62, 64, 71, 78, 59, 84, 59, 91, 66, 68, 81], [60, 51, 82, 37, 100, 40, 98, 45, 70, 54]], pale: 1},
    safehouse: {add: [[48, 73, 52, 66, 84, 55, 90, 57, 66, 70], [100, 74, 108, 74, 119, 84, 112, 90, 102, 86]]},
    architect: {add: [[42, 54, 42, 49, 76, 32, 112, 52, 112, 55]]},
    barracks: {add: [[28, 66, 60, 44, 76, 40, 78, 44, 60, 54, 40, 66]], cut: [[98, 62, 132, 62, 132, 94, 98, 94]]},
    palace: {cut: [[34, 66, 45, 66, 45, 88, 34, 88], [69, 82, 80, 82, 80, 105, 69, 105]]},
    palacecolony: {add: [[62, 28, 80, 18, 104, 32, 104, 44, 70, 34]], cut: [[50, 58, 62, 58, 62, 82, 50, 82], [91, 78, 101, 78, 101, 103, 91, 103]]},
    museum: {cut: [[50, 57, 76, 64, 76, 86, 50, 80], [84, 80, 120, 80, 120, 100, 84, 100]]},
    piratefortress: {only: 1, add: [[153, 59, 170, 39, 176, 44, 174, 56, 190, 66, 206, 60, 212, 54, 238, 68, 222, 71, 206, 85], [143, 113, 150, 111, 195, 132, 192, 141], [102, 124, 112, 115, 122, 121, 118, 129]]},
    shrineofolympus: {add: [[74, 23, 78, 17, 102, 13, 100, 20]], cut: [[0, 50, 172, 50, 172, 140, 0, 140]]},
    dockyard: {wide: 347, add: [[72, 76, 72, 73, 168, 17, 179, 20, 158, 33, 84, 77], [219, 69, 236, 59, 249, 60, 232, 70], [238, 77, 258, 67, 263, 67, 269, 78, 250, 86]]},
    vineyard: {add: [[34, 69, 66, 52, 71, 56, 50, 71]], cut: [[82, 84, 114, 84, 114, 102, 82, 102]]},
    alchemist: {add: [[69, 30, 73, 22, 82, 20, 94, 28, 92, 36]]},
    dump: {add: [[30, 69, 40, 60, 52, 66, 50, 73]]}
  };
  var NAMES = {alchemiststower: 'alchemist', architectsoffice: 'architect', governorsresidence: 'palacecolony', winepress: 'vineyard', depot: 'dump'};
  var NEVER = /^(baustelle|flag|ambrosia|kino|registration|besatzer|piratenschiff|water)/;                  // building sites and the flags of empty plots: their colour says something
  function base(url) { var n = url.split('?')[0].split('/').pop().replace(/\.png$/, '').toLowerCase().replace(/_(animated|mit_\w+|small|[lr])(?=_|$)/g, ''); return NAMES[n] || n; }
  function inside(list, x, y, s) {
    if (!list) return false;
    x *= s; y *= s;
    return list.some(function (p) {
      for (var i = 0, j = p.length - 2, hit = false; i < p.length; j = i, i += 2)
        if (p[i + 1] > y !== p[j + 1] > y && x < (p[j] - p[i]) * (y - p[i + 1]) / (p[j + 1] - p[i + 1]) + p[i]) hit = !hit;
      return hit;
    });
  }

  // how much of each pixel is roof, 0 to 1
  function mask(d, w, h, shape) {
    var n = w * h, sure = new Uint8Array(n), may = new Uint8Array(n), out = new Float32Array(n), i, k, x, y, s = shape || {}, big = s.wide ? s.wide / w : 1;
    for (i = 0; i < n; i++) {
      k = i * 4; if (d[k + 3] < 8) continue;
      var r = d[k], g = d[k + 1], b = d[k + 2], top = Math.max(r, g, b), low = Math.min(r, g, b), sat = top ? (top - low) / top : 0;
      if (r !== top || top === low) continue;
      var hue = 60 * (g - b) / (top - low); x = i % w; y = (i - x) / w;
      if (inside(s.cut, x, y, big)) continue;
      if (inside(s.add, x, y, big) && top > 75 && (hue < 36 && sat > .24 || s.pale && hue < 62 && top > 130 && sat > .12)) { out[i] = 1; continue; }
      if (s.only) continue;
      if (hue > -20 && hue < 16 && sat > .5 && top > 70) sure[i] = 1;
      else if (hue > -25 && hue < 38 && sat > .16 && top > 38) may[i] = 1;
    }
    function around(size) {
      var c = 0;
      for (var b2 = Math.max(0, y - size); b2 <= Math.min(h - 1, y + size); b2++) for (var a = Math.max(0, x - size); a <= Math.min(w - 1, x + size); a++) c += sure[b2 * w + a];
      return c;
    }
    for (i = 0; i < n; i++) {
      if (out[i] || !(sure[i] || may[i])) continue;
      x = i % w; y = (i - x) / w;
      out[i] = sure[i] ? (around(2) >= 5 ? 1 : 0) : Math.min(1, Math.max(0, (around(3) - 13) / 8));          // a paler tile is roof when the roof is all around it
    }
    return out;
  }
  // what differs between the game's own red and blue pictures of the same city
  function apart(a, b) {
    var out = new Float32Array(a.length / 4);
    for (var k = 0; k < a.length; k += 4) out[k / 4] = a[k + 3] < 8 ? 0 : Math.min(1, Math.max(0, (Math.abs(a[k] - b[k]) + Math.abs(a[k + 1] - b[k + 1]) + Math.abs(a[k + 2] - b[k + 2]) - 18) / 40));
    return out;
  }
  function wash(d, m, color) {
    var c = [1, 3, 5].map(function (i) { return parseInt(color.slice(i, i + 2), 16); });
    for (var i = 0; i < m.length; i++) {
      if (!m[i]) continue;
      var k = i * 4, top = Math.max(d[k], d[k + 1], d[k + 2]), low = Math.min(d[k], d[k + 1], d[k + 2]), shine = Math.max(0, low - 60) * .55;
      for (var j = 0; j < 3; j++) d[k + j] = d[k + j] * (1 - m[i]) + (c[j] * top / 208 + shine) * m[i];
    }
  }

  var made = {}, loads = {};
  function load(url) {
    return loads[url] = loads[url] || new Promise(function (done, fail) { var i = new Image(); i.onload = function () { done(i); }; i.onerror = fail; i.src = url; });
  }
  function sheet(img) {
    var c = document.createElement('canvas'); c.width = img.naturalWidth; c.height = img.naturalHeight;
    var x = c.getContext('2d', {willReadFrequently: true}); x.drawImage(img, 0, 0);
    return {c: c, x: x, px: x.getImageData(0, 0, c.width, c.height)};
  }
  function finish(s) { s.x.putImageData(s.px, 0, 0); return new Promise(function (done) { s.c.toBlob(function (b) { done(URL.createObjectURL(b)); }); }); }
  function building(url, color) {
    var key = url + color, name = base(url);
    if (NEVER.test(name)) return Promise.resolve('');
    return made[key] = made[key] || load(url).then(function (img) {
      var s = sheet(img); wash(s.px.data, mask(s.px.data, s.c.width, s.c.height, SHAPES[name]), color); return finish(s);
    });
  }
  function city(red, blue, color) {
    var key = red + color;
    return made[key] = made[key] || Promise.all([load(red), load(blue)]).then(function (two) {
      var s = sheet(two[0]), other = sheet(two[1]); if (s.px.data.length !== other.px.data.length) throw new Error('sheets');
      wash(s.px.data, apart(s.px.data, other.px.data), color); return finish(s);
    });
  }
  return {building: building, city: city};
})();
