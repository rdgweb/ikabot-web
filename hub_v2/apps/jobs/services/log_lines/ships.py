"""Comprar Barcos (29)."""

from __future__ import annotations

from django.utils.html import format_html

from .engine import b, line, many, num, res, why

GOLD = "game/resources/icon_gold.png"


def _ship(label) -> tuple[str, str, str]:
    """(one, more, picture)"""
    if "cargueiro" in label.lower():
        return "cargueiro", "cargueiros", "game/units/cargueiro.png"
    return "barco mercante", "barcos mercantes", "game/units/barco_mercante.png"


@line(r"Comprado (.+?) (\d+)/(\d+) \(#(\d+)\) por ~([\d,]+) ouro")
def _bought(m, c):
    one, more, picture = _ship(m[1])
    return {"text": format_html("Comprou {} de {} por {}", b(m[2]), many(m[3], one, more), res("gold", m[5])), "note": f"é o {num(m[4])}º da conta", "image": picture, "tone": "good"}


@line(r"Concluido: (\d+) (.+?)\(s\) por ~([\d,]+) ouro")
def _done(m, c):
    one, more, picture = _ship(m[2])
    return {"text": format_html("{} por {}", b(many(m[1], f"{one} comprado", f"{more} comprados")), res("gold", m[3])), "image": picture, "tone": "good"}


@line(r"Ouro insuficiente para o proximo (.+?): precisa ([\d,]+), tem (-?[\d,]+)", image=GOLD)
def _no_gold(m, c):
    return {"text": format_html("Falta ouro para o próximo {}", _ship(m[1])[0]), "note": f"custa {num(m[2])}, tem {num(m[3])}"}


@line(r"Compra de (.+?) indisponivel no jogo agora|Nenhum (.+?) comprado")
def _none(m, c):
    one, more, picture = _ship(m[1] or m[2])
    return {"text": f"O jogo não está vendendo {more} agora" if m[1] else f"Nenhum {one} comprado", "image": picture}


@line(r"Falha ao refletir (ouro|barcos) no snapshot", icon="bi-cloud-slash")
def _not_shown(m, c):
    return {"text": f"{'O ouro' if m[1] == 'ouro' else 'O número de barcos'} não foi atualizado no IkaHub", "note": "a próxima leitura corrige"}


@line(r"Falha ao comprar barcos: (.*)", icon="bi-x-circle")
def _failed(m, c):
    return {"text": "Os barcos não foram comprados", "note": why(m[1])}


@line(r"Quantidade de barcos deve ser", icon="bi-gear")
def _setup(m, c):
    return {"text": "Falta dizer quantos barcos comprar", "note": "nada foi feito"}
