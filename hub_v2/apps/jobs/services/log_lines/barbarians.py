"""Roubar Bárbaros (19). Every line starts with the number of the island; it is told by its coordinates."""

from __future__ import annotations

import re

from django.utils.html import format_html

from .engine import amounts, b, island, line, many, num, place, res, time, troops, why

VILLAGE, SHIP, FIGHT = "bi-houses", "game/units/barco_mercante.png", "bi-shield-shaded"
AT = r"Ilha (\d+): "


def _notes(*parts) -> str:
    return " · ".join(str(part) for part in parts if part)


def _forecast(text) -> str:
    """"vitória em 7 rodadas, moral final 55%, perdas 168" -> what the simulator expects, or "" when it knows nothing."""
    found = re.search(r"(?:(vitória|derrota) em )?(\d+) rodadas, moral final (\S+?)%, perdas (\d+)", text or "")
    if not found:
        return ""
    return f"{found[1] or 'vitória'} em {many(found[2], 'rodada', 'rodadas')}, perde {many(found[4], 'unidade', 'unidades')}"


def _goods(text) -> str:
    return amounts(" ".join(f"{name}={amount}" for amount, name in re.findall(r"([\d.]+) ([a-zá-ú]+)", text or "")))


# --- the round ------------------------------------------------------------------------------------

@line(r"Próxima olhada em (\d+) min (\d+) s", icon="bi-clock", level="debug")
def _next(m, c):
    return f"Olha de novo em {time(int(m[1]) * 60 + int(m[2]))}"


@line(AT + r"tropas/mercantes em movimento: (.+?)\. Espero chegarem", image=SHIP)
def _moving(m, c):
    found = re.findall(r"(voltando|indo) \(chega (\d\d:\d\d)\S*, faltam (\d+) min\)", m[2])
    going = {way for way, _, _ in found}
    what = "Tropas e mercantes voltando" if going == {"voltando"} else "Tropas e mercantes a caminho" if going == {"indo"} else "Tropas e mercantes em viagem"
    return {"text": what, "note": _notes(island(c, m[1]), f"os últimos chegam em {time(max(int(left) for _, _, left in found) * 60)}" if found else "")}


@line(AT + r"só as tropas voltando", icon=VILLAGE)
def _collect_now(m, c):
    return {"text": "Os mercantes já voltaram, o que sobrou pode ser coletado", "note": island(c, m[1])}


@line(AT + r"vila nível (\d+) fora da faixa (\d+)-(\d+)", icon=VILLAGE)
def _out_of_range(m, c):
    wanted = f"nível {m[3]}" if m[3] == m[4] else f"nível {m[3]} a {m[4]}"
    return {"text": format_html("A vila está no nível {}, fica de fora", b(m[2])), "note": _notes(island(c, m[1]), f"o job ataca {wanted}")}


@line(AT + r"vila nível (\d+), acima do nível do farm \((\d+)\)", icon=VILLAGE)
def _above(m, c):
    return {"text": format_html("A vila está no nível {}, espera ela cair", b(m[2])), "note": _notes(island(c, m[1]), f"compensa atacar no {m[3]}")}


@line(AT + r"a vila caiu do nível (\d+) para o (\d+)", icon=VILLAGE)
def _fell(m, c):
    return {"text": format_html("A vila caiu do nível {} para o {}", m[2], b(m[3])), "note": island(c, m[1])}


@line(AT + r"vila em reconstrução \(nível (\d+)\)(?:, ([\d.]+) recursos)?", icon=VILLAGE)
def _rebuilding(m, c):
    return {"text": "A vila está sendo reconstruída", "note": _notes(island(c, m[1]), f"nível {m[2]}", f"ainda tem {m[3]} recursos" if m[3] else "")}


@line(AT + r"sem vila de bárbaros visível", icon=VILLAGE)
def _no_village(m, c):
    return {"text": "Nenhuma vila de bárbaros à vista", "note": _notes(island(c, m[1]), "a conta precisa ter cidade lá")}


@line(AT + r"batalha em andamento contra a vila nível (\d+)", icon=FIGHT)
def _fighting(m, c):
    return {"text": format_html("Batalha em andamento contra a vila nível {}", b(m[2])), "note": island(c, m[1])}


# --- the attack -----------------------------------------------------------------------------------

@line(AT + r"ataque à vila nível (\d+) \(tem ([\d.]+) recursos e ([\d.]+) de ouro\) saindo de (\S+) com (.+?) \(([^()]*)\) e (\d+) mercantes \(de (\S+) livres\)\.(?: Defensores: (.+?)\.)?", icon=VILLAGE)
def _attack(m, c):
    rows = [["Tropas", troops(m[6])], ["Mercantes", f"{m[8]} de {m[9]} livres" if m[9].isdigit() else m[8]]]
    if m[10]:
        rows.append(["Defensores", troops(m[10])])
    rows.append(["Na vila", format_html("{} recursos {}", m[3], res("gold", m[4]))])
    if _forecast(m[7]):
        rows.append(["Simulador", _forecast(m[7])])
    return {"text": format_html("Atacou a vila nível {} saindo de {}", b(m[2]), b(place(c, m[5]))), "note": island(c, m[1]), "table": {"head": ["Ataque", ""], "rows": rows}, "tone": "good"}


@line(AT + r"2ª onda logo atrás: (.+?) \((\d+) mercantes\)", icon=FIGHT)
def _second(m, c):
    return {"text": format_html("Segunda onda saiu logo atrás: {}", troops(m[2])), "note": "entra na batalha como reforço"}


@line(AT + r"2ª onda não saiu \((.*)\); ", icon=FIGHT)
def _no_second(m, c):
    return {"text": "A segunda onda não saiu", "note": _notes(why(m[2]), "a batalha segue sem ela")}


@line(AT + r"a vila nível (\d+) tem ([\d.]+) recursos; precisa de (\d+) mercantes e há (\d+) livres", image=SHIP)
def _few_ships(m, c):
    return {"text": format_html("Esperando barcos: {} livres de {}", b(m[5]), m[4]), "note": _notes(island(c, m[1]), f"a vila tem {m[3]} recursos")}


@line(AT + r"tropas insuficientes em (\S+) para o nível (\d+)", icon=FIGHT)
def _few_troops(m, c):
    return {"text": format_html("{} não tem tropas para o nível {}", b(place(c, m[2])), b(m[3])), "note": island(c, m[1])}


@line(AT + r"pelo simulador, as tropas de agora não vencem a vila nível (\d+) \((.+?)\)\. Sigo", icon=FIGHT)
def _would_lose(m, c):
    return {"text": format_html("As tropas de agora não vencem a vila nível {}", b(m[2])), "note": _notes(island(c, m[1]), "pelo simulador" if m[3] == "perderia" else m[3])}


@line(AT + r"as tropas de (\S+) não vencem a vila nível (\d+); levando de (\S+) o que o simulador pediu \+ \d+%: (.+?) \(chegam às (.+?)\)", icon="bi-arrow-left-right")
def _supplied(m, c):
    return {"text": format_html("{} → {}: {}", b(place(c, m[4])), b(place(c, m[2])), troops(m[5])), "note": _notes(f"falta tropa para o nível {m[3]}", f"chegam às {m[6]}")}


@line(AT + r"não consegui levar tropas de (\S+) para (\S+) \((.*)\)", icon="bi-arrow-left-right")
def _not_supplied(m, c):
    return {"text": format_html("As tropas de {} não saíram para {}", b(place(c, m[2])), b(place(c, m[3]))), "note": why(m[4])}


@line(AT + r"tropas a caminho de (\S+) \(chegam às (.+?)\)", icon="bi-arrow-left-right")
def _supplies_coming(m, c):
    return {"text": format_html("Esperando as tropas chegarem em {}", b(place(c, m[2]))), "note": f"chegam às {m[3]} · ataca depois"}


@line(AT + r"nenhuma cidade escolhida para atacar", icon="bi-gear")
def _no_city(m, c):
    return {"text": "Falta escolher a cidade que ataca", "note": island(c, m[1])}


@line(r"Escolha ao menos uma ilha", icon="bi-gear")
def _no_island(m, c):
    return {"text": "Falta escolher a ilha", "note": "edite o job"}


@line(AT + r"(?:simulador indisponível \((.*)\)|o simulador ainda não conhece (.+?); |a tabela de defesa da vila)", icon="bi-question-circle")
def _blind(m, c):
    reason = why(m[2]) if m[2] else f"o simulador não conhece {m[3]}" if m[3] else "a tela não mostrou quem defende"
    return {"text": "Não ataca sem saber o resultado", "note": _notes(island(c, m[1]), reason)}


# --- the battle -----------------------------------------------------------------------------------

@line(AT + r"batalha na rodada (\d+); sem reforço que melhore(?: \(simulador: (.*)\))?", icon=FIGHT)
def _round(m, c):
    return {"text": format_html("Batalha na rodada {}, reforço não ajudaria", b(m[2])), "note": _notes(island(c, m[1]), f"simulador: {_forecast(m[3])}" if _forecast(m[3]) else "")}


@line(AT + r"Batalha contra a vila nível (\S+) \(ilha \d+\) na rodada (\d+)\. Sem reforço: (.+?)\. Reforço enviado de (\S+): (.+?)\. Com ele: (.+?)\.$", icon=FIGHT)
def _reinforced(m, c):
    rows = [["Sem reforço", _forecast(m[4]) or m[4]], ["Com reforço", _forecast(m[7]) or m[7]]]
    return {"text": format_html("Reforço de {}: {}", b(place(c, m[5])), troops(m[6])), "note": _notes(island(c, m[1]), f"nível {m[2]}, rodada {m[3]}"), "table": {"head": ["Simulador", ""], "rows": rows}}


@line(AT + r"(?:o reforço não saiu|aviso do reforço no Telegram falhou|não consegui avaliar a batalha em andamento) \((.*)\)", icon=FIGHT)
def _no_reinforcement(m, c):
    what = "O reforço não saiu" if "não saiu" in m[0] else "O aviso do reforço não chegou no Telegram" if "Telegram" in m[0] else "A batalha não foi avaliada desta vez"
    return {"text": what, "note": _notes(island(c, m[1]), why(m[2]))}


@line(AT + r"a vila está em batalha, mas não achei a batalha", icon=FIGHT)
def _battle_lost(m, c):
    return {"text": "A batalha não apareceu na lista de combates", "note": island(c, m[1])}


@line(AT + r"batalha nível (\d+): (vitória|derrota) em (\d+) rodadas, moral (\S+)% → (\S+)%, perdas: (.+?)(?:\. Moral: (.*))?\.$", icon=FIGHT)
def _result(m, c):
    won = m[3] == "vitória"
    lost = "sem perdas" if m[7] == "nenhuma" else format_html("perdeu {}", troops(m[7]))
    note = format_html("{} · {} · {}{}", island(c, m[1]), many(m[4], "rodada", "rodadas"), lost, "" if "None" in (m[5], m[6]) else f" · moral de {m[5]}% a {m[6]}%")
    return {"text": format_html("{} contra a vila nível {}", b("Vitória" if won else "Derrota"), b(m[2])), "note": note, "level": "" if won else "warn", "tone": "good" if won else ""}


@line(AT + r"o ataque ao nível (\d+) voltou antes da batalha", icon=FIGHT)
def _came_back(m, c):
    return {"text": "O ataque voltou antes da batalha", "note": _notes(island(c, m[1]), f"nível {m[2]}")}


@line(AT + r"(?:não achei o relatório da última batalha|nenhum relatório da batalha abriu.*?); (?:sigo sem ele|refaço as perdas estimadas pelo simulador para este ataque: (.+?)\.$)", icon="bi-file-earmark-x")
def _no_report(m, c):
    return {"text": "O relatório da batalha não foi lido", "note": format_html("{} · repõe o que o simulador previu: {}", island(c, m[1]), troops(m[2])) if m[2] else island(c, m[1])}


# --- the loot -------------------------------------------------------------------------------------

@line(AT + r"vila destruída com ([\d.]+) recursos; coleta com (\d+) mercantes", image=SHIP)
def _collect(m, c):
    return {"text": format_html("{} saíram para coletar {} recursos", many(m[3], "mercante", "mercantes"), b(m[2])), "note": island(c, m[1]), "tone": "good"}


@line(AT + r"os mercantes voltam com ([\d.]+) recursos(?: e [\d.]+ de ouro)? \((.*)\)", image=SHIP)
def _loot(m, c):
    return {"text": format_html("Saque a caminho de casa: {}", _goods(m[3])), "note": island(c, m[1]), "tone": "good"}


@line(AT + r"([\d.]+) recursos na vila, mas ela volta em (\d+) min", icon=VILLAGE)
def _no_time(m, c):
    return {"text": format_html("Sobraram {} recursos, não dá tempo de coletar", b(m[2])), "note": _notes(island(c, m[1]), f"a vila volta em {time(int(m[3]) * 60)}")}


# --- the losses made again ------------------------------------------------------------------------

@line(AT + r"refazendo as perdas no quartel de (\S+): (.+)\.$", image="game/buildings/barracks.png")
def _retrain(m, c):
    return {"text": format_html("Repondo as perdas em {}: {}", b(place(c, m[2])), troops(m[3])), "note": island(c, m[1])}


@line(AT + r"refazendo em (.+?) o que não coube em (\S+): (.+?) \(vão", image="game/buildings/barracks.png")
def _retrain_else(m, c):
    return {"text": format_html("Repondo o resto em {}: {}", b(c.city(m[2]) or ("outra cidade" if m[2].isdigit() else m[2])), troops(m[4])), "note": f"não coube em {place(c, m[3])}"}


@line(AT + r"levando para o exército em (\S+) o que ficou pronto em (\S+): (.+)\.$", icon="bi-arrow-left-right")
def _gathered(m, c):
    return {"text": format_html("{} → {}: {}", b(place(c, m[3])), b(place(c, m[2])), troops(m[4])), "note": "ficaram prontos"}


@line(AT + r"não deu para refazer (.+?): (\S+) cidadãos livres", image="game/buildings/barracks.png")
def _no_citizens(m, c):
    return {"text": format_html("Não deu para repor {}", troops(m[2])), "note": _notes(island(c, m[1]), f"{num(m[3])} cidadãos livres" if m[3].isdigit() else "", "faltam cidadãos ou recursos")}


@line(AT + r"(?:não consegui refazer as perdas \((.+?)\): (.*)|não treinei em (\S+) \((.*)\)|não consegui levar (.+?) de (\S+) \((.*)\)|sem quartel encontrado em (\S+))", image="game/buildings/barracks.png")
def _not_retrained(m, c):
    if m[8] and not m[9]:
        return {"text": format_html("{} não saíram de {}", troops(m[6]), b(place(c, m[7]))), "note": why(m[8])}
    if m[9]:
        return {"text": format_html("{} não tem quartel para repor as perdas", b(place(c, m[9])))}
    return {"text": "As perdas não foram repostas" if m[2] else format_html("{} não treinou", b(place(c, m[4]))), "note": why(m[3] or m[5])}


# --- what the game did not show -------------------------------------------------------------------

@line(r"Não consegui ler (o quartel|a prefeitura) de (\S+) \((.*)\)", icon="bi-eye-slash")
def _unread_building(m, c):
    return {"text": format_html("Não leu {} de {}", m[1], b(place(c, m[2]))), "note": why(m[3])}


@line(AT + r"(?:movimentos não abriram|tela de ataque não abriu para medir a viagem|relatórios não abriram|tela da vila não abriu) \((.*)\)", icon="bi-eye-slash")
def _unread(m, c):
    what = {"mov": "Os movimentos não abriram", "tela de": "A tela de ataque não abriu", "rel": "Os relatórios não abriram", "tela da": "A tela da vila não abriu"}
    after = m.string.split(": ", 1)[1]
    return {"text": next(text for start, text in what.items() if after.startswith(start)), "note": _notes(island(c, m[1]), why(m[2]))}


@line(r"(?:Falha ao ler tropas disponíveis|Reservas de tropas não lidas|Ilhas da conta não lidas)", icon="bi-eye-slash")
def _unread_account(m, c):
    return {"text": {"F": "As tropas não foram lidas", "R": "As reservas de tropas não foram lidas", "I": "As ilhas da conta não foram lidas"}[m[0][0]], "note": "usa o que está no job" if m[0][0] != "F" else ""}


@line(AT + r"movimento lido ", icon="bi-braces", level="debug")
def _raw_movement(m, c):
    return {"text": "Movimento lido no jogo", "note": "detalhes em Texto original"}


@line(r"\[só conferir\] (Nada foi enviado)?", icon="bi-eye", level="debug")
def _dry(m, c):
    return {"text": "Só conferiu, nada foi enviado" if m[1] else "Leitura de conferência", "note": "" if m[1] else "detalhes em Texto original"}


@line(r"Bárbaros: erro inesperado: (.*)", icon="bi-x-circle")
def _broke(m, c):
    return {"text": "Esta rodada parou no meio", "note": why(m[1])}


@line(AT + r"(.+?)\.?$", icon="bi-info-circle")
def _other(m, c):
    """What the attack itself refused (an ActionError of the game), already written for people."""
    return {"text": why(m[2])[:1].upper() + why(m[2])[1:], "note": island(c, m[1])}
