"""Movimentos de Navios (13)."""

from __future__ import annotations

from django.utils.html import format_html, format_html_join

from .engine import action, b, dur, hour, line, many, pairs, resources, time, units, why

OWN = ("transport", "deployarmy", "deployfleet")      # between the account's own cities: the player's name says nothing


@line(r"Total de movimentos ativos: (\d+)", icon="bi-water")
def _total(m, c):
    return {"text": b(many(m[1], "movimento no mar", "movimentos no mar"))} if m[1] != "0" else {"text": "Nada no mar"}


@line(r"\s*\[(\w+)\] (.+?) (→|←) (.+?) \((.*?)\) chega=(\S+) falta=(.*?) \|(?: carga=(\{.*?\}))?(?: \|)?(?: frota=(\{.*?\}))?(?: \|)?(?: tropas=(\{.*?\}))?")
def _movement(m, c):
    from apps.game.services.movements import MISSIONS

    kind, icon = MISSIONS.get(m[1].lower(), (m[1], "bi-water"))
    ships, troops, load = pairs(m[9]), pairs(m[10]), pairs(m[8])
    path = format_html("{} → {}", b(m[2]), b(m[4])) if m[3] == "→" else format_html("volta de {} para {}", b(m[4]), b(m[2]))
    text = path if m[1] == "transport" and m[3] == "→" else format_html("{}: {}", kind, path)
    # the hour in the line is the game's, in another time zone: the site's comes from the moment of the line
    notes = [(f"chega {'às ' + hour(c.moment, m[7]) + ', ' if c.moment else ''}em {dur(m[7])}",)]
    if m[5] and m[1] not in OWN:
        notes.append((m[5],))
    if ships or troops:
        notes.append((format_html("{} {}", units(ships, ships=True), units(troops)),))
    told = {"text": format_html("{} {}", text, resources(load)) if load else text, "note": format_html_join(" · ", "{}", notes)}
    freight = {"freighter": "game/units/cargueiro.png", "transport": "game/units/barco_mercante.png"}
    if m[1] in ("transport", "trade") and ships:
        return {**told, "image": freight.get(ships[0][0], freight["transport"])}
    return {**told, "icon": icon}


@line(r"Movimentos OK: batalha=(\w+) porto_ocupado=(\w+) barcos_em_mov=(\d+)", icon="bi-check-lg")
def _saved(m, c):
    battle, port = m[1] == "True", m[2] == "True"
    told = {"text": "Movimentos atualizados", "note": " · ".join(("combate em andamento" if battle else "sem combate", "porto ocupado" if port else "porto livre"))}
    return told if battle or port else {**told, "tone": "good"}


@line(r"Proximo (\d+) adiantado para (.+?) apos ETA de movimento", icon="bi-clock-history")
def _sooner(m, c):
    return {"text": format_html("{} volta em {}", action(m[1]), b(dur(m[2]))), "note": "logo depois de a tropa chegar"}


@line(r"(?:Nao encontrei follow-up|Falha ao adiantar follow-up|Nenhum movimento esperado encontrado para retimar follow-up) (\d+)", icon="bi-clock-history", calm=True)
def _as_planned(m, c):
    return {"text": format_html("{} segue no horário de antes", action(m[1]))}


@line(r"Sem cidade no snapshot", icon="bi-geo-alt")
def _no_city(m, c):
    return {"text": "A conta ainda não foi lida", "note": "rode Verificar Status"}


@line(r"Falha ao salvar movimentos no hub", icon="bi-cloud-slash")
def _unsaved(m, c):
    return {"text": "Os movimentos lidos não foram guardados", "note": "lê de novo na próxima vez"}


@line(r"Falha no advisor militar", icon="bi-water")
def _failed(m, c):
    return "A tela de movimentos do jogo não abriu"


# --- 38, the movements kept on the hub, and 34, the fights under way ---------------------------------

@line(r"Movimentos: (\d+) \| hostis=(\d+) \| proximo_em=(\d+)s \((.+?)\)", icon="bi-water")
def _read(m, c):
    hostile = f"{many(m[2], 'ataque vindo', 'ataques vindo')}" if m[2] != "0" else ""
    return {"text": b(many(m[1], "movimento no mar", "movimentos no mar")) if m[1] != "0" else "Nada no mar",
            "note": " · ".join(filter(None, (hostile, f"lê de novo em {time(m[3])}", "quando o próximo chega" if "chegada" in m[4] else "")))}


@line(r"O Alerta de Ataques já lê os movimentos desta conta \| proximo_em=(\d+)s", icon="bi-check-lg")
def _covered(m, c):
    return {"text": "O Alerta de Ataques já leu os movimentos", "note": f"confere em {time(m[1])}"}


@line(r"Sem cidade no snapshot \| proximo_em=(\d+)s", icon="bi-geo-alt")
def _no_cities(m, c):
    return {"text": "As cidades da conta ainda não foram lidas", "note": f"volta em {time(m[1])}"}


@line(r"Leitura dos movimentos falhou: (.*) \| nova tentativa em (\d+)s", icon="bi-eye-slash")
def _unread(m, c):
    return {"text": "Os movimentos não foram lidos", "note": f"{why(m[1])} · tenta de novo em {time(m[2])}"}


@line(r"(\d+) combate\(s\) em andamento — próxima olhada em (\d+) min", icon="bi-shield-shaded")
def _fights(m, c):
    return {"text": b(many(m[1], "combate em andamento", "combates em andamento")), "note": f"olha de novo em {m[2]}min"}


@line(r"Aguardando a chegada do ataque em ~(\d+)s", icon="bi-hourglass-split")
def _attack_coming(m, c):
    return {"text": "Esperando o ataque chegar", "note": f"em {time(m[1])}"}


@line(r"Nenhum combate em andamento", icon="bi-check-all")
def _no_fight(m, c):
    return {"text": "Nenhum combate em andamento", "note": "termina aqui"}


@line(r"Falha no monitor de combate: (.*)", icon="bi-eye-slash")
def _fight_unread(m, c):
    return {"text": "O combate não foi lido", "note": f"{why(m[1])} · tenta de novo"}
