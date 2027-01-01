"""Melhorar Unidades (1203) and Ler Oficina (1205)."""

from __future__ import annotations

import re

from django.utils.html import format_html

from .engine import b, dur, line, many, num, res

WORKSHOP, CRYSTAL = "game/buildings/workshop.png", "game/resources/icon_glass.png"
AT = r"\[(.+?)\] "


def _improvement(name) -> str:
    """"Barco Mercante - Melhorar Espaço de Carga Nivel 6" -> "Barco Mercante, Espaço de Carga 6"."""
    return re.sub(r" - (?:Melhorar )?", ", ", re.sub(r" N[ií]vel (\d+)", r" \1", name), count=1)


@line(AT + r"Verificando Oficina do Inventor", image=WORKSHOP)
def _looking(m, c):
    return {"text": format_html("Oficina de {}", b(m[1]))}


@line(AT + r"Melhoria em andamento — restam (.+?) \(\d+s\)", icon="bi-hourglass-split")
def _running(m, c):
    return {"text": "Uma melhoria está em andamento", "note": f"faltam {dur(m[2])}"}


@line(AT + r"Iniciando: (.+?) \(id=\S+, ouro=(\d+), cristal=(\d+), duracao=(.+?)\)", icon="bi-arrow-up-circle")
def _starting(m, c):
    return {"text": format_html("Melhoria: {}", b(_improvement(m[2]))), "note": format_html("{} {} · leva {}", res("gold", m[3]), res("crystal", m[4]), dur(m[5]))}


@line(AT + r"Melhoria iniciada; proximo check em (.+)", icon="bi-check-lg")
def _started(m, c):
    return {"text": "A melhoria começou", "note": f"confere em {dur(m[2])}", "tone": "good"}


@line(AT + r"O jogo nao iniciou (.+?); tentando", icon="bi-x-circle")
def _refused(m, c):
    return {"text": "O jogo não começou a melhoria", "note": f"{_improvement(m[2])} · tenta mais tarde"}


@line(AT + r"(.+?): pedindo ([\d,]+) de cristal de (.+)", image=CRYSTAL)
def _asking(m, c):
    return {"text": format_html("Pediu {} de {}", res("crystal", m[3]), b(m[4])), "note": f"para {_improvement(m[2])}"}


@line(AT + r"(.+?): ([\d,]+) de cristal (ja a caminho|ja pedidos)", image=CRYSTAL)
def _coming(m, c):
    return {"text": format_html("{} {}", res("crystal", m[3]), "a caminho" if "caminho" in m[4] else "pedidos, esperando barco"), "note": f"para {_improvement(m[2])}"}


@line(AT + r"(.+?): faltam ([\d,]+) de cristal e nenhuma cidade", image=CRYSTAL)
def _lacking(m, c):
    return {"text": format_html("Faltam {}", res("crystal", m[3])), "note": f"nenhuma cidade tem sobra · para {_improvement(m[2])}"}


@line(AT + r"(.+?): so ([\d,]+) de ([\d,]+) de cristal disponivel", image=CRYSTAL)
def _partly(m, c):
    return {"text": format_html("As outras cidades só têm {}", res("crystal", m[3])), "note": f"precisa de {num(m[4])}"}


@line(AT + r"(.+?): ouro ([\d,]+) nao cobre ([\d,]+)(?: mantendo a reserva ([\d,]+))?", image="game/resources/icon_gold.png")
def _gold(m, c):
    return {"text": format_html("Falta ouro para {}", b(_improvement(m[2]))), "note": f"custa {num(m[4])}, tem {num(m[3])}" + (f" · guarda {num(m[5])}" if m[5] else "")}


@line(AT + r"Ouro insuficiente \((\d+) < reserva (\d+)\)", image="game/resources/icon_gold.png")
def _gold_kept(m, c):
    return {"text": "O ouro está abaixo da reserva", "note": f"tem {num(m[2])}, guarda {num(m[3])}"}


@line(AT + r"Leitura da Oficina incompleta", icon="bi-cloud-slash")
def _incomplete(m, c):
    return {"text": "A Oficina não foi lida inteira", "note": "tenta mais tarde"}


@line(AT + r"O que falta ja esta em pesquisa em outra cidade", icon="bi-hourglass-split")
def _elsewhere(m, c):
    return {"text": "O que falta já está sendo melhorado em outra cidade"}


@line(AT + r"(\d+) melhoria\(s\) escolhida\(s\) o jogo ainda nao libera .*?: (.+)", icon="bi-lock")
def _locked(m, c):
    return {"text": many(m[2], "melhoria escolhida ainda está bloqueada", "melhorias escolhidas ainda estão bloqueadas"), "note": f"{m[3]} · falta nível da Oficina ou pesquisa"}


@line(AT + r"Todas as melhorias escolhidas|Oficina concluida", icon="bi-check-all")
def _complete(m, c):
    return {"text": "Todas as melhorias escolhidas estão prontas", "tone": "good"}


@line(AT + r"(.+?) — nivel (\d+) >= limite (\d+)", icon="bi-check-lg", level="debug")
def _enough(m, c):
    return {"text": f"{_improvement(m[2])} já está no nível pedido", "note": f"{m[3]} de {m[4]}"}


@line(AT + r"Erro ao processar Oficina", icon="bi-exclamation-triangle")
def _failed(m, c):
    return {"text": format_html("A Oficina de {} falhou agora", b(m[1])), "note": "tenta na próxima vez"}


@line(r"Proximo ciclo em (.+?) \| iniciadas=(\d+), completas=(\d+), erros=(\d+)", icon="bi-clock", level="debug")
def _next(m, c):
    notes = [f"{many(m[2], 'melhoria começou', 'melhorias começaram')}" if m[2] != "0" else "nada começou agora", f"{many(m[4], 'falha', 'falhas')}" if m[4] != "0" else ""]
    return {"text": f"Confere a Oficina em {dur(m[1])}", "note": " · ".join(filter(None, notes))}


@line(AT + r"Oficina lida: (\d+) unidades", image=WORKSHOP)
def _read(m, c):
    return {"text": format_html("Oficina de {} lida", b(m[1])), "note": many(m[2], "unidade", "unidades"), "tone": "good"}


@line(AT + r"Oficina sem unidades na leitura", image=WORKSHOP)
def _empty(m, c):
    return {"text": format_html("A Oficina de {} não mostrou unidades", b(m[1]))}


@line(r"Nenhuma cidade com Oficina|Cidade \d+ nao tem Oficina", image=WORKSHOP)
def _none(m, c):
    return "Nenhuma cidade tem Oficina do Inventor"


@line(r"Transportes pedidos indisponiveis|Reservas de construcao indisponiveis", icon="bi-cloud-slash")
def _unread(m, c):
    return {"text": "Não deu para ver os envios ou as reservas", "note": "segue sem eles nesta vez"}


@line(r"Snapshot indisponivel; aguardando", icon="bi-clock-history", calm=True)
def _old(m, c):
    return {"text": "A última leitura da conta está velha", "note": "pediu uma nova"}
