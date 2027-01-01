"""Doação em Loop (1006): always wood, to the forest or to the luxury mine of the island."""

from __future__ import annotations

from django.utils.html import format_html

from .engine import b, dur, line, num, place, res, time, why

WOOD = "game/resources/icon_wood.png"
METHODS = {"1": "guarda até {}% do armazém", "2": "{}% do que a cidade produz", "3": "{} por vez"}


def _to(label) -> str:
    return "a floresta" if label == "floresta" else "o bem de luxo"


@line(r"Loop de doacao: .*?\((\d+)\) \| destino=(.+?) \| metodo=(\d) \| valor=(\d+) \| carry_over=([\d,]+) \| intervalo=(\d+)min", image=WOOD)
def _start(m, c):
    notes = [METHODS.get(m[3], "{}").format(num(m[4])), f"a cada {time(int(m[6]) * 60)}"]
    if m[5] != "0":
        notes.append(f"{num(m[5])} sobraram da última vez")
    return {"text": format_html("Doação de {} para {}", b(place(c, m[1])), b(_to(m[2]))), "note": " · ".join(notes)}


@line(r"Postando doacao: planejado=([\d,]+) \| efetivo=([\d,]+) \| estoque=([\d,]+) \| reservado_obras=([\d,]+).*?do_saldo_gratis=([\d,]+)", icon="bi-arrow-right-short", level="debug")
def _posting(m, c):
    notes = [f"a cidade tem {num(m[3])}", f"{num(m[4])} guardados para obra" if m[4] != "0" else "", f"{num(m[5])} do saldo grátis" if m[5] != "0" else "", f"eram {num(m[1])}" if m[1] != m[2] else ""]
    return {"text": format_html("Mandando doar {}", res("wood", m[2])), "note": " · ".join(filter(None, notes))}


@line(r"Ciclo concluido: cidade=(.+?) \| destino=(.+?) \| doado=([\d,]+) \| do_saldo_gratis=([\d,]+) \| saldo_gratis_restante=([\d,]+) \| falta_agora=([\d,]+)", image=WOOD)
def _done(m, c):
    notes = [f"faltam {num(m[6])} para o próximo nível", f"{num(m[4])} do saldo grátis, restam {num(m[5])}" if m[4] != "0" else ""]
    return {"text": format_html("Doou {} para {}", res("wood", m[3]), _to(m[2])), "note": " · ".join(filter(None, notes)), "tone": "good"}


@line(r"Ciclo adiado: (.+?) em progresso \| countdown=(.+?) \|", icon="bi-hourglass-split")
def _building(m, c):
    left = time(m[2]) if m[2].isdigit() else dur(m[2])
    return {"text": format_html("{} está em obra, sem doação agora", b(_to(m[1]).capitalize())), "note": f"fica pronto em {left}"}


@line(r"Ciclo sem doacao: cidade=(.+?) \| destino=(.+?) \| motivo=(\w+) \| estoque=([\d,]+) \| reservado_obras=([\d,]+)", image=WOOD)
def _nothing(m, c):
    notes = [f"tem {num(m[4])}", f"{num(m[5])} guardados para obra" if m[5] != "0" else ""]
    return {"text": "Falta madeira para doar" if m[3] == "sem_estoque" else "Nada a doar agora", "note": " · ".join(filter(None, notes))}


@line(r"Loop encerrado: alvo de nivel atingido \| atual=(\d+)", icon="bi-check-all")
def _reached(m, c):
    return {"text": format_html("Chegou ao nível pedido: {}", b(m[1])), "note": "as doações terminam aqui", "tone": "good"}


@line(r"Ajuste de producao agendado: job=\S+ em (\d+)s", icon="bi-people")
def _production(m, c):
    return {"text": "Trabalhadores mudam quando a obra terminar", "note": f"em {time(m[1])}"}


@line(r"Ouro negativo \((-?[\d,]+)\)", image="game/resources/icon_gold.png")
def _gold(m, c):
    return {"text": "Ouro negativo, os trabalhadores ficam como estão", "note": num(m[1])}


@line(r"(.+?) de (.+?) entrou em expansão antes desta doação", icon="bi-hourglass-split")
def _late(m, c):
    return {"text": format_html("{} entrou em obra antes", b(_to(m[1].lower()).capitalize())), "note": "nada foi doado"}


@line(r"Doacao enviada sem confirmacao final", icon="bi-question-circle")
def _unconfirmed(m, c):
    return {"text": "O jogo não confirmou a doação", "note": "não repete agora, confere na próxima vez"}


@line(r"Reservas de construcao indisponiveis", icon="bi-cloud-slash")
def _reserves(m, c):
    return {"text": "Não deu para ver o que está guardado para obra", "note": "segue sem isso nesta vez"}


# --- 901, once ------------------------------------------------------------------------------------------

@line(r"Doacao unica: solicitado=([\d,]+) \| destino=(.+?) \| cidade=(.+?) \(\d+\)", image=WOOD)
def _once(m, c):
    return format_html("Doar {} de {} para {}", res("wood", m[1]), b(m[3]), _to(m[2]))


@line(r"Projeto em progresso: (.+?) \| countdown=(.+?) \|", icon="bi-hourglass-split")
def _once_building(m, c):
    return {"text": format_html("{} está em obra, sem doação agora", b(_to(m[1]).capitalize())), "note": f"fica pronto em {time(m[2]) if m[2].isdigit() else dur(m[2])}"}


@line(r"Nada a doar: restante atual=([\d,]+)", image=WOOD)
def _once_nothing(m, c):
    return {"text": "Nada a doar agora", "note": f"faltam {num(m[1])} para o próximo nível"}


@line(r"Postando doacao\.\.\. .*?efetivo=([\d,]+)", icon="bi-arrow-right-short", level="debug")
def _once_posting(m, c):
    return format_html("Mandando doar {}", res("wood", m[1]))


@line(r"Doacao concluida: ([\d,]+) para (.+?) \| .*?falta_agora=([\d,]+)", image=WOOD)
def _once_done(m, c):
    return {"text": format_html("Doou {} para {}", res("wood", m[1]), _to(m[2])), "note": f"faltam {num(m[3])} para o próximo nível", "tone": "good"}


@line(r"Erro(?: no ciclo)?: (.*?)(?: \| retry_em=(\d+)s)?$", icon="bi-x-circle")
def _failed(m, c):
    return {"text": "A doação não foi feita", "note": why(m[1]) + (f" · tenta de novo em {time(m[2])}" if m[2] else "")}
