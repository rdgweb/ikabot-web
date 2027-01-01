"""Alterar Produção (23)."""

from __future__ import annotations

from django.utils.html import format_html

from .engine import RESOURCE_NAMES, SPELLED, b, line, num, place

PEOPLE = "game/resources/icon_population.png"


@line(r"Producao ajustada: (.+?) \| serraria=(\d+)% \((\d+)/(\d+)\) \| luxo\((\w+)\)=(\d+)% \((\d+)/(\d+)\)", image=PEOPLE)
def _set(m, c):
    luxury = RESOURCE_NAMES.get(SPELLED.get(m[5], m[5]), m[5]).lower()
    return {"text": "Trabalhadores de cada cidade", "columns": ("Cidade", "Serraria", "", "Bem de luxo", " "),
            "part": ("workers", m[1], {"Serraria": f"{num(m[3])} de {num(m[4])}", "": f"{m[2]}%", "Bem de luxo": f"{num(m[7])} de {num(m[8])} no {luxury}", " ": f"{m[6]}%"})}


@line(r"(Serraria|Luxo) limitad[ao] (?:pelo jogo|antes do envio) em (.+?): solicitado=(\d+)% \((\d+)\) \| (?:aplicado=(\d+)% \((\d+)/\d+\)|max_viavel=(\d+))", image=PEOPLE)
def _limited(m, c):
    got = f"{num(m[6])}, {m[5]}%" if m[5] else num(m[7])
    return {"text": format_html("Faltam cidadãos em {}", b(m[2])), "note": f"{'serraria' if m[1] == 'Serraria' else 'bem de luxo'} com {got}, o pedido era {num(m[4])}, {m[3]}%"}


@line(r"(.+?): serraria ajustada; bem de luxo ignorado", icon="bi-lock")
def _no_research(m, c):
    return {"text": format_html("Só a serraria mudou em {}", b(m[1])), "note": "falta a pesquisa Riqueza para o bem de luxo"}


@line(r"Falha ao ajustar producao em (\d+) \(tentativa 1/2\)", icon="bi-arrow-repeat", calm=True)
def _again(m, c):
    return {"text": format_html("{} não mudou ainda", place(c, m[1])), "note": "tenta mais uma vez"}


@line(r"Alterar producao falhou em (\d+)", icon="bi-x-circle")
def _city_failed(m, c):
    return {"text": format_html("Os trabalhadores não mudaram: {}", b(place(c, m[1])))}


@line(r"Producao ajustada parcialmente: (\d+) ok, (\d+) falharam", icon="bi-exclamation-triangle")
def _partial(m, c):
    return {"text": f"{m[1]} de {int(m[1]) + int(m[2])} cidades mudaram"}


@line(r"Nenhuma cidade informada", icon="bi-gear")
def _none(m, c):
    return {"text": "Nenhuma cidade escolhida", "note": "edite o job"}


@line(r"Alterar producao falhou", icon="bi-x-circle")
def _failed(m, c):
    return {"text": "Os trabalhadores não mudaram"}
