"""Alerta de Vinho (702)."""

from __future__ import annotations

import re

from django.utils.html import format_html

from .engine import b, line, many, num, res, time

TAVERN = "game/buildings/tavern.png"
CITIES = ("Cidade", "Vinho", "Dura", "Felicidade", "Taverna")


def lasts(text) -> str:
    """"776.7h" -> "32d 8h"; "sem ETA" is a city whose wine does not go down."""
    return time(float(text.rstrip("h")) * 3600) if re.fullmatch(r"[\d.]+h", text.strip()) else ""


def _need(city, amount, note):
    return {"text": format_html("{} precisa de {}", b(city), res("wine", amount)), "note": note, "asks": city, "keeps": note, "level": "info"}


@line(r"Escaneando cidade \d+/(\d+): ", icon="bi-search", level="debug")
def _scan(m, c):
    return {"text": f"Lendo {many(m[1], 'cidade e a taverna dela', 'cidades e as tavernas')}", "with": "scan"}


@line(r".+: (?:lendo estado da cidade|abrindo taverna)$", icon="bi-search", level="debug")
def _step(m, c):
    return {"text": "Lendo as cidades e as tavernas", "with": "scan"}


@line(r"Cidade avaliada: (.+?) \| vinho=([\d,]+)(?: \(\+([\d,]+) em rota\))? \| cobertura_atual=(.+?) \| cobertura_alvo=(.+?) \| felicidade=(-?\d+) \| taverna=(\d+)", icon="bi-cup-straw")
def _city(m, c):
    wine = num(m[2]) + (f" +{num(m[3])}" if m[3] else "")
    left = "acabou" if m[2] == "0" else lasts(m[4]) or "não acaba"
    return {"text": "Vinho das cidades", "columns": CITIES, "part": ("wine", m[1], {"Vinho": wine, "Dura": left, "Felicidade": num(m[6]), "Taverna": m[7]})}


@line(r"Cidades em risco de vinho: (.+)", icon="bi-hourglass-split", level="debug")
def _short(m, c):
    names = re.findall(r"(?:^|, )(.+?) \([^()]*felicidade=-?\d+\)", m[1])
    return {"text": many(len(names), "cidade abaixo do tempo pedido", "cidades abaixo do tempo pedido"), "note": ", ".join(names)}


@line(r"Nenhuma cidade abaixo da janela", icon="bi-check-lg")
def _fine(m, c):
    return {"text": "Todas as cidades têm vinho para o tempo pedido", "tone": "good"}


@line(r"(.+?): avaliacao de vinho \| estoque=([\d,]+) \| net=(-?[\d,]+)/h \| cobertura=(.+?) \| necessidade_bruta=([\d,]+)", image="game/resources/icon_wine.png")
def _evaluated(m, c):
    rate = m[3].startswith("-")
    notes = f"tem {num(m[2])}, {'gasta' if rate else 'ganha'} {num(m[3].lstrip('-'))} por hora"
    if m[5] == "0":
        return {"text": format_html("{} tem vinho suficiente", m[1]), "note": notes, "level": "debug", "asks": m[1], "keeps": notes}
    return _need(m[1], m[5], notes)


@line(r"(.+?): sem envio novo; necessidade final zerada", icon="bi-check-lg", level="debug")
def _no_need(m, c):
    return {"text": format_html("{} não precisa de envio agora", m[1]), "answers": m[1]}


@line(r"(.+?): ja existe vinho planejado na cadeia \(([\d,]+)\); necessidade ajustada para ([\d,]+)", icon="bi-check-lg", level="debug")
def _planned(m, c):
    return {"text": format_html("{} já tem {} pedidos", m[1], res("wine", m[2])), "note": f"ainda faltam {num(m[3])}"}


@line(r"(.+?): ja existe transporte chegando", image="game/units/barco_mercante.png")
def _coming(m, c):
    return {"text": format_html("{} já tem barco chegando", b(m[1])), "note": "confere de novo depois"}


@line(r"(.+?): nenhum doador com vinho suficiente", icon="bi-dash-circle", calm=True)
def _no_donor(m, c):
    return {"text": format_html("Nenhuma cidade tem vinho de sobra para {}", b(m[1])), "answers": m[1], "answer": "nenhuma cidade tem sobra agora"}


@line(r"(.+?): candidatos doador -> (.+)", icon="bi-search", level="debug")
def _donors(m, c):
    found = re.findall(r"(?:^|\| )(.+?): vinho=[\d,]+.*?disponivel=([\d,]+)", m[2])
    return {"text": format_html("Quem pode mandar vinho para {}", m[1]), "note": " · ".join(f"{name}, {num(free)} livres" for name, free in found) or "nenhuma cidade"}


@line(r"(.+?): doador escolhido (.+?) \| pedido_final=([\d,]+) \|.*?reserva=([\d,]+)", icon="bi-arrow-right-short", level="debug")
def _donor(m, c):
    return {"text": format_html("{} manda para {}", m[2], m[1]), "note": f"guarda {num(m[4])} de reserva"}


@line(r"(.+?): necessidade \(([\d,]+)\) abaixo do envio util \(([\d,]+)\)", icon="bi-hourglass-split")
def _small(m, c):
    return {"text": format_html("{} ainda precisa de pouco: {}", b(m[1]), res("wine", m[2])), "note": f"manda a partir de {num(m[3])}"}


@line(r"Envio de vinho criado: (.+?) -> (.+?) \| quantidade=([\d,]+) \| cobertura_alvo=(\d+)h", image="game/units/barco_mercante.png")
def _sent(m, c):
    return {"text": format_html("Envio pedido {} → {}: {}", b(m[1]), b(m[2]), res("wine", m[3])), "note": f"para durar {time(int(m[4]) * 3600)}", "tone": "good"}


# --- tavern ---------------------------------------------------------------------------------------

def _mood(text) -> str:
    return re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m[1], 16)), text)


@line(r"(.+?): ajustando taverna de (\d+)/(\d+) para (\d+)/", image=TAVERN, level="debug")
def _tuning(m, c):
    return {"text": format_html("Mudando a taverna de {}", m[1]), "note": f"de {m[2]} para {m[4]}, o máximo é {m[3]}"}


@line(r"Taverna ajustada: (.+?) \| servico=(\d+)/(\d+) \| felicidade_total=(-?\d+) \((.*?)\) \| crescimento=(-?[\d.]+)/h", image=TAVERN)
def _tuned(m, c):
    growth = float(m[6])
    grows = f"{'cresce' if growth > 0 else 'perde'} {abs(growth):.1f} pessoas por hora".replace(".", ",") if growth else "população parada"
    return {"text": format_html("Taverna de {} em {}", b(m[1]), b(f"{m[2]} de {m[3]}")), "note": " · ".join((f"felicidade {num(m[4])}, {_mood(m[5])}", grows)), "tone": "good"}


@line(r"(.+?): felicidade total permaneceu abaixo do piso \((-?\d+) < (\d+)\)", image=TAVERN)
def _unhappy(m, c):
    return {"text": format_html("{} está com felicidade {}", b(m[1]), b(m[2])), "note": f"o mínimo pedido é {m[3]}, e a taverna já subiu o que dava"}


@line(r"(.+?): cidade ainda tem espaco na CM, mas o crescimento permaneceu (-?[\d.]+)/h .*\((\d+)/(\d+)\)", image=TAVERN)
def _not_growing(m, c):
    return {"text": format_html("A população de {} não cresce", b(m[1])), "note": f"{m[2].replace('.', ',')} por hora, com a taverna no máximo ({m[3]} de {m[4]})"}


@line(r"(.+?): (?:taverna sem estado utilizavel|nao foi possivel ajustar taverna)", image=TAVERN)
def _tavern_failed(m, c):
    return {"text": format_html("A taverna de {} não pôde ser mudada", m[1]), "note": "tenta na próxima vez"}


# --- cycle ----------------------------------------------------------------------------------------

@line(r"Variacao aleatoria aplicada: ([+-]?\d+) min", icon="bi-shuffle", level="debug")
def _shuffle(m, c):
    return {"text": "Horário sorteado", "note": "sem diferença" if int(m[1]) == 0 else f"{abs(int(m[1]))}min {'mais tarde' if int(m[1]) > 0 else 'mais cedo'}"}


@line(r"Proxima avaliacao de vinho em (\d+)s", icon="bi-clock", level="debug")
def _next(m, c):
    return f"Confere o vinho de novo em {time(m[1])}"


@line(r"Snapshot (?:sem cidades|antigo demais)", icon="bi-clock-history", calm=True)
def _old(m, c):
    return {"text": "A última leitura da conta está velha", "note": "pediu uma nova antes de mandar vinho"}


@line(r"Nao foi possivel consultar pendencias de transporte", icon="bi-cloud-slash")
def _pending(m, c):
    return {"text": "Não deu para ver os envios já pedidos", "note": "segue com a última leitura"}
