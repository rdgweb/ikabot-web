"""Plano de Construção (1002)."""

from __future__ import annotations

import re

from django.utils.html import format_html, format_html_join

from .engine import RESOURCE_NAMES, amounts, b, building, cells, dur, line, many, num, res, time, why, work

TOWN, STORE, SHIP, MARKET = "game/city/b/townhall_l.png", "game/buildings/warehouse.png", "game/units/barco_mercante.png", "game/buildings/tradingpost.png"


def picture(name) -> str:
    return building(name)[1]


def fields(text) -> dict:
    """The "cidade=Hades | predio=Templo | custo_real=madeira=9 | mármore=7 | faltando=..." of the step lines."""
    keys = "cidade|city_id|predio|building_id|pos|nivel|estimado|custo_real|estoque_real|faltando|botao_upgrade|feedback"
    return {key: value.strip(" |") for key, value in re.findall(rf"(?:^|\| )({keys})=(.*?)(?= \| (?:{keys})=|$)", text, re.S)}


def target(found) -> str:
    return found.get("nivel", "").split("->")[-1]


def _planned(costs) -> str:
    """The agent writes "custo" before what the game charged; without it the numbers are the plan's."""
    return "" if "custo" in costs else " · custo previsto"


def costs(text):
    listed = amounts(text)
    return format_html("custa {}", listed) if listed else ""


def lacking(text):
    return format_html("espera {}", amounts(text)) if text else "espera recurso"


# --- works ----------------------------------------------------------------------------------------

@line(r"(.+?) em obra: (.+?) Lv (\d+) → (\d+) \| próxima verificação em (.+)")
def _busy(m, c):
    return {"text": format_html("{} em obra em {}", work(m[2], m[4]), m[1]), "note": f"confere em {dur(m[5])}", "image": picture(m[2])}


@line(r"Evolução: (.+?) \| (.+?) Lv (\d+) → (\d+) \| (.+?) \| (.*?)\s*\| #(\d+) de (\d+)")
def _started(m, c):
    return {"text": format_html("Obra começou: {} em {}", work(m[2], m[4]), m[1]), "note": f"pronta em {dur(m[5])} · etapa {m[7]} de {m[8]}" + _planned(m[6]),
            "cells": cells(m[6]), "image": picture(m[2]), "tone": "good"}


@line(r"Construção: (.+?) \| (.+?) Lv 0 → 1 \| pos \S+ \| (.+?) \| (.*?)\s*\| #(\d+) de (\d+)")
def _new(m, c):
    return {"text": format_html("Prédio novo: {} em {}", b(building(m[2])[0]), m[1]), "note": f"pronto em {dur(m[3])} · etapa {m[5]} de {m[6]}" + _planned(m[4]),
            "cells": cells(m[4]), "image": picture(m[2]), "tone": "good"}


@line(r"\[(.+?)\] Obra concluída: (.+?) Lv (\d+) → (\d+)|Etapa concluida no jogo: (.+?) \| (.+?) Lv (\d+)")
def _finished(m, c):
    city, name, level = (m[1], m[2], m[4]) if m[1] else (m[5], m[6], m[7])
    return {"text": format_html("{} ficou pronto em {}", work(name, level), city), "image": picture(name), "tone": "good"}


@line(r"(.+?) ainda esta em progresso em (.+?); aguardando", icon="bi-hourglass-split")
def _going(m, c):
    return format_html("{} ainda está em obra em {}", b(building(m[1])[0]), m[2])


@line(r"(\d+) obra\(s\) iniciada\(s\) neste ciclo; proximo check em (\d+)s", icon="bi-check-lg")
def _round(m, c):
    done = {"text": b(many(m[1], "obra começou nesta rodada", "obras começaram nesta rodada")), "tone": "good"} if m[1] != "0" else {"text": "Nenhuma obra começou nesta rodada", "icon": "bi-dash"}
    return {**done, "note": f"confere de novo em {time(m[2])}"}


@line(r"Plano de construcao concluido(?: — (\d+) etapa\(s\) pulada\(s\): (.+))?", icon="bi-check-all")
def _complete(m, c):
    if not m[1]:
        return {"text": b("Plano terminado"), "tone": "good"}
    return {"text": format_html("Plano terminado, com {}", many(m[1], "obra que não deu para fazer", "obras que não deram para fazer")), "note": m[2].replace("->", " → ")}


# --- what comes next ------------------------------------------------------------------------------

@line(r"\[(.+?)\] Promovendo proxima etapa no mesmo ciclo: (.+?) Lv (\d+)", icon="bi-arrow-right-short", level="debug")
def _next(m, c):
    return format_html("Próxima obra de {}: {}", m[1], work(m[2], m[3]))


@line(r"\[(.+?)\] Etapa (.+?) bloqueada neste ciclo; promovendo (.+?) Lv (\d+)", icon="bi-arrow-right-short", level="debug")
def _swap(m, c):
    return format_html("{}: {} fica para depois, tentando {}", m[1], building(m[2])[0], work(m[3], m[4]))


@line(r"\[(.+?)\] Enquanto (.+?) Lv (\d+) espera recurso, fazendo (.+?) Lv (\d+)")
def _meanwhile(m, c):
    return {"text": format_html("{}: fazendo {} enquanto {} espera recurso", m[1], work(m[4], m[5]), f"{building(m[2])[0]} {m[3]}"), "image": picture(m[4])}


@line(r"\[(.+?)\] Bloqueio estrutural repetido", icon="bi-pause", level="debug")
def _stop(m, c):
    return {"text": format_html("{} não tem mais nada para tentar nesta rodada", m[1]), "note": "falta recurso nas próximas obras da fila"}


@line(r"Etapas que voltaram para a fila \((\d+)\): (.+)", icon="bi-arrow-counterclockwise")
def _back(m, c):
    return {"text": many(m[1], "obra voltou para a fila", "obras voltaram para a fila"), "note": re.sub(r" Lv (\d+)/(\d+)", r" \1 de \2", m[2]).replace(" | ", " · ")}


# --- cost and stock -------------------------------------------------------------------------------

@line(r"(?:Custo real do jogo bloqueia [^|]+|Upgrade rejeitado por recurso insuficiente) \| (.+)")
def _short(m, c):
    found = fields(m[1]); name = found.get("predio", "")
    return {"text": format_html("Falta {} para {} em {}", amounts(found.get("faltando")), work(name, target(found)), found.get("cidade", "")),
            "note": costs(found.get("custo_real")), "image": picture(name)}


@line(r"Executando etapa \| (.+)", level="debug")
def _ordering(m, c):
    found = fields(m[1]); name = found.get("predio", "")
    return {"text": format_html("Mandando fazer {} em {}", work(name, target(found)), found.get("cidade", "")),
            "note": costs(found.get("custo_real") or found.get("estimado")), "image": picture(name)}


@line(r"Snapshot de recursos debitado: cidade=(.+?) \| motivo=(\S+) \| (.+)", image=STORE, level="debug")
def _spent(m, c):
    return {"text": format_html("Estoque de {} atualizado", m[1]), "note": format_html("a obra gastou {}", amounts(m[3]))}


@line(r"Estoque real de (.+?) difere do snapshot \| (.+)", image=STORE, level="debug")
def _stock(m, c):
    changed = re.findall(r"(\w+): snapshot ([\d.,]+) -> jogo ([\d.,]+)", m[2])
    return {"text": format_html("Estoque de {} acertado com o jogo", m[1]),
            "note": format_html_join(" ", "{} → {}", ((res(name, old), num(new)) for name, old, new in changed))}


@line(r"Estoque real de (.+?) ja cobre (.+?); o snapshot estava desatualizado", image=STORE)
def _enough(m, c):
    return {"text": format_html("{} já tem o que {} pede", b(m[1]), building(m[2])[0]), "note": "a última leitura estava velha, nada foi comprado", "tone": "good"}


@line(r"Armazem de (.+?) nao comporta (.+?): precisa ([\d,.]+) de (\w+) e cabe ([\d,.]+)", image=STORE)
def _store_small(m, c):
    return {"text": format_html("{} não cabe no armazém de {}", b(m[2].replace(" Lv ", " ")), b(m[1])), "note": format_html("precisa de {} e cabem {} · aumente o armazém antes", res(m[4], m[3]), num(m[5]))}


# --- waiting --------------------------------------------------------------------------------------

@line(r"\[(.+?)\] Falta para os proximos niveis do plano: (.+) \| pedindo transporte agora", image=STORE)
def _needs(m, c):
    wanted = re.findall(r"([^;]+?) Lv (\d+): ([^;]+)", m[2])
    return {"text": format_html("{} precisa de {}", b(m[1]), format_html_join(" · ", "{} para {} {}", ((amounts(load), building(name)[0], level) for name, level, load in wanted))),
            "note": "procurando nas outras cidades", "asks": m[1]}


@line(r"(.+?) ainda sem recurso para (.+?); ETA local estimado em (\d+)s(?: \| falta: (.+))?", icon="bi-hourglass-split")
def _local(m, c):
    return {"text": format_html("{} {} em {}", b(building(m[2])[0]), lacking(m[4]), m[1]), "note": f"a própria cidade junta em {time(m[3])}"}


@line(r"(.+?) sem recurso suficiente para (.+?) e sem ETA local confiavel(?: \| falta: (.+))?", icon="bi-hourglass-split", calm=True)
def _no_eta(m, c):
    return {"text": format_html("{} {} em {}", b(building(m[2])[0]), lacking(m[3]), m[1]), "note": "a cidade não produz o que falta, precisa vir de fora"}


@line(r"(.+?) sem doador imediato; ETA estimado de cidade doadora em (\d+)s", icon="bi-hourglass-split")
def _donor_later(m, c):
    return {"text": format_html("Nenhuma cidade pode ajudar {} agora", b(m[1])), "note": f"a primeira terá sobra em {time(m[2])}"}


@line(r"Nenhuma cidade doadora com sobra util para (.+)", icon="bi-dash-circle", calm=True, level="debug")
def _no_donor(m, c):
    return {"text": format_html("Nenhuma cidade tem sobra para {}", m[1]), "answers": m[1], "answer": "nenhuma cidade tem sobra agora"}


@line(r"(.+?): as outras cidades só têm sobra pequena \((.+?)\)", icon="bi-hourglass-split")
def _small(m, c):
    return {"text": format_html("{} espera: as outras cidades só têm {} de sobra", b(m[1]), amounts(m[2])), "note": "junta mais antes de usar um navio"}


@line(r"(.+?): (.+?) sem pontos de ação; não envia agora", icon="bi-lightning")
def _tired(m, c):
    return {"text": format_html("{} sem pontos de ação", b(m[2])), "note": f"não envia para {m[1]} agora"}


# --- shipments ------------------------------------------------------------------------------------

@line(r"(\[doador multiplo\] )?Remessa criada para cobrir (?:o proximo nivel|ate (\d+) niveis): (.+?) \((\d+)\) -> (.+?) \((\d+)\)(?: \| (.+))?")
def _shipment(m, c):
    boats = re.findall(r"(navio|cargueiro) ([\d,]+)(?: \(~(.+?)\))?", m[7] or "")
    total = sum(int(load.replace(",", "")) for _, load, _ in boats)
    notes = [("cargueiro" if kind == "cargueiro" else "barco mercante") + (f", {dur(eta)}" if eta else "") for kind, _, eta in boats]
    notes.append("para a próxima obra" if not m[2] else f"para as {m[2]} próximas obras" if m[2] != "1" else "para a próxima obra")
    if m[1]:
        notes.append("outra cidade também ajuda")
    return {"text": format_html("Envio pedido {} → {}: {}", b(m[3]), b(m[5]), b(num(total))), "note": " · ".join(notes),
            "image": "game/units/cargueiro.png" if boats and all(kind == "cargueiro" for kind, _, _ in boats) else SHIP, "tone": "good"}


@line(r"(.+?): (\d+) transporte\(s\) a caminho \((.*?)\) nao trazem o que falta \((.*?)\) a tempo; pedindo agora", image=SHIP, level="debug")
def _not_it(m, c):
    words = lambda text: ", ".join(_name(item) for item in re.findall(r"\w+", text))  # noqa: E731
    return {"text": format_html("O que está a caminho de {} não traz {}", m[1], words(m[4])), "note": f"{many(m[2], 'envio', 'envios')} com {words(m[3])} · pedindo agora"}


@line(r"\[(.+?)\] Transporte chegando traz parte do que falta", image=SHIP, level="debug")
def _partly(m, c):
    return {"text": format_html("Já vem parte do que {} precisa", m[1]), "note": "espera chegar antes de pedir mais"}


@line(r"Ja existe transporte em rota para (.+?) \(\d+\); aguardando (\d+)s", image=SHIP)
def _coming(m, c):
    return {"text": format_html("Já há recurso a caminho de {}", b(m[1])), "note": f"espera {time(m[2])} antes de pedir mais"}


@line(r"Suporte em transito ja cobre (.+?) em (.+?); aguardando chegada(?: \(~(.+?)\))?", image=SHIP)
def _covered(m, c):
    return {"text": format_html("O que falta para {} em {} já está a caminho", b(building(m[1])[0]), m[2]), "note": f"chega em {dur(m[3])}" if m[3] else ""}


@line(r"Carga a caminho de (.+?) chega depois de quando (.+?) Lv (\d+) pode comecar; fica para os niveis seguintes: (.+)", image=SHIP, level="debug")
def _late(m, c):
    return {"text": format_html("{} a caminho de {} fica para a obra seguinte", amounts(m[4]), m[1]), "note": f"{building(m[2])[0]} {m[3]} pode começar antes de chegar"}


@line(r"Suporte em aberto para (.+?) abatido do calculo: (.+)", image=SHIP, level="debug")
def _discounted(m, c):
    return {"text": format_html("Contando {} que já vai para {}", amounts(m[2]), m[1])}


@line(r"(.+?) ainda com suporte parcial em aberto; faltante descoberto atual: (.+)", image=STORE)
def _still_short(m, c):
    return {"text": format_html("Ainda falta {} em {}", amounts(m[2]), b(m[1])), "note": "já descontado o que está a caminho"}


@line(r"Suporte logistico criado para (.+?) \| aguardando transporte antes da proxima obra(?: \(~(.+?)\))?", image=SHIP)
def _asked(m, c):
    return {"text": format_html("{} espera os envios para começar a próxima obra", b(m[1])), "note": f"chegam em {dur(m[2])}" if m[2] else ""}


@line(r"(.+?) ainda aguarda remessas abertas para (.+?); reavaliando", image=SHIP)
def _open(m, c):
    return {"text": format_html("{} ainda espera envios para {}", b(m[1]), building(m[2])[0])}


# --- market ---------------------------------------------------------------------------------------

_NO_BUY = {
    "conta fechada para o mercado geral": "compra no mercado desligada nesta conta", "conta sem Posto Comercial": "a conta não tem Mercado",
    "pedido invalido": "o pedido não valeu",
}


@line(r"\[(.+?)\] Mercado geral sem compra de (\w+): (.+)", image=MARKET, level="debug")
def _no_buy(m, c):
    gold = re.search(r"ouro ([\d.]+) dentro da Res\. Ouro de ([\d.]+)", m[3])
    if gold:
        why = f"ouro em {gold[1]}, abaixo da reserva de {gold[2]}"
    elif m[3].startswith("no_gold"):
        why = "não há ouro livre"
    elif m[3].startswith("compra parada ha pouco"):
        why = "ninguém vendia ao alcance há pouco" if "sem oferta" in m[3] else "a última compra parou há pouco"
    else:
        why = _NO_BUY.get(m[3], m[3])
    return {"text": format_html("{}: não comprou {} no mercado", m[1], _name(m[2])), "note": why}


@line(r"\[(.+?)\] Mercado geral: comprando (.+?) para (.+?) Lv (\d+); o plano espera a carga", image=MARKET)
def _buying(m, c):
    return {"text": format_html("{} compra no mercado para {}", b(m[1]), work(m[3], m[4])),
            "note": re.sub(r"\bmarmore\b", "mármore", m[2]).replace("compra que ja esta em andamento", "compra que já está em andamento")}


@line(r"\[(.+?)\] Mercado geral: pedido de (\w+) nao feito", image=MARKET)
def _buy_failed(m, c):
    return {"text": format_html("{}: o pedido de {} ao mercado não foi feito", m[1], _name(m[2])), "note": "tenta na próxima rodada"}


@line(r"(.+?) sem visibilidade de compra suficiente", image=MARKET, level="debug")
def _no_offer(m, c):
    return format_html("Não achou no mercado oferta do que falta em {}", m[1])


@line(r"(.+?) sem excedente vendável", image=MARKET, level="debug")
def _nothing_to_sell(m, c):
    return format_html("Não há sobra para vender e pagar o que falta em {}", m[1])


@line(r"Intervenção de mercado registrada para (.+?) \|", image=MARKET)
def _offer(m, c):
    return {"text": format_html("Sugestão de venda e compra enviada para {}", b(m[1])), "note": "espera a sua resposta"}


@line(r"(.+?) com intervenção de mercado (\w+); recheck em (\d+)s", image=MARKET)
def _offer_open(m, c):
    return {"text": format_html("{} espera a resposta da sugestão de mercado", b(m[1])), "note": f"confere em {time(m[3])}"}


@line(r"(.+?) aguardando ouro para mercado interno; ETA estimado em (\d+)s", image="game/resources/icon_gold.png")
def _gold(m, c):
    return {"text": format_html("{} espera ouro para comprar entre as suas contas", b(m[1])), "note": f"junta em {time(m[2])}"}


@line(r"Mercado interno: ordem \S+ criada para (\w+) x(\d+) em (.+?) \(faltando (\d+)", image=MARKET)
def _internal(m, c):
    return {"text": format_html("{} compra {} de outra conta sua", b(m[3]), res(m[1], m[2])), "note": f"faltam {num(m[4])}", "tone": "good"}


@line(r"Mercado interno solicitado para (.+?); aguardando", image=MARKET, level="debug")
def _internal_wait(m, c):
    return {"text": format_html("{} espera a compra entre as suas contas", m[1])}


@line(r"Mercado interno indisponivel para (\w+) \(cidade=(.+?), falta=(\d+).*?motivo=(.+?)(?:, detalhe=.*)?\)$", image=MARKET, calm=True)
def _internal_no(m, c):
    why = {"ouro abaixo do market_min_gold": "o ouro está abaixo da reserva", "sem cidade compradora com Branch Office": "nenhuma cidade sua tem Mercado para comprar",
           "sem cidade compradora com alcance de mercado para o vendedor": "o Mercado não alcança quem vende", "sem vendedor elegivel": "nenhuma conta sua tem para vender",
           "ja existe ordem ativa para esta cidade/recurso": "já há uma compra em andamento"}.get(m[4], m[4])
    return {"text": format_html("{}: não comprou {} entre as suas contas", m[2], _name(m[1])), "note": why}


@line(r"Mercado interno falhou", image=MARKET)
def _internal_failed(m, c):
    return {"text": "A compra entre as suas contas falhou", "note": "tenta na próxima rodada"}


# --- what went wrong ------------------------------------------------------------------------------

@line(r"\[(.+?)\] Snapshot indicava obra \((.+?) Lv (\d+)\)", icon="bi-arrow-clockwise", calm=True, level="debug")
def _stale(m, c):
    return {"text": format_html("{}: {} não está mais em obra", m[1], building(m[2])[0]), "note": "a última leitura estava velha, segue a fila"}


@line(r"Sem custo pre-calculado para nivel (\d+) de (.+?) em (.+?) —", icon="bi-calculator", calm=True, level="debug")
def _no_cost(m, c):
    return {"text": format_html("{} em {} vai pelo custo que o jogo mostrar", f"{building(m[2])[0]} {m[1]}", m[3])}


@line(r"\[(.+?)\] (.+?) Lv (\d+): o jogo nao mostrou o custo da obra", icon="bi-calculator")
def _cost_hidden(m, c):
    return {"text": format_html("{}: o jogo não mostrou o custo de {}", m[1], work(m[2], m[3])), "note": "usa o custo do plano"}


@line(r"Etapa sem custo para nivel (\d+) em (.+?) @ (.+?)\. ", icon="bi-calculator")
def _cost_missing(m, c):
    return {"text": format_html("O plano não sabe o custo de {} em {}", work(m[2], m[1]), m[3]), "note": "crie o plano de novo"}


@line(r"\[(.+?)\] Slot pos=(\S+) (bloqueado por pesquisa|ocupado)", icon="bi-geo", level="debug")
def _slot(m, c):
    return {"text": format_html("{}: o terreno {} {}", m[1], m[2], "precisa de pesquisa" if "pesquisa" in m[3] else "está ocupado"), "note": "tenta o próximo"}


@line(r"\[(.+?)\] (.+?) ja existe em pos=", icon="bi-check", level="debug")
def _exists(m, c):
    return format_html("{} já tem {}", m[1], building(m[2])[0])


@line(r"Etapa bloqueada estruturalmente: (.+?) \| (.+?) \| (.+)", icon="bi-slash-circle")
def _blocked(m, c):
    return {"text": format_html("{} não pode ser feito em {}", b(building(m[2])[0]), m[1]), "note": m[3]}


@line(r"Etapa nao confirmada: (.+?) \| (.+?) \| (.+) \| tentativa (\S+); nova tentativa em (.+)", icon="bi-question-circle")
def _unconfirmed(m, c):
    return {"text": format_html("O jogo não confirmou a obra de {} em {}", b(building(m[2])[0]), m[1]), "note": f"tentativa {m[4]} · tenta de novo em {dur(m[5])}"}


@line(r"Cidade (\d+) nao encontrada no snapshot atual", icon="bi-geo-alt")
def _city_gone(m, c):
    return {"text": format_html("A cidade {} não está mais na conta", m[1]), "note": "as obras dela ficam de fora"}


@line(r"Plano de construcao interrompido .*; nova tentativa em (\d+) min", icon="bi-exclamation-triangle")
def _interrupted(m, c):
    return {"text": "O plano parou no meio desta rodada", "note": f"tenta de novo em {m[1]}min"}


@line(r"Pedido antecipado de transporte falhou", image=SHIP)
def _prefetch(m, c):
    return {"text": "Não deu para pedir recurso com antecedência", "note": "pede de novo na próxima rodada"}


@line(r"Nao foi possivel criar ordem interna para (.+?): (.*)", icon="bi-cart-x")
def _no_order(m, c):
    return {"text": format_html("A compra de {} entre as suas contas não foi pedida", b(RESOURCE_NAMES.get(m[1], m[1]))), "note": why(m[2])}


@line(r"(?:\[.+?\] )?Nao foi possivel (.+?)(?: de (.+?))?(?: antes do mercado| no snapshot)?: ", icon="bi-exclamation-triangle")
def _could_not(m, c):
    told = {
        "verificar transportes em rota": "Não deu para ver o que já está a caminho",
        "consultar suporte de construcao ja aberto": "Não deu para ver os envios já pedidos",
        "sincronizar reservas de construcao": "Não deu para atualizar o que está reservado para obra",
        "conferir o estoque real": "Não deu para conferir o estoque no jogo", "gravar o estoque real": "O estoque lido não foi guardado",
    }
    for start, said in told.items():
        if m[1].startswith(start) or f"{m[1]} de {m[2]}".startswith(start):
            return {"text": said, "note": "segue com a última leitura"}
    return None


def _name(key) -> str:
    """"glas" -> "cristal"."""
    from .engine import RESOURCE_NAMES, SPELLED

    key = str(key).lower()
    return RESOURCE_NAMES.get(SPELLED.get(key, key), key).lower()


# --- what seldom happens --------------------------------------------------------------------------

@line(r"Plano de construcao falhou: (.*)", icon="bi-x-circle")
def _plan_failed(m, c):
    return {"text": "O plano parou nesta vez", "note": why(m[1])}


@line(r"(.+?): (.+); pedindo agora$", image="game/units/barco_mercante.png")
def _asking_now(m, c):
    return {"text": format_html("Pede os recursos de {} agora", b(m[1])), "note": m[2]}
