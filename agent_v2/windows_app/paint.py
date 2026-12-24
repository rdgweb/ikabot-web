"""Draws the window in the hub's own look: dark top with the brand, cream page, cards. Everything is drawn at the
screen's real scale, so it stays sharp at 125 % or 200 %."""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ART = Path(__file__).resolve().parent / "art"
FONTS = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
FACES = {"regular": "segoeui.ttf", "semibold": "seguisb.ttf", "bold": "segoeuib.ttf", "mono": "consola.ttf"}

TOP, TOP_END = "#2b2720", "#3b352b"
PAGE, PAGE_END = "#efe4cf", "#f8f2e7"
CARD, LINE, INK, MUTED, GOLD = "#fffdf7", "#dcc9a5", "#2d2a24", "#77705f", "#c99c4e"
BLUE, BLUE_OVER, RED, GREEN, AMBER, DARK = "#4f86bb", "#3f76ab", "#b3402f", "#2d7a2d", "#c9922e", "#1d1b17"
SOFT = {GREEN: "#e0ebdc", RED: "#f6dfda", AMBER: "#f7ead0", BLUE: "#e2ebf3", MUTED: "#ece7db"}
SMOOTH = 4


def rgb(color: str) -> tuple[int, int, int]:
    return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))


@lru_cache(maxsize=64)
def face(kind: str, size: int):
    for name in (FACES[kind], FACES["regular"], "arial.ttf"):
        try:
            return ImageFont.truetype(str(FONTS / name), size)
        except OSError:
            continue
    return ImageFont.load_default(size)


@lru_cache(maxsize=64)
def art(name: str, height: int):
    image = Image.open(ART / f"{name}.png").convert("RGBA")
    return image.resize((max(1, round(image.width * height / image.height)), height), Image.LANCZOS)


def fade(size: tuple[int, int], first: str, last: str) -> Image.Image:
    column = Image.new("RGB", (1, size[1]))
    a, b = rgb(first), rgb(last)
    for y in range(size[1]):
        part = y / max(1, size[1] - 1)
        column.putpixel((0, y), tuple(round(a[i] + (b[i] - a[i]) * part) for i in range(3)))
    return column.resize(size)


class Sheet:
    """Positions and sizes in the design's own units; ``scale`` turns them into real pixels."""

    def __init__(self, width: int, height: int, scale: float):
        self.scale, self.width, self.height = scale, width, height
        self.image = fade((self.px(width), self.px(height)), PAGE, PAGE_END)
        self.draw = ImageDraw.Draw(self.image)

    def px(self, value: float) -> int:
        return round(value * self.scale)

    def box(self, x, y, w, h, fill=CARD, line=None, radius=14, thick=1.0) -> None:
        """A rounded rectangle with smooth corners."""
        left, top, wide, high = self.px(x), self.px(y), self.px(w), self.px(h)
        shape = Image.new("L", (wide * SMOOTH, high * SMOOTH))
        pen = ImageDraw.Draw(shape)
        curve = round(radius * self.scale * SMOOTH)
        if line:
            pen.rounded_rectangle((0, 0, wide * SMOOTH - 1, high * SMOOTH - 1), curve, fill=255)
            self.image.paste(rgb(line), (left, top), shape.resize((wide, high), Image.LANCZOS))
            inner = max(1, round(thick * self.scale * SMOOTH))
            shape.paste(0, (0, 0, *shape.size))
            pen.rounded_rectangle((inner, inner, wide * SMOOTH - 1 - inner, high * SMOOTH - 1 - inner), max(0, curve - inner), fill=255)
        else:
            pen.rounded_rectangle((0, 0, wide * SMOOTH - 1, high * SMOOTH - 1), curve, fill=255)
        self.image.paste(rgb(fill), (left, top), shape.resize((wide, high), Image.LANCZOS))

    def text(self, x, y, value, kind="regular", size=13.0, color=INK, anchor="lm", limit=None) -> float:
        """Writes one line (cut with "…" when it passes ``limit``); returns its width."""
        font = face(kind, max(8, round(size * self.scale)))
        if limit:
            while len(value) > 1 and font.getlength(value) > limit * self.scale:
                value = value.rstrip("…")[:-1].rstrip() + "…"
        self.draw.text((self.px(x), self.px(y)), value, font=font, fill=rgb(color), anchor=anchor)
        return font.getlength(value) / self.scale

    def length(self, value, kind="regular", size=13.0) -> float:
        return face(kind, max(8, round(size * self.scale))).getlength(value) / self.scale

    def paragraph(self, x, y, value, width, size=13.0, color=MUTED, kind="regular", leading=1.45) -> float:
        line = ""
        for word in value.split():
            trial = f"{line} {word}".strip()
            if line and self.length(trial, kind, size) > width:
                self.text(x, y, line, kind, size, color)
                y, line = y + size * leading, word
            else:
                line = trial
        self.text(x, y, line, kind, size, color)
        return y + size * leading

    def icon(self, x, y, name, size, color=INK) -> None:
        """Centered on x, y."""
        mask = art(name, self.px(size)).getchannel("A")
        self.image.paste(rgb(color), (self.px(x) - mask.width // 2, self.px(y) - mask.height // 2), mask)

    def logo(self, x, y, height) -> None:
        image = art("logo", self.px(height))
        self.image.paste(image, (self.px(x), self.px(y) - image.height // 2), image)

    def top(self, height, version) -> None:
        """The dark strip with the brand and the golden waves of the hub."""
        wide, high = self.px(self.width), self.px(height)
        strip = fade((wide, high), TOP, TOP_END)
        waves = Image.new("L", (wide * 2, high * 2))
        pen = ImageDraw.Draw(waves)
        for start, bend, end, strength in ((1.02, .62, -.08, 120), (1.16, .8, .1, 70), (1.3, .98, .3, 45), (1.44, 1.12, .52, 30)):
            points = []
            for step in range(61):
                t = step / 60
                points.append(((.46 + .56 * t) * wide * 2, ((1 - t) ** 2 * start + 2 * t * (1 - t) * bend + t * t * end) * high * 2))
            pen.line(points, fill=strength, width=max(2, round(2.2 * self.scale)), joint="curve")
        strip.paste(rgb(GOLD), (0, 0), waves.resize((wide, high), Image.LANCZOS))
        self.image.paste(strip, (0, 0))
        self.draw.rectangle((0, high - max(1, self.px(2)), wide, high), fill=rgb(GOLD))
        self.logo(24, height / 2 - 7, 34)
        self.text(28, height / 2 + 18, f"Agente  ·  v{version}", size=11.5, color="#b9ab8e")

    def turning(self, x, y, size, angle, color=GOLD) -> None:
        """The waiting circle, at this angle."""
        side = self.px(size) * SMOOTH
        shape = Image.new("L", (side, side))
        ImageDraw.Draw(shape).arc((SMOOTH, SMOOTH, side - SMOOTH, side - SMOOTH), angle, angle + 270, fill=255, width=round(3.2 * self.scale * SMOOTH))
        shape = shape.resize((side // SMOOTH, side // SMOOTH), Image.LANCZOS)
        self.image.paste(rgb(color), (self.px(x) - shape.width // 2, self.px(y) - shape.height // 2), shape)
