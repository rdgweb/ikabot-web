"""N-411: the hub's colour themes.

Without a theme nothing here applies: the official look is what the templates and output.css say. A fixed colour in a
template is written as var(--b-f4ecda, #f4ecda) -- b background, t text, l line, s sidebar -- so it stays exactly that
colour, and a theme gives the variable another value. The values are computed from each palette below; nothing is
patched screen by screen. After writing new colours in a template: python manage.py build_themes --convert
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path

HUB = Path(__file__).resolve().parent.parent
OUTPUT_CSS, THEMES_CSS = HUB / "static/css/output.css", HUB / "static/css/themes.css"
EXTRA_CSS = [HUB / "static/css/ip-sharing.css", HUB / "static/worldintel/atlas.css"]


@dataclass(frozen=True)
class Theme:
    key: str
    label: str
    hue: float               # of the neutrals: paper, sand, lines, text
    tint: float              # how much of that hue they carry (OKLCH chroma)
    accent: tuple            # buttons, tabs, links: (lightness, chroma, hue)
    side: tuple              # the menu's background
    glow: tuple              # what is gold in the official menu and waves
    dark: bool = False


THEMES = [
    Theme("azul", "Azul", 245, .018, (.53, .13, 250), (.31, .065, 250), (.80, .12, 215)),
    Theme("verde", "Verde", 155, .018, (.50, .105, 155), (.31, .055, 155), (.82, .14, 140)),
    Theme("roxo", "Roxo", 300, .018, (.51, .15, 298), (.30, .085, 298), (.80, .12, 310)),
    Theme("grafite", "Grafite", 255, .006, (.44, .025, 255), (.27, .012, 255), (.80, .13, 75)),
    Theme("vinho", "Vinho", 25, .010, (.45, .125, 8), (.28, .075, 10), (.82, .09, 45)),
    Theme("tecno", "Tecno", 225, .026, (.56, .10, 215), (.17, .028, 225), (.84, .12, 200), dark=True),
]
BY_KEY = {t.key: t for t in THEMES}
CHOICES = [("", "Oficial")] + [(t.key, t.label) for t in THEMES]


# ---- colour ---------------------------------------------------------------------------------------------------------
def to_oklch(r: float, g: float, b: float) -> tuple[float, float, float]:
    def lin(v):
        v /= 255
        return v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4

    r, g, b = lin(r), lin(g), lin(b)
    lo = (.4122214708 * r + .5363325363 * g + .0514459929 * b) ** (1 / 3)
    m = (.2119034982 * r + .6806995451 * g + .1073969566 * b) ** (1 / 3)
    s = (.0883024619 * r + .2817188376 * g + .6299787005 * b) ** (1 / 3)
    a = 1.9779984951 * lo - 2.4285922050 * m + .4505937099 * s
    bb = .0259040371 * lo + .7827717662 * m - .8086757660 * s
    return (.2104542553 * lo + .7936177850 * m - .0040720468 * s, math.hypot(a, bb), math.degrees(math.atan2(bb, a)) % 360)


def css(lch, alpha=1.0) -> str:
    lightness, c, h = lch
    tail = "" if alpha >= 1 else f" / {round(alpha, 3):g}"
    return f"oklch({round(min(1, max(0, lightness)) * 100, 1):g}% {round(max(0, c), 3):g} {round(h, 1):g}{tail})"


def family(lch) -> str:
    """What a colour of the official look is for."""
    lightness, c, h = lch
    if c < .022 or (30 <= h <= 118 and c < (.055 if lightness > .8 else .066)):
        return "neutral"                    # paper, sand, brown lines and text
    if 222 <= h <= 262 and c < .15:
        return "sea"                        # the hub's blue
    return "gold" if 65 <= h <= 98 and lightness > .55 else "meaning"      # green, red, amber, purple... say something


def themed(role: str, lch, theme: Theme, brand: bool = False):
    """The colour a theme uses where the official look has `lch`; `brand`: it is the hub's own gold, not a warning or a coin."""
    lightness, c, h = lch
    kind = family(lch)
    if brand and role != "s":
        al, ac, ah = theme.accent
        if theme.dark:
            return {"b": theme.accent, "l": (.62, .10, ah)}.get(role, (.80, .11, ah))
        return (al + (.06 if lightness > .7 else 0), ac, ah)
    if role == "s":                                         # the menu: always dark
        if kind == "meaning":
            return lch
        if lightness < .45:
            return (max(.12, theme.side[0] + (lightness - .30) * .9), theme.side[1], theme.side[2])
        strong = kind == "gold" or c > .07
        return (theme.glow[0] + (lightness - .74) * .4, theme.glow[1], theme.glow[2]) if strong else (lightness, theme.tint, theme.hue)
    if not theme.dark:
        if kind == "neutral":
            return (lightness, theme.tint * (.35 if lightness > .985 else 1 if lightness > .8 else 1.2), theme.hue)
        if kind == "sea":
            if lightness > .8:
                return (lightness, min(c, .05), theme.accent[2])
            return (min(lightness, theme.accent[0] + (lightness - .60)), theme.accent[1], theme.accent[2])
        if kind == "gold" and lightness > .9:
            return (lightness, min(c, theme.tint * 1.6), theme.hue) if c < .07 else lch
        return lch
    # dark
    if role == "b":
        if kind == "neutral":
            if lightness < .5:
                return (max(.12, lightness * .8), theme.tint, theme.hue)
            return ((.165 + (lightness - .91) * .75) if lightness >= .91 else (.20 + (.91 - lightness) * .5), theme.tint, theme.hue)
        if lightness > .82:
            return (.275, min(.06, .02 + c * .7), theme.accent[2] if kind == "sea" else h)
        return (theme.accent[0], theme.accent[1], theme.accent[2]) if kind == "sea" else (min(lightness, .60), c, h)
    if role == "l":
        if kind == "neutral":
            return (.32 + max(0, .87 - lightness) * .45, theme.tint * 1.3, theme.hue)
        return (.50, min(c + .02, .11), theme.accent[2] if kind == "sea" else h)
    if kind == "neutral":                                   # text
        return (lightness, min(c, .02), theme.hue) if lightness > .85 else (min(.95, 1.06 - lightness * .5), theme.tint * .7, theme.hue)
    return (max(lightness, .80), min(max(c, .08), .14), theme.accent[2] if kind == "sea" else h)


# ---- fixed colours in templates ---------------------------------------------------------------------------------------
HEX = r"#(?:[0-9a-fA-F]{8}|[0-9a-fA-F]{6}|[0-9a-fA-F]{3,4})(?![0-9a-zA-Z_-])"
RGB = r"rgba?\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}\s*(?:,\s*[\d.]+\s*)?\)"
COLOR = re.compile(f"{HEX}|{RGB}|\\bwhite\\b")
TAGS = re.compile(r"\{%.*?%\}|\{\{.*?\}\}|\{#.*?#\}", re.S)
ROLES = ((re.compile(r"^(color|fill|stroke|caret-color|accent-color|--c|--tone|--gm-c|--ih-c|--rn-c|--blue)$"), "t"),
         (re.compile(r"^(background(-color|-image)?|--gm-soft|--rn-soft|--mk-sand2)$"), "b"),
         (re.compile(r"^(border(-(top|right|bottom|left|inline|block)(-\w+)?|-color)?|outline(-color)?|--mk-line2?)$"), "l"))
SOLID = re.compile(r"var\(--ik-(sea|sea-dark|good|bad|warn|gold|gold-dark)(,\s*#\w+)?\)")      # as a background: white text may sit on it
SIDEBAR_FILES = ("components/sidebar.html", "components/sidebar_link.html")


def parse(text: str):
    """(oklch, alpha, name) of a written colour."""
    text = text.lower()
    if text == "white":
        text = "#ffffff"
    if text.startswith("#"):
        text = text if len(text) > 5 else "#" + "".join(ch * 2 for ch in text[1:])
        alpha = int(text[7:], 16) / 255 if len(text) == 9 else 1.0
        return to_oklch(*(int(text[i:i + 2], 16) for i in (1, 3, 5))), alpha, text[1:7] + ("" if alpha >= 1 else f"-{round(alpha * 1000)}")
    nums = [float(n) for n in re.findall(r"[\d.]+", text)]
    alpha = nums[3] if len(nums) > 3 else 1.0
    name = "".join(f"{int(n):02x}" for n in nums[:3])
    return to_oklch(*nums[:3]), alpha, name + ("" if alpha >= 1 else f"-{round(alpha * 1000)}")


def role_of(prop: str) -> str | None:
    return next((role for pattern, role in ROLES if pattern.match(prop)), None)


def convert(source: str, *, sidebar: bool = False) -> str:
    """Every fixed colour in a style declaration becomes a variable that falls back to itself."""
    masked = re.sub(r"[^\n]*theme:keep", lambda m: " " * len(m[0]), source)      # a line marked so keeps its colours (the map's sea, the resources)
    masked = TAGS.sub(lambda m: " " * len(m[0]), masked)
    masked = re.sub(r"/\*.*?\*/", lambda m: " " * len(m[0]), masked, flags=re.S)
    out, end = [], 0
    for m in COLOR.finditer(masked):
        before = masked[max(0, m.start() - 400):m.start()]
        cut = max(before.rfind(ch) for ch in ";{}\"'<>`")
        decl = re.match(r"\s*([-\w]+)\s*:(.*)$", before[cut + 1:], re.S)
        if not decl or "url(" in decl[2] or re.search(r"var\(--[^()]*,\s*$", decl[2]):
            continue
        role = role_of(decl[1])
        if role is None or (role == "t" and m[0].lower() in ("white", "#fff", "#ffffff")):     # white text sits on a solid
            continue
        if re.search(r"mask|filter", decl[1]) or (m[0] == "white" and role != "b"):
            continue
        name = parse(m[0])[2]
        out += [source[end:m.start()], f"var(--{'s' if sidebar else role}-{name}, {m[0]})"]
        end = m.end()
    return solid("".join(out + [source[end:]]))


def solid(source: str) -> str:
    """var(--ik-sea) as a background becomes a variable of its own: a dark theme needs one blue for text and another for buttons."""
    def background(m):
        return m[1] + SOLID.sub(lambda v: f"var(--on-{v[1]}, var(--ik-{v[1]}{v[2] or ''}))", m[2]) if "--on-" not in m[2] else m[0]

    return re.sub(r"((?<![-\w])background(?:-color|-image)?\s*:)([^;{}\"'<>`]*)", background, source)


def sources() -> list[Path]:
    skip = ("email", "website", "node_modules", "docs/", "venv", "offline")
    files = [p for p in HUB.glob("**/templates/**/*.html")] + [p for p in (HUB / "static/js").glob("*.js")] + EXTRA_CSS
    return sorted(p for p in files if not any(s in p.relative_to(HUB).as_posix() for s in skip))


# ---- the stylesheet ---------------------------------------------------------------------------------------------------
NAMED = re.compile(r"var\(--([btls])-([0-9a-f]{6})(?:-(\d+))?,")


def _rules(text: str):
    """(at-rules around, selector, body) of a stylesheet."""
    stack, i, start = [], 0, 0
    while i < len(text):
        ch = text[i]
        if ch in "{};":
            head = text[start:i].strip()
            if ch == "{":
                if head.startswith("@"):
                    stack.append(head)
                else:
                    depth, j = 1, i + 1
                    while depth:
                        depth += {"{": 1, "}": -1}.get(text[j], 0)
                        j += 1
                    yield list(stack), head, text[i + 1:j - 1]
                    i = j - 1
            elif ch == "}":
                stack.pop()
            start = i + 1
        i += 1


def _output_overrides(used: set) -> str:
    """The colours of the precompiled output.css, in the same layers and with the same weight."""
    text = re.sub(r"/\*.*?\*/", "", OUTPUT_CSS.read_text(encoding="utf-8"), flags=re.S)
    out = []
    for around, selector, body in _rules(text):
        if any(a.startswith(("@keyframes", "@property", "@layer theme", "@font-face")) for a in around) or ":root" in selector:
            continue
        flat = re.sub(r"[^{};]*\{[^{}]*\}", "", body)                      # nested @media/&:hover: read apart below
        parts = [("", flat)] + [(m[1], m[2]) for m in re.finditer(r"([^{};]+)\{([^{}]*)\}", body)]
        for inner, decls in parts:
            side = "sidebar" in selector
            kept = []
            for d in decls.split(";"):
                prop, _, value = d.partition(":")
                role = role_of(prop.strip())
                if role is None:
                    continue
                value = re.sub(r"var\(--color-white\)", "#fff" if role == "b" else "var(--color-white)", value)
                if role == "b":                                    # a strong Tailwind colour as a background keeps its own tone
                    value = re.sub(r"var\(--color-([a-z]+-[5-9]00)\)", r"var(--on-\1,var(--color-\1))", value)
                new = convert(f"{prop.strip()}:{value}", sidebar=side)
                if new != f"{prop.strip()}:{d.partition(':')[2]}":
                    kept.append(new)
            if not kept:
                continue
            used.update(m.groups() for m in NAMED.finditer(";".join(kept)))
            heads = ",".join(f":where(html.ik-themed) {s.strip()}" for s in re.split(r",(?![^(]*\))", selector))
            rule = f"{heads}{{{';'.join(kept)}}}" if not inner else (
                f"{inner.strip()}{{{heads}{{{';'.join(kept)}}}}}" if inner.strip().startswith("@") else
                f"{heads}{{{inner.strip()}{{{';'.join(kept)}}}}}")
            for a in reversed(around):
                rule = f"{a}{{{rule}}}"
            out.append(rule)
    return "\n".join(out)


BRAND_GOLD = {"c99c4e", "a67c2e", "e0b56a", "b88a3e", "c4b28a", "b4863a", "b7893a", "b8976a", "c9a25a", "8a6420"}
BASE = {"sand": ("b", "efe4d1"), "sand-light": ("b", "f7f1e5"), "paper": ("b", "fffdf7"), "ink": ("t", "2d2a24"),
        "muted": ("t", "6f6b63"), "line": ("l", "dbc9a7"), "good": ("t", "5f8c4e"), "warn": ("t", "aa7a1c"), "bad": ("t", "bb5143"),
        "gm-gold": ("t", "a67c00"), "gm-positive": ("t", "2d7a2d"), "gm-negative": ("t", "c0392b"), "gm-warning": ("t", "c07030")}


def _palette(theme: Theme, used: set) -> str:
    def value(role, name, alpha=None):
        lch = to_oklch(*(int(name[i:i + 2], 16) for i in (0, 2, 4)))
        a = int(alpha) / 1000 if alpha else 1.0
        if a < 1 and family(lch) == "neutral" and lch[0] < .5 and role != "t":
            return css((0, 0, 0) if theme.dark else (lch[0], theme.tint, theme.hue), min(1, a * (1.8 if theme.dark else 1)))   # shade
        return css(themed(role, lch, theme, name in BRAND_GOLD), a)

    names = [f"--ik-{k}:{value(*v)}" for k, v in BASE.items()]
    al, ac, ah = theme.accent
    names += [f"--on-{k}:{css(v)}" for k, v in {
        "sea": theme.accent, "sea-dark": (al - .07, ac, ah), "good": (.52, .10, 140), "bad": (.54, .15, 28), "warn": (.56, .11, 75),
        "gold": (al + .04, ac, ah), "gold-dark": (al, ac, ah)}.items()] if theme.dark else [
        f"--on-{k}:var(--ik-{k})" for k in ("sea", "sea-dark", "good", "bad", "warn", "gold", "gold-dark")]
    names += [f"--ik-sea:{css((.72, .11, ah) if theme.dark else theme.accent)}", f"--ik-sea-dark:{css((.62, .10, ah) if theme.dark else (al - .07, ac, ah))}",
              f"--ik-accent:{css(theme.accent)}",
              f"--ik-gold:{css(theme.glow if theme.dark else (al + .12, ac, ah))}", f"--ik-gold-dark:{css((.76, .1, theme.glow[2]) if theme.dark else (al, ac, ah))}"]
    names += [f"--{r}-{n}{'-' + a if a else ''}:{value(r, n, a)}" for r, n, a in sorted(used, key=lambda u: tuple(x or "" for x in u))]
    if theme.dark:                                          # Tailwind's scales: 50-200 are backgrounds, 600-900 text
        for m in re.finditer(r"--color-([a-z]+)-(\d+):oklch\(([\d.]+)% ([\d.]+) ([\d.]+)\)", OUTPUT_CSS.read_text(encoding="utf-8")):
            step, c, h = int(m[2]), float(m[4]), float(m[5])
            grey = m[1] in ("gray", "stone", "slate")
            if step >= 500:
                names.append(f"--on-{m[1]}-{step}:{css((min(.56, float(m[3]) / 100), c, h))}")
            lightness = .24 if step <= 100 else .34 if step == 200 else .45 if step == 300 else .72 if step <= 500 else .82
            names.append(f"--color-{m[1]}-{step}:{css((lightness, theme.tint if grey else min(.05 if step <= 100 else .13, max(c, .04)), theme.hue if grey else h))}")
    return f"html.ik-theme-{theme.key}{{color-scheme:{'dark' if theme.dark else 'light'};{';'.join(names)}}}"


def stylesheet() -> str:
    used: set = set()
    for path in sources():
        used.update(m.groups() for m in NAMED.finditer(path.read_text(encoding="utf-8")))
    overrides = _output_overrides(used)
    gold = to_oklch(0xc9, 0x9c, 0x4e)[2]
    out = ["/* N-411: generated by python manage.py build_themes -- do not edit; the palettes are in core/themes.py */", overrides]
    for theme in THEMES:
        out.append(_palette(theme, used))
        turn = round(theme.glow[2] - gold) % 360
        out.append(f"html.ik-theme-{theme.key} .ik-waves img{{filter:hue-rotate({turn}deg){' saturate(.8) opacity(.55)' if theme.dark else ''}}}")
    return "\n".join(out) + "\n"


def previews() -> list[dict]:
    """The choices of Minha conta: each one drawn as a small page."""
    rows = [{"key": "", "label": "Oficial", "side": "#3a3225", "page": "#efe4d1", "paper": "#fffdf7", "line": "#dbc9a7",
             "accent": "#4f86b9", "glow": "#c99c4e", "ink": "#2d2a24"}]
    for t in THEMES:
        def at(role, colour, theme=t):
            return css(themed(role, parse(colour)[0], theme))

        rows.append({"key": t.key, "label": t.label, "side": css(t.side), "page": at("b", "#efe4d1"), "paper": at("b", "#fffdf7"),
                     "line": at("l", "#dbc9a7"), "accent": css(t.accent), "glow": css(t.glow), "ink": at("t", "#2d2a24")})
    return rows
