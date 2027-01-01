"""Enviar Recursos (2), and the sending lines other actions share."""

from __future__ import annotations

import re

from django.utils.html import format_html

from .engine import b, cargo, line, many, num, place, route, time, why

MERCHANT, FREIGHTER, PORT = "game/units/barco_mercante.png", "game/units/cargueiro.png", "game/buildings/port.png"
STORE = "game/buildings/warehouse.png"


def ships(count, kind="mercante") -> str:
    return many(count, "cargueiro", "cargueiros") if kind == "cargueiro" else many(count, "barco mercante", "barcos mercantes")


def boat(kind) -> str:
    return FREIGHTER if kind == "cargueiro" else MERCHANT


def amount(text) -> int:
    return int(str(text).replace(",", ""))


def boats_of(fleet) -> str:
    """"{'transport': 5}" -> "5 barcos mercantes"."""
    found = dict(re.findall(r"'(\w+)': (\d+)", fleet or ""))
    return " e ".join(ships(found[key], kind) for key, kind in (("transport", "mercante"), ("freighter", "cargueiro"), ("freighters", "cargueiro")) if int(found.get(key, 0)))


# --- the plan -------------------------------------------------------------------------------------

@line(r"Plano de transporte \((\w+)\): (.+?) -> (.+?) \| solicitado=([\d,]+) \| despachavel=([\d,]+) \| navios_livres=(\d+) \| capacidade/navio=(\d+) \((\d+)% de \d+\)(?: \| carga: (.*))?")
def _plan(m, c):
    asked, ready = amount(m[4]), amount(m[5])
    notes = [f"{ships(m[6], m[1])} livre{'' if m[6] == '1' else 's'}", f"cabem {num(m[7])} em cada"] if m[6] != "0" else []
    if ready == 0:
        notes.insert(0, "nada pode sair agora" if m[6] != "0" else "nenhum barco livre")
    elif ready < asked:
        notes.insert(0, f"só {num(ready)} podem sair agora")
    if m[8] != "100":
        notes.append(f"enchendo {m[8]}%")
    return {"text": format_html("{}: {} para levar", route(m[2], m[3]), cargo(c, m[4], m[9])), "note": " · ".join(notes), "image": boat(m[1])}


@line(r"ETA transporte: fila=(\d+)s \| carregamento=(\d+)s \| viagem=(\d+)s \| total=(\d+)s", icon="bi-clock", level="debug")
def _eta(m, c):
    notes = (f"{time(m[1])} na fila do porto" if m[1] != "0" else "", f"{time(m[2])} para carregar" if m[2] != "0" else "")
    return {"text": format_html("Viagem de {}", time(m[3])), "note": " · ".join(filter(None, notes))}


@line(r"Viagem com Poseidon: (\d+) min em vez de (\d+) min", icon="bi-lightning-charge")
def _poseidon(m, c):
    return {"text": format_html("Com Poseidon a viagem cai para {}", b(time(int(m[1]) * 60))), "note": f"seriam {time(int(m[2]) * 60)}", "tone": "good"}


@line(r"(?:\[Raid\] )?(?:Templo de )?(Poseidon|Hermes): (ativado.*|pedido recente.*|templo não confirmado.*|indisponível.*|janela encerrada.*|ativação não confirmada.*|nenhum templo.*|não foi possível.*)", icon="bi-lightning-charge")
def _temple(m, c):
    said = m[2]
    if said.startswith("ativado"):
        return {"text": format_html("{} ativado antes de os barcos saírem", b(m[1])), "tone": "good"}
    why = {
        "pedido": "já foi pedido há pouco", "templo": "templo não encontrado na leitura", "indisp": "já ativo ou ainda recarregando",
        "janela": "a viagem não precisa dele", "ativaç": "o jogo não confirmou", "nenhum": "nenhuma cidade tem este templo", "não fo": "o jogo não confirmou",
    }.get(said[:6], "")
    return {"text": format_html("{} não foi ativado", m[1]), "note": why, "level": "debug"}


@line(r"Poseidon (.+?)\.$", icon="bi-lightning-charge", level="debug")
def _poseidon_kept(m, c):
    return format_html("Poseidon {}", m[1])


@line(r"Cargueiro chegaria em (\d+) min, (\d+) min depois", image=MERCHANT)
def _faster(m, c):
    return {"text": "Vai de barco mercante, que chega antes", "note": f"o cargueiro levaria {time(int(m[1]) * 60)}, {time(int(m[2]) * 60)} depois de quando a obra precisa"}


# --- sent -----------------------------------------------------------------------------------------

@line(r"Transporte enviado \((\w+)\): (.+?) -> (.+?) \| despachado=([\d,]+)(?: \| carga: (.*))?")
def _sent(m, c):
    return {"text": format_html("Saiu {}: {}", route(m[2], m[3]), cargo(c, m[4], m[5])), "image": boat(m[1]), "tone": "good"}


@line(r"↳ (\d+) (mercante|cargueiro)\(s\) (reservado|liberado)\(s\) no snapshot", icon="bi-arrow-right-short", level="debug")
def _counted(m, c):
    one = m[1] == "1"
    words = ("ocupado com esta viagem" if one else "ocupados com esta viagem") if m[3] == "reservado" else ("livre de novo" if one else "livres de novo")
    return format_html("{} {}", ships(m[1], m[2]), words)


@line(r"Monitor de chegada agendado: queue=(\d+)s \| loading=(\d+)s \| travel=(\d+)s \| check_em=(\d+)s", icon="bi-geo-alt")
def _watch(m, c):
    return {"text": format_html("Confere a chegada daqui a {}", time(m[4])), "when": int(m[4])}


@line(r"Snapshot de recursos atualizado: cidade=(\d+) \| motivo=(.*)", image=STORE, level="debug")
def _stock(m, c):
    why = re.match(r"(saida de transporte para|transporte em rota de|chegada de transporte de|chegada fraca de transporte de) (.+)", m[2])
    words = {"saida de transporte para": "saiu carga para", "transporte em rota de": "vem carga de"}
    return {"text": format_html("Estoque de {} atualizado", place(c, m[1])), "note": f"{words.get(why[1], 'chegou carga de')} {why[2]}" if why else ""}


# --- waiting for ships ----------------------------------------------------------------------------

@line(r"Sem capacidade imediata(?:: (.+?))?; reagendando em (\d+)s", icon="bi-hourglass-split", calm=True)
def _no_room(m, c):
    why = re.match(r"(.+?) (não tem mais o recurso pedido|não tem espaço no armazém)", m[1] or "")
    if why:
        short = {"text": format_html("Nada pode sair: {} está sem este recurso", b(why[1]))} if "recurso" in why[2] else {
            "text": format_html("Nada pode sair: armazém cheio em {}", b(why[1]))}
        return {**short, "image": STORE, "calm": False, "note": f"tenta de novo em {time(m[2])}"}
    return {"text": "Nenhum barco livre agora" if m[1] else "Nada pode sair agora", "note": f"tenta de novo em {time(m[2])}"}


@line(r"Restante pendente=([\d,]+); reagendando em (\d+)s", icon="bi-hourglass-split", calm=True)
def _rest(m, c):
    return {"text": format_html("Ainda faltam {}", b(num(m[1]))), "note": f"saem daqui a {time(m[2])}, quando os barcos voltam"}


@line(r"Restante de ([\d,]+) não coube agora", icon="bi-hourglass-split")
def _rest_later(m, c):
    return {"text": format_html("{} não couberam", b(num(m[1]))), "note": "ficam para a próxima rodada da distribuição"}


@line(r"Nenhum (\w+) livre, visto no jogo há (\d+)s por outro envio desta conta; nova tentativa em (\d+)s", icon="bi-hourglass-split")
def _none_free(m, c):
    return {"text": f"Nenhum {'cargueiro' if m[1] == 'cargueiro' else 'barco mercante'} livre", "note": f"outro envio desta conta viu há {time(m[2])} · tenta de novo em {time(m[3])}"}


@line(r"Envio não realizado: nenhum (\w+) livre agora", icon="bi-hourglass-split", calm=True)
def _none_free_route(m, c):
    return {"text": f"Nenhum {'cargueiro' if m[1] == 'cargueiro' else 'barco mercante'} livre", "note": "fica para a próxima rodada da distribuição"}


@line(r"\[ShipAvail:(\w+)\] usando ETA conhecido da propria remessa \(monitor agendado\) = (\d+)s", icon="bi-clock", level="debug")
def _own_eta(m, c):
    return {"text": format_html("Espera os barcos deste mesmo envio, {}", time(m[2])), "when": int(m[2])}


@line(r"\[ShipAvail:(\w+)\] usando ETA conhecido da cadeia = (\d+)s \| origem=(.+?) -> destino=(.+?) \|", icon="bi-clock", level="debug")
def _chain_eta(m, c):
    return {"text": format_html("Espera os barcos de {} → {}, {}", m[3], m[4], time(m[2])), "when": int(m[2])}


@line(r"\[ShipAvail:(\w+)\] wait=(\d+)s \| .*?\| origem=(.+?) -> destino=(.+?) \| eta=(\d+)s(?: \| fleet=(\{.*?\}))?", icon="bi-clock", level="debug")
def _wait_for(m, c):
    return {"text": format_html("Espera os barcos de {} → {}, {}", m[3], m[4], time(m[2])), "when": int(m[2])}


@line(r"\[ShipAvail:(\w+)\] wait=(\d+)s", icon="bi-clock", level="debug")
def _wait_any(m, c):
    return {"text": format_html("Nenhum barco da conta está voltando, espera {}", time(m[2])), "when": int(m[2])}


@line(r"\[ShipAvail:(\w+)\] cand#\d+ mission=(.+?) \| returning=(\w+) \| origem=(.+?) -> destino=(.+?) \| eta=(\d+)s \| fleet=(\{.*?\}) \| carga=([\d,]+)", icon="bi-arrow-right-short", level="debug")
def _sailing(m, c):
    mission = re.sub(r"\s*\(.*\)", "", m[2]).lower()
    mission = {"transportar": "levando carga", "roubar": "indo saquear"}.get(mission, mission)
    notes = [boats_of(m[7]), "voltando" if m[3] == "True" else mission, f"{num(m[8])} de carga" if amount(m[8]) else "", f"chega em {time(m[6])}"]
    return {"text": format_html("No mar: {} → {}", m[4], m[5]), "note": " · ".join(filter(None, notes))}


# --- not sent -------------------------------------------------------------------------------------

@line(r"Despachavel abaixo do minimo util; envio cancelado\. Solicitado=([\d,]+) \| despachavel=([\d,]+) \| minimo=([\d,]+)", icon="bi-dash-circle", calm=True)
def _too_little(m, c):
    return {"text": format_html("Não enviou: só {} podiam sair", b(num(m[2]))), "note": f"o mínimo deste envio é {num(m[3])}"}


@line(r"Envio não realizado: o porto de (.+?) levaria (\d+) min \(fila (\d+) min \+ carga (\d+) min\) para despachar ([\d,]+); o limite é (\d+) min", image=PORT)
def _slow_port(m, c):
    return {"text": format_html("Não enviou: o porto de {} levaria {} para carregar {}", b(m[1]), b(time(int(m[2]) * 60)), num(m[5])),
            "note": f"o limite é {time(int(m[6]) * 60)}" + (f" · {time(int(m[3]) * 60)} só de fila" if m[3] != "0" else "")}


@line(r"Envio n[aã]o realizado: (.+?) está sem pontos de ação", icon="bi-lightning")
def _no_points(m, c):
    return {"text": format_html("{} está sem pontos de ação, nada saiu", b(m[1])), "note": "fica para a próxima rodada da distribuição"}


@line(r"(.+?) está sem pontos de ação; nada saiu\. Nova tentativa em (\d+) min", icon="bi-lightning")
def _no_points_retry(m, c):
    return {"text": format_html("{} está sem pontos de ação, nada saiu", b(m[1])), "note": f"tenta de novo em {time(int(m[2]) * 60)}"}


@line(r"Envio não realizado: (.+?) não tem mais o recurso pedido", image=STORE)
def _gone(m, c):
    return {"text": format_html("Não enviou: {} não tem mais o recurso", b(m[1])), "note": "fica para a próxima rodada da distribuição"}


@line(r"Envio não realizado: (.+?) não tem espaço no armazém", image=STORE)
def _full(m, c):
    return {"text": format_html("Não enviou: armazém cheio em {}", b(m[1])), "note": "fica para a próxima rodada da distribuição"}


@line(r"Envio n[aã]o realizado: (.+?)\. (?:Nenhum barco|A rota)", icon="bi-dash-circle")
def _not_sent(m, c):
    return {"text": format_html("Não enviou: {}", m[1]), "note": "nada saiu do porto"}


@line(r"Os barcos ou os recursos mudaram antes da saída", icon="bi-arrow-repeat", calm=True)
def _changed(m, c):
    return {"text": "Os barcos ou o estoque mudaram bem na hora de sair", "note": "tenta de novo em 1min"}


@line(r"O jogo não confirmou o envio", icon="bi-question-circle")
def _unconfirmed(m, c):
    return {"text": "O jogo não confirmou o envio", "note": "fica para a próxima rodada da distribuição"}


@line(r"Submit sem feedback conclusivo; .*?Despachavel=([\d,]+) \| restante=([\d,]+) \| nova tentativa em (\d+)s", icon="bi-question-circle")
def _unclear(m, c):
    return {"text": "O jogo não disse se o envio saiu", "note": f"confere de novo em {time(m[3])}"}


@line(r"Falha ao enviar transporte: (.+)", icon="bi-x-lg")
def _refused(m, c):
    said = "" if m[1].startswith("sem feedback") else m[1]
    return {"text": "O jogo recusou o envio", "note": said and f"resposta do jogo: {said}"}


@line(r"Recovery: transporte ja havia sido despachado", icon="bi-arrow-repeat", calm=True)
def _already(m, c):
    return {"text": "Este envio já tinha saído antes de o agente parar", "note": "só vai conferir a chegada"}


# --- arrival --------------------------------------------------------------------------------------

@line(r"Transporte (.+?) -> (.+?) ainda em rota; novo check em (\d+)s", image=MERCHANT)
def _still(m, c):
    return {"text": format_html("{} ainda está no mar", route(m[1], m[2])), "note": f"confere de novo em {time(m[3])}"}


@line(r"Chegada confirmada: (.+?) -> (.+?) \| modo=(\w+) \| entregue_detectado=([\d,]+)/([\d,]+)", icon="bi-check-lg")
def _arrived(m, c):
    return {"text": format_html("Chegou {}: {}", route(m[1], m[2]), cargo(c, m[5])), "tone": "good"}


@line(r"Chegada confirmada de forma fraca: (.+?) -> (.+?) \|", icon="bi-check-lg", calm=True)
def _probably(m, c):
    return {"text": format_html("{} não está mais no mar", route(m[1], m[2])), "note": "deve ter chegado: o estoque já tinha mudado por outros motivos"}


@line(r"Chegada inconclusiva: (.+?) -> (.+?) \|", icon="bi-question-circle", calm=True)
def _unsure(m, c):
    return {"text": format_html("{} não está mais no mar", route(m[1], m[2])), "note": "o estoque ainda não mostra a carga, confere de novo"}


# --- after ----------------------------------------------------------------------------------------

@line(r"Proximo 3 reagendado pela cadeia raiz em (\d+)s", icon="bi-arrow-repeat", level="debug")
def _next_round(m, c):
    return {"text": "Distribuir Recursos volta quando estes barcos chegarem", "when": int(m[1])}


@line(r"Nao foi possivel (.+)", icon="bi-exclamation-triangle")
def _could_not(m, c):
    what = m[1].split(":")[0]
    told = {
        "solicitar check_status": "Não deu para pedir uma leitura nova da conta",
        "atualizar snapshot de recursos": "Não deu para atualizar o estoque guardado",
        "reagendar o proximo 3 pelo ETA do transporte": "Não deu para acertar a hora da próxima distribuição",
        "consultar ETAs da cadeia de transporte": "Não deu para ver os outros envios desta conta",
        "abater shortfall de construcao apos chegada": "A carga chegou, mas a conta do que falta na obra não foi atualizada",
        "abater shortfall de construcao apos chegada fraca": "A carga chegou, mas a conta do que falta na obra não foi atualizada",
    }.get(what)
    return told and {"text": told, "note": "o envio segue normal"}


@line(r"Lista de movimentos não lida", icon="bi-exclamation-triangle")
def _movements(m, c):
    return {"text": "Não deu para ler os movimentos no jogo", "note": "usa o último horário conhecido"}


@line(r"↳ Falha ao (?:patch|liberar) (?:snapshot )?ships", icon="bi-exclamation-triangle", calm=True, level="debug")
def _count_failed(m, c):
    return {"text": "Não deu para atualizar a conta dos barcos livres", "note": "a próxima leitura acerta"}


@line(r"Send resources failed: (.*)", icon="bi-x-circle")
def _send_failed(m, c):
    return {"text": "O envio não saiu", "note": why(m[1])}
