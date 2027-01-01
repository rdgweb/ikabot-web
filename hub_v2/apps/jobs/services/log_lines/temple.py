"""Ajustar Sacerdotes (35) and Ativar Milagre (11)."""

from __future__ import annotations

import re

from django.utils.html import format_html

from .engine import b, line, num, pct

TEMPLE = "game/buildings/temple.png"
PRIESTS = ("Cidade", "Sacerdotes", "Máximo", "Conversão", "Parte na ilha", "Maravilha")
WONDERS = ("Maravilha", "Nível", "Fé", "Cidades na ilha")


def wonder(name) -> str:
    return re.sub(r" \(N[ií]vel \d+/\d+\)", "", name).strip("? ")


@line(r"Templo: (.+?) \| sacerdotes (\S+) -> (\S+) \(max (\S+)\) \| conversao (\S+)% \| ilha (\S+)% \| milagre (.+?) \((\w+|\?)\)$", image=TEMPLE)
def _priests(m, c):
    count = num(m[3]) if m[2] == m[3] else f"{num(m[2])} → {num(m[3])}"
    return {"text": "Sacerdotes de cada templo", "columns": PRIESTS, "part": ("priests", m[1], {
        "Sacerdotes": count, "Máximo": num(m[4]), "Conversão": pct(m[5]), "Parte na ilha": pct(m[6]), "Maravilha": wonder(m[7])})}


@line(r"Milagre da ilha (\d+): (.+?) nivel (\d+)( \(maximo\))? \| fe ([\d.]+)% \| (\d+) cidades", image=TEMPLE)
def _wonder(m, c):
    return {"text": "Maravilha de cada ilha", "columns": WONDERS, "part": ("wonders", m[1], {"Maravilha": wonder(m[2]), "Nível": f"{m[3]}, máximo" if m[4] else m[3], "Fé": pct(m[5]), "Cidades na ilha": m[6]})}


@line(r"Falha no templo de (.+?):", image=TEMPLE)
def _failed(m, c):
    return {"text": format_html("O templo de {} não foi ajustado", b(m[1])), "note": "tenta na próxima vez"}


@line(r"Nao foi possivel (?:ler o milagre|gravar templos|persistir estado do milagre)", icon="bi-cloud-slash")
def _unread(m, c):
    return {"text": "A maravilha da ilha não foi lida" if "ler" in m[0] else "A leitura não foi guardada", "note": "tenta na próxima vez"}


@line(r"Nenhuma cidade com templo|Cidade (.+?) nao possui templo", image=TEMPLE)
def _none(m, c):
    return "Nenhuma cidade tem templo" if not m[1] else format_html("{} não tem templo", c.city(m[1]) or ("A cidade" if m[1].isdigit() else m[1]))


# --- the miracle ----------------------------------------------------------------------------------

@line(r"Milagre: (.+?) \| ilha=(.+?) \| templo=(\d+) \| wonder=(.+?) \| estado=(\w+|\?)", image=TEMPLE)
def _state(m, c):
    state = {"enabled": "pronto para usar", "disabled": "não pode ser usado agora", "hidden": "não pode ser usado agora"}.get(m[5], "")
    return {"text": format_html("{} em {}", b(wonder(m[4])), m[1]), "note": " · ".join(filter(None, (state, f"ilha {m[2]}", f"templo {m[3]}")))}


@line(r"Milagre ativado: (.+?) \| efeito=(.+)", icon="bi-stars")
def _activated(m, c):
    return {"text": format_html("{} ativado", b(wonder(m[1]))), "note": m[2].rstrip(".?"), "tone": "good"}


@line(r"Milagre indisponivel: (.+)", icon="bi-stars")
def _unavailable(m, c):
    return {"text": "O milagre não foi ativado", "note": m[1]}


@line(r"Regeneracao: (.+)", icon="bi-clock")
def _cooldown(m, c):
    return {"text": f"Pode usar de novo em {m[1]}"}


@line(r"Falha ao ativar milagre", icon="bi-x-circle")
def _miracle_failed(m, c):
    return {"text": "O milagre não foi ativado"}


@line(r"Nenhuma cidade informada para ativar milagre|Cidade \S+ nao encontrada no snapshot", icon="bi-geo-alt")
def _no_city(m, c):
    return {"text": "Falta escolher a cidade do templo" if m[0][0] == "N" else "A cidade escolhida não apareceu na última leitura", "note": "nada foi ativado"}
