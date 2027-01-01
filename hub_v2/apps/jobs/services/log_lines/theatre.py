"""Cineteatro (37)."""

from __future__ import annotations

from django.utils.html import format_html

from .engine import b, line, many, time


def _name(c, text) -> str:
    return c.city(text) or ("" if text.isdigit() else text)


def _at(c, text) -> str:
    return f" em {_name(c, text)}" if _name(c, text) else ""


@line(r"(.+?): (.+?) coletada \(video de ([\d.]+)s\)", icon="bi-gift")
def _taken(m, c):
    return {"text": format_html("Recompensa recebida: {}", b(m[2])), "note": f"vídeo de {time(float(m[3]))}", "tone": "good"}


@line(r"(.+?): (.+?) nao foi concedida pelo jogo", icon="bi-x-circle")
def _refused(m, c):
    return {"text": format_html("O jogo não deu {}", b(m[2])), "note": "tenta na próxima vez"}


@line(r"Cineteatro (.+?): coletadas=(\d+) \| recusadas=(\d+) \| proximo_em=(\d+)s", icon="bi-film")
def _done(m, c):
    got = many(m[2], "recompensa recebida", "recompensas recebidas") if m[2] != "0" else "nenhuma recompensa agora"
    return {"text": format_html("Cineteatro{}: {}", _at(c, m[1]), b(got)), "note": " · ".join(filter(None, (many(m[3], "recusada", "recusadas") if m[3] != "0" else "", f"a próxima em {time(m[4])}")))}


@line(r"(.+?): a tela do cineteatro nao abriu .*?proximo_em=(\d+)s", icon="bi-film")
def _closed(m, c):
    return {"text": f"O cineteatro não abriu{_at(c, m[1])}", "note": f"tenta em {time(m[2])}"}


@line(r"Nenhuma cidade para abrir|Nenhuma recompensa marcada", icon="bi-gear")
def _setup(m, c):
    return {"text": "Falta escolher a cidade" if "cidade" in m[0] else "Nenhuma recompensa escolhida", "note": "edite o job"}


@line(r"Cineteatro falhou: .*nova tentativa em (\d+)s", icon="bi-x-circle")
def _failed(m, c):
    return {"text": "O cineteatro falhou agora", "note": f"tenta em {time(m[1])}"}
