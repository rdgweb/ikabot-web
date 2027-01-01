"""Mover Forças (1202)."""

from __future__ import annotations

from django.utils.html import format_html

from .engine import b, dur, line, place
from .training import told


@line(r"Estacionando (tropas|frotas) \[(.+?)\] de (\d+) -> (\d+)", icon="bi-arrow-left-right")
def _moving(m, c):
    return {"text": format_html("{} → {}: {}", b(place(c, m[3])), b(place(c, m[4])), told(m[2])), "note": m[1]}


@line(r"(Tropas|Frotas) chegam em (.+)", icon="bi-clock")
def _arrival(m, c):
    return f"{m[1]} chegam em {dur(m[2])}"


@line(r"Movimentacao iniciada: (\w+)(?: \| ETA (.+))?", icon="bi-check-lg")
def _started(m, c):
    return {"text": "As tropas saíram" if m[1].startswith("tropa") else "A frota saiu" if m[1].startswith("frota") else "Saíram", "note": f"chegam em {dur(m[2])}" if m[2] else "", "tone": "good"}


@line(r"Snapshot militar ajustado", icon="bi-check-lg", level="debug")
def _updated(m, c):
    return "Guarnição atualizada no painel"


@line(r"Snapshot militar nao|Nao foi possivel adiantar", icon="bi-cloud-slash", level="debug")
def _not_updated(m, c):
    return "A guarnição será atualizada na próxima leitura"


@line(r"(.+?) (?:O Manter confere de novo na próxima verificação|Nova tentativa em (.+?))\.$", icon="bi-hourglass-split")
def _waiting(m, c):
    return {"text": m[1].rstrip("."), "note": f"tenta em {dur(m[2])}" if m[2] else "o treino confere de novo depois"}


@line(r"Nenhuma unidade selecionada|from_city_id", icon="bi-gear")
def _none(m, c):
    return {"text": "Falta escolher as tropas" if "unidade" in m[0] else "Falta escolher as cidades", "note": "edite o job"}


@line(r"Estacionamento falhou", icon="bi-x-circle")
def _failed(m, c):
    return "As tropas não saíram"
