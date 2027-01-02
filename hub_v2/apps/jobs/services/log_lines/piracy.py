"""Pirata Automático (17): missions, the place in the ranking and the special cycle."""

from __future__ import annotations

import re

from django.utils.html import format_html

from .engine import b, line, many, num, pct, place, res, time, why

FORT, RAID = "game/buildings/piratefortress.png", "game/pirate/PirateTrieme.png"


def _mission(level) -> dict:
    from apps.jobs.views.create import PIRACY_MISSIONS

    return next((item for item in PIRACY_MISSIONS if item["buildingLevel"] == int(level)), {})


def _named(level):
    return b(_mission(level).get("name") or f"nível {level}")


def _later(minutes) -> str:
    return time(int(minutes) * 60)


# --- missions -------------------------------------------------------------------------------------

@line(r"Lendo estado da fortaleza pirata na cidade (\d+)", image=FORT, level="debug")
def _reading(m, c):
    return {"text": "Lendo a fortaleza dos piratas", "note": place(c, m[1])}


@line(r"Aguardando (\d+)s antes de iniciar", icon="bi-hourglass", level="debug")
def _pause(m, c):
    return {"text": format_html("Espera {} antes de mandar o navio", time(m[1])), "note": "tempo sorteado"}


@line(r"Iniciando missão pirata nível (\d+)", icon="bi-arrow-right-short", level="debug")
def _sending(m, c):
    return {"text": format_html("Mandando o navio: {}", _named(m[1])), "note": f"missão nível {m[1]}"}


@line(r"Missão pirata iniciada \(nível (\d+)\)\. Reagendando em (\d+)s\. Total missões: (\d+)")
def _sent(m, c):
    found = _mission(m[1])
    gains = f"+{num(found['capturePoints'])} pontos" if found else ""
    return {"text": format_html("Navio no mar: {}", _named(m[1])), "note": " · ".join(filter(None, (gains, f"volta em {time(int(m[2]) - 60)}", f"missão nº {num(m[3])}"))),
            "image": found.get("localPic") or FORT, "tone": "good"}


@line(r"Missao pirata em andamento\. Navio retorna em (\d+)s", icon="bi-hourglass-split")
def _out(m, c):
    return {"text": "O navio ainda está numa missão", "note": f"volta em {time(m[1])}"}


@line(r"Nível da missão ajustado de (\d+) para (\d+) \(fortaleza nível (\d+)\)", icon="bi-arrow-down-short")
def _smaller(m, c):
    return {"text": format_html("Missão trocada para {}", _named(m[2])), "note": f"a fortaleza está no nível {m[3]}"}


@line(r"Missão nível (\d+) passaria da troca de período \(em (\d+) min\); mando a nível (\d+)", icon="bi-arrow-left-right")
def _fits(m, c):
    return {"text": format_html("Missão trocada para {}", _named(m[3])), "note": f"{_mission(m[1]).get('name') or 'a escolhida'} não terminaria antes da troca de período, em {_later(m[2])}"}


@line(r"Nenhuma missão termina antes da troca de período \(em (\d+) min\)", icon="bi-hourglass-split")
def _no_fit(m, c):
    return {"text": "Espera a troca de período para mandar o navio", "note": f"em {_later(m[1])}, nenhuma missão termina antes"}


@line(r"Missão nível (\d+), para o navio estar livre às (\S+)", icon="bi-arrow-left-right")
def _free_by(m, c):
    return {"text": format_html("Missão trocada para {}", _named(m[1])), "note": f"o navio precisa estar livre às {m[2]}"}


@line(r"Sem missão agora, para o assalto poder sair \(volto em (\d+)s\)", icon="bi-hourglass-split")
def _kept(m, c):
    return {"text": "Sem missão agora", "note": f"o navio fica guardado para o roubo, em {time(m[1])}"}


@line(r"Missão pirata não foi confirmada pelo jogo", icon="bi-question-circle")
def _unconfirmed(m, c):
    return {"text": "O jogo não confirmou a missão", "note": "tenta de novo na próxima vez"}


@line(r"Missão pirata falhou: (.+)", icon="bi-x-circle")
def _mission_failed(m, c):
    return {"text": "A missão não saiu", "note": f"{why(m[1])} · tenta de novo em 10min"}


@line(r"A fortaleza agora está em (.+) \(cidade (\d+)\), nível (\d+)", image=FORT)
def _moved(m, c):
    return {"text": format_html("A fortaleza agora está em {}", b(m[1] if not m[1].isdigit() else place(c, m[2]))),
            "note": (f"nível {m[3]} · " if m[3] != "0" else "") + "a pirataria segue por lá", "tone": "good"}


@line(r"A fortaleza está em obra na cidade (\d+); volto em (\d+) min", image=FORT)
def _being_built(m, c):
    return {"text": format_html("A fortaleza está em obra em {}", b(place(c, m[1]))), "note": f"volta em {_later(m[2])}"}


@line(r"Nenhuma cidade da conta tem a fortaleza dos piratas; volto em (\d+) min", image=FORT, calm=True)
def _no_fortress(m, c):
    return {"text": "Nenhuma cidade da conta tem a fortaleza dos piratas", "note": f"olha de novo em {_later(m[1])}"}


@line(r"A tela da fortaleza veio sem os dados; abrindo a cidade de novo(?: \((.+)\))?", icon="bi-arrow-clockwise")
def _unread(m, c):
    return {"text": "A tela da fortaleza veio sem os dados", "note": "abrindo a cidade de novo"}


@line(r"A tela da fortaleza continuou sem os dados(?: \((.+?)\))?; volto em (\d+) min", icon="bi-hourglass-split", calm=True)
def _still_unread(m, c):
    return {"text": "A tela da fortaleza continuou sem os dados", "note": " · ".join(filter(None, (m[1] and why(m[1]), f"tenta de novo em {m[2]}min")))}


@line(r"(.+?) não serve para fundar: (.+)", icon="bi-geo-alt")
def _town_lacks(m, c):
    return {"text": format_html("A colônia não sai de {}", b(m[1])), "note": m[2]}


@line(r"A página da fortaleza estava vencida", icon="bi-arrow-clockwise", level="debug")
def _old_page(m, c):
    return {"text": "A tela da fortaleza tinha vencido", "note": "abriu de novo e mandou a missão"}


@line(r"Captcha da pirataria não resolvido .*Falha seguida nº (\d+); reagendando em (\d+) min", icon="bi-image")
def _captcha(m, c):
    return {"text": "A imagem de verificação não foi aceita", "note": f"{m[1]}ª vez seguida · tenta de novo em {_later(m[2])}"}


@line(r"Captcha necessario na conversao de pontos", icon="bi-image")
def _captcha_convert(m, c):
    return {"text": "O jogo pediu a imagem de verificação para converter", "note": "tenta de novo em 5min"}


# --- ranking and conversion -----------------------------------------------------------------------

@line(r"Fase final do ranking \(vira em (\d+)h(\d+)\)", icon="bi-trophy")
def _final(m, c):
    return {"text": format_html("Fase final do ranking: {}", b("juntando pontos")), "note": f"acaba em {time(int(m[1]) * 3600 + int(m[2]) * 60)} · não converte até lá"}


@line(r"Lugar no ranking: (\d+)º(?: \(([\d.]+) pontos\))?, (juntando pontos|no lugar|acima do lugar)?", icon="bi-trophy")
def _place(m, c):
    where = {"juntando pontos": "ainda juntando pontos", "no lugar": "já está lá", "acima do lugar": "já passou"}.get(m[3] or "", "")
    return {"text": format_html("Quer ficar em {} no ranking", b(f"{m[1]}º")), "note": " · ".join(filter(None, (f"esse lugar está em {m[2]} pontos" if m[2] else "", where)))}


@line(r"Convertendo (\d+) pontos em (\d+) de tripulação \((\d+) min\)", icon="bi-people")
def _converting(m, c):
    return {"text": format_html("{} pontos viram {}", b(num(m[1])), b(f"{num(m[2])} de tripulação")), "note": f"pronto em {_later(m[3])}"}


@line(r"Convertidos (\d+) pontos → (\d+) força de tripulação \(total acumulado: (\d+)\)", icon="bi-people")
def _converted(m, c):
    return {"text": format_html("{} pontos viraram {}", b(num(m[1])), b(f"{num(m[2])} de tripulação")), "note": f"{num(m[3])} ao todo neste job", "tone": "good"}


@line(r"Convertendo (\d+)(?:/(\d+))? pontos (?:do ganho da missao \((\d+)%\)|de captura) em (\d+)", icon="bi-people", level="debug")
def _ordering(m, c):
    return {"text": format_html("Mandando converter {} pontos em {} de tripulação", num(m[1]), num(m[4])), "note": f"{pct(m[3])} do que a missão trouxe" if m[3] else ""}


@line(r"Sem ganho de missao confiavel", icon="bi-people", level="debug")
def _no_gain(m, c):
    return {"text": "Nada a converter agora", "note": "nenhuma missão terminou desde a última vez"}


@line(r"A conversão não entrou — o jogo tem (\d+) pontos", icon="bi-people")
def _not_in(m, c):
    return {"text": "A conversão não entrou", "note": f"a conta segue com {num(m[1])} pontos"}


@line(r"(?:A conversão não saiu|Conversao de pontos falhou)", icon="bi-people")
def _convert_failed(m, c):
    return {"text": "A conversão não saiu", "note": "tenta na próxima vez"}


@line(r"Falha ao (?:ler ranking da pirataria|salvar ranking pirata)", icon="bi-trophy")
def _no_ranking(m, c):
    return {"text": "O ranking da pirataria não foi lido desta vez", "note": "o resto segue"}


# --- raids ----------------------------------------------------------------------------------------

@line(r"Assalto em (.+?) \(([\d.]+ pontos|fora da lista)(?:, (.+?))?\)(?: (da colônia|da cidade))?; (?:chega em (\d+) min, )?volta em (\d+) min", image=RAID)
def _raid(m, c):
    notes = [f"chega em {_later(m[5])}" if m[5] else "", f"volta em {_later(m[6])}", f"sai {m[4]}" if m[4] else "", m[3] or ""]
    return {"text": format_html("Roubo a caminho: {}, {}", b(m[1]), b(m[2])), "note": " · ".join(filter(None, notes)), "tone": "good"}


@line(r"Assalto em (.+?): (?:trouxe ([\d.]+) pontos|(perdeu)|(ganhou))", image=RAID)
def _result(m, c):
    if m[2] and m[2] != "0":
        return {"text": format_html("Roubo em {}: {}", m[1], b(f"+{m[2]} pontos")), "tone": "good"}
    return {"text": format_html("Roubo em {}: {}", m[1], b("perdeu" if m[3] else "ganhou, sem pontos para levar")), "note": "a tripulação de lá era mais forte" if m[3] else ""}


@line(r"Assalto em (.+?) não saiu: (.+)", image=RAID)
def _raid_stayed(m, c):
    return {"text": format_html("O roubo em {} não saiu", b(m[1])), "note": m[2]}


@line(r"O assalto não saiu", image=RAID)
def _raid_refused(m, c):
    return {"text": "O roubo não saiu", "note": "o jogo não deixou"}


@line(r"Resultado do assalto em (.+?) não lido", image=RAID)
def _unread(m, c):
    return {"text": format_html("O resultado do roubo em {} ainda não foi lido", m[1]), "note": "tenta na próxima vez"}


@line(r"Assalto da colônia em andamento, volta em (\d+)s", image=RAID)
def _raid_out(m, c):
    return {"text": "O navio da colônia ainda está num roubo", "note": f"volta em {time(m[1])} · sem missão até lá"}


# --- colonies -------------------------------------------------------------------------------------

@line(r"Colônia a caminho de (\[\d+:\d+\])[.,] perto de (.+?) \(([\d.]+ pontos|fora da lista)\); chega em (\d+) min(?:, saindo de (.+))?", icon="bi-geo-alt")
def _colony(m, c):
    return {"text": format_html("Colônia nova a caminho de {}", b(m[1])), "note": f"perto de {m[2]}, {m[3]}" + (f" · saiu de {m[5]}" if m[5] else "") + f" · chega em {_later(m[4])}", "tone": "good"}


@line(r"Colônia perto de (.+?) fundada \(cidade", icon="bi-geo-alt")
def _founded(m, c):
    return {"text": format_html("Colônia perto de {} fundada", b(m[1])), "tone": "good"}


@line(r"Colônia perto de (.+?): ainda não apareceu", icon="bi-geo-alt", level="debug")
def _not_yet(m, c):
    return format_html("A colônia perto de {} ainda não chegou", m[1])


@line(r"Colônia perto de (.+?): fortaleza nível (\d+) de (\d+)(?:, a próxima em (\d+) min)?(?: \((.+)\))?", image=FORT)
def _fortress(m, c):
    return {"text": format_html("Colônia perto de {}: fortaleza {} de {}", m[1], b(m[2]), m[3]), "note": " · ".join(filter(None, (f"próximo nível em {_later(m[4])}" if m[4] else "", m[5] or "")))}


@line(r"Colônia perto de (.+?): (?:agora se chama '(.+)'|o jogo não aceitou o nome '(.+)')", icon="bi-pencil")
def _colony_named(m, c):
    if m[3]:
        return {"text": format_html("O jogo não aceitou o nome {}", b(m[3])), "note": f"a colônia perto de {m[1]} fica com o que tem"}
    return {"text": format_html("A colônia perto de {} agora se chama {}", m[1], b(m[2])), "tone": "good"}


@line(r"Recursos para a colônia perto de (.+?): ([\d.]+) de madeira e ([\d.]+) de mármore, de (.+); chegam em ([\d.]+) min", image="game/units/barco_mercante.png")
def _goods_sent(m, c):
    return {"text": format_html("{} e {} para a colônia", res("wood", m[2]), res("marble", m[3])),
            "note": f"perto de {m[1]} · de {m[4]} · chegam em {_later(m[5].replace('.', ''))}", "tone": "good"}


@line(r"Recursos de (.+) para a colônia não saíram: (.+)", image="game/units/barco_mercante.png")
def _goods_stayed(m, c):
    return {"text": format_html("Os recursos de {} para a colônia não saíram", b(m[1])), "note": why(m[2])}


@line(r"Colônia: armazém nível (\d+) em obra, pronto em (\d+) min", image="game/buildings/warehouse.png")
def _colony_store(m, c):
    return {"text": format_html("Armazém da colônia sobe para o {}", b(m[1])), "note": f"para caber o que a fortaleza pede · pronto em {_later(m[2])}"}


@line(r"Reservas de construção não lidas, nada sai agora", image="game/units/barco_mercante.png")
def _holds_unread(m, c):
    return {"text": "Os recursos da colônia esperam", "note": "as reservas das obras não foram lidas agora"}


@line(r"(\d+) mercantes livres: (a colônia que esperava barcos sai agora|os recursos da colônia saem agora)", image="game/units/barco_mercante.png")
def _ships_free(m, c):
    return {"text": b(many(m[1], "barco mercante livre", "barcos mercantes livres")), "note": m[2]}


@line(r"Colônia perto de (.+?) não saiu: (.+)", icon="bi-geo-alt")
def _colony_stayed(m, c):
    return {"text": format_html("A colônia perto de {} não saiu", b(m[1])), "note": why(m[2])}


@line(r"Colônia perto de (.+?): fortaleza demolida", image=FORT)
def _razed(m, c):
    return {"text": format_html("Fortaleza da colônia perto de {} demolida", b(m[1])), "note": "ninguém assalta a conta por ela", "tone": "good"}


@line(r"Colônia perto de (.+?): fortaleza não demolida, nível (\d+) \((.+)\)", image=FORT)
def _not_razed(m, c):
    return {"text": format_html("A fortaleza da colônia perto de {} continua de pé, no nível {}", b(m[1]), m[2]), "note": f"{m[3]} · o próximo roubo espera"}


@line(r"Colônia perto de (.+?): o abandono está no job", icon="bi-geo-alt")
def _leaving(m, c):
    return {"text": format_html("A colônia perto de {} vai ser abandonada", m[1]), "note": "pelo job Abandonar Colônia"}


@line(r"Colônia abandonada: o ciclo continua agora", icon="bi-geo-alt")
def _left(m, c):
    return {"text": "Colônia abandonada", "note": "procura o próximo jogador agora", "tone": "good"}


@line(r"(\d+) trabalhadores deixaram a coleta", icon="bi-person-down")
def _lent(m, c):
    return {"text": many(m[1], "trabalhador saiu da coleta", "trabalhadores saíram da coleta"), "note": "vão fundar a colônia"}


@line(r"(\d+) trabalhadores voltaram para a coleta(?:, faltam (\d+))?", icon="bi-person-up")
def _returned(m, c):
    return {"text": many(m[1], "trabalhador voltou para a coleta", "trabalhadores voltaram para a coleta"), "note": f"faltam {num(m[2])}" if m[2] else ""}


@line(r"SEGURANÇA: a cidade \S+ não é uma colônia temporária", icon="bi-shield-x")
def _guard(m, c):
    return {"text": "Abandono recusado: essa cidade não é uma colônia temporária", "note": "nada foi feito"}


@line(r"Abandono da colonia falhou por enquanto", icon="bi-geo-alt")
def _leave_failed(m, c):
    return {"text": "O abandono da colônia ainda não foi aceito", "note": "tenta de novo"}


@line(r"A cidade (\d+) não abriu|A cidade principal não abriu", icon="bi-geo-alt")
def _closed(m, c):
    return {"text": format_html("{} não abriu no jogo", place(c, m[1]) if m[1] else "A cidade principal"), "note": "tenta na próxima vez"}


# --- cycle and plan -------------------------------------------------------------------------------

@line(r"Ciclo especial: o hub não (?:respondeu|registrou)", icon="bi-cloud-slash")
def _hub(m, c):
    return {"text": "O IkaHub não respondeu sobre os roubos", "note": "tenta na próxima vez"}


@line(r"Ciclo especial: (.+)", icon="bi-exclamation-triangle")
def _cycle(m, c):
    return {"text": "Um passo dos roubos não deu certo", "note": m[1]}


@line(r"Plano do mês: assalto em (.+?) saiu da fortaleza", image=RAID)
def _plan_raid(m, c):
    return {"text": format_html("Plano do mês: roubo a caminho de {}", b(m[1])), "tone": "good"}


@line(r"SEGURANCA: o plano pediu assalto em (.+?), do mesmo lobby", icon="bi-shield-check")
def _plan_guard(m, c):
    return {"text": format_html("Roubo em {} recusado", b(m[1])), "note": "é uma conta do mesmo lobby"}


@line(r"Plano do mês: ([^—;(]+)(?:[—;] |\()?(.*)", icon="bi-calendar-check")
def _plan(m, c):
    return {"text": f"Plano do mês: {m[1].strip()}", "note": m[2].rstrip(")")}


# --- what seldom happens --------------------------------------------------------------------------

@line(r"Verificando loot pirata", image=FORT, level="debug")
def _looking(m, c):
    return "Abrindo a fortaleza"


@line(r"Fortaleza pirata — pontos: (\d+), missao ativa: (\w+) \((\d+)s", image=FORT)
def _fortress_read(m, c):
    return {"text": format_html("{} na fortaleza", b(many(m[1], "ponto", "pontos"))), "note": f"missão volta em {time(m[3])}" if m[2] == "True" else "nenhuma missão fora"}


@line(r"city_id nao fornecido|Coleta pirata falhou: (.*)", image=FORT)
def _not_collected(m, c):
    return {"text": "A fortaleza não foi lida" if m[1] else "Falta escolher a cidade da fortaleza", "note": why(m[1]) if m[1] else ""}
