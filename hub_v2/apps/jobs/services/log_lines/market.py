"""Compra no Mercado Geral (812)."""

from __future__ import annotations

from django.utils.html import format_html

from .engine import b, line, many, res, time, why

MARKET, SHIP = "game/buildings/tradingpost.png", "game/units/barco_mercante.png"
START = r"Mercado geral: "


@line(START + r"comprado ([\d.]+) de (\S+) de (.+?) a ([\d.]+) \(([\d.]+) de ouro, (\S+) barco\(s\)\)(?: para (.+?))? \| ida e volta ~(\d+) min(.*)", image=MARKET)
def _bought(m, c):
    notes = [f"{m[4]} de ouro cada, {m[5]} no total", many(m[6], "barco", "barcos") if m[6].isdigit() else "", f"chega em {time(int(m[8]) * 60)}", f"para {m[7]}" if m[7] else "", "o jogo cobra na chegada" if m[9] else ""]
    return {"text": format_html("Comprou {} de {}", res(m[2], m[1]), b(m[3])), "note": " · ".join(filter(None, notes)), "tone": "good"}


@line(START + r"([\d.]+) de (\S+) chegaram em (.+?)(?:; seguem (.+))?$", image=SHIP)
def _arrived(m, c):
    return {"text": format_html("Chegou {} em {}", res(m[2], m[1]), b(m[3])), "note": f"segue {m[4]}" if m[4] else "", "tone": "good"}


@line(START + r"compra concluida -- ([\d.]+) de (\S+) em (.+)", icon="bi-check-all")
def _done(m, c):
    return {"text": format_html("Compra completa: {} em {}", res(m[2], m[1]), b(m[3])), "tone": "good"}


@line(START + r"compra parada -- (.+)", image=MARKET)
def _stopped(m, c):
    why = m[1].replace("nao lido", "não foi lido").replace(" ate ", " até ").replace("marmore", "mármore")
    return {"text": "A compra parou", "note": why}


@line(START + r"sem barcos mercantes livres em (.+?); falta comprar ([\d.]+) de (\S+)", image=SHIP)
def _no_ships(m, c):
    return {"text": format_html("Falta comprar {}", res(m[3], m[2])), "note": f"nenhum barco mercante livre em {m[1]}"}


@line(START + r"(.+?) nao entregou ([\d.]+) de (\S+)", image=MARKET)
def _returned(m, c):
    return {"text": format_html("{} não entregou {}", b(m[1]), res(m[3], m[2])), "note": "o ouro voltou · a compra segue com outro vendedor"}


@line(START + r"envio de (.+?) para (.+?) nao (?:feito|saiu)", image=SHIP)
def _not_sent(m, c):
    return {"text": format_html("{} → {} não saiu", b(m[1]), b(m[2])), "note": "o plano de construção leva depois"}


@line(START + r"(\d+) vendedor\(es\) com outra conta", icon="bi-people")
def _held(m, c):
    return {"text": many(m[1], "vendedor fica para depois", "vendedores ficam para depois"), "note": "há outra conta da partilha de IP com eles"}


@line(START + r"(.+?) sem pontos de ação; .*?em (\d+) min", icon="bi-lightning")
def _tired(m, c):
    return {"text": format_html("{} está sem pontos de ação", b(m[1])), "note": f"tenta de novo em {time(int(m[2]) * 60)}"}


@line(START + r"oferta de (.+?) mudou", icon="bi-arrow-repeat", level="debug")
def _changed(m, c):
    return {"text": format_html("A oferta de {} mudou", m[1]), "note": "vai para a próxima"}


@line(START + r"pagina do mercado nao atualizada", icon="bi-cloud-slash")
def _unread(m, c):
    return {"text": "As ofertas não foram atualizadas", "note": "usa a última leitura"}


@line(START + r"viagem de (.+?) nao confirmada", icon="bi-question-circle")
def _unconfirmed(m, c):
    return {"text": format_html("A viagem de {} não foi confirmada", b(m[1]))}


@line(r"Compra no mercado geral sem os dados da ordem", icon="bi-gear")
def _no_data(m, c):
    return {"text": "A compra não diz o que comprar", "note": "nada foi feito"}


@line(START + r"compra falhou\W*(.*)", icon="bi-x-circle")
def _failed(m, c):
    return {"text": "A compra não foi feita", "note": why(m[1])}


@line(r"Compra (?:no mercado geral|interna) em acompanhamento \| fase=(\w+)(?:.*? eta=(-?\d+))?", image=SHIP)
def _watching(m, c):
    left = f"falta {time(m[2])}" if m[2] and int(m[2]) > 0 else ""
    return {"text": "A compra está a caminho" if m[1] in ("returning", "incoming", "outbound", "loading") else "Conferindo a compra", "note": left}


@line(r"Compra retomada: o job anterior", icon="bi-arrow-counterclockwise")
def _resumed(m, c):
    return {"text": "A compra continua daqui", "note": "a execução anterior parou no meio"}
