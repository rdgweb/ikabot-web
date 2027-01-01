"""Gerenciar Treino Militar (1005)."""

from __future__ import annotations

import re

from django.utils.html import format_html

from .engine import b, dur, line, many, num, time, why

PLACES = {"barracks": ("quartel", "game/buildings/barracks.png"), "shipyard": ("estaleiro", "game/buildings/shipyard.png")}
ARMY = "bi-people-fill"


def told(units) -> str:
    """"Hoplita x1112" -> "Hoplita ×1.112"."""
    return re.sub(r" x(\d+)", lambda m: f" ×{num(m[1])}", units)


@line(r"Posicao (\w+) detectada", icon="bi-geo", level="debug")
def _found(m, c):
    return f"Achou o {PLACES.get(m[1], (m[1],))[0]}"


@line(r"Snapshot militar atualizado com guarnicao real", icon="bi-check-lg", level="debug")
def _read(m, c):
    return "Guarnição lida no jogo"


@line(r"Snapshot militar nao atualizado|.*[Ee]rro ao buscar guarnicao", icon="bi-cloud-slash")
def _unread(m, c):
    return {"text": "A guarnição não foi lida no jogo", "note": "usa a última leitura"}


@line(r"(.+?): erro ao buscar fila de treino|Fila de treino nao enviada", icon="bi-cloud-slash")
def _queue_unread(m, c):
    return {"text": format_html("A fila de treino de {} não foi lida", m[1]) if m[1] else "A fila de treino não foi atualizada no painel", "note": "segue sem ela nesta vez"}


@line(r"(\d+) cidade\(s\) no alvo", icon="bi-check-lg")
def _on_target(m, c):
    return {"text": many(m[1], "cidade com as tropas pedidas", "cidades com as tropas pedidas"), "tone": "good"}


@line(r"Guarnição já no alvo — próxima verificação em (\d+)min", icon="bi-check-lg")
def _at_target(m, c):
    return {"text": "A cidade já tem as tropas pedidas", "note": f"confere em {time(int(m[1]) * 60)}", "tone": "good"}


@line(r"Sistema equilibrado -- proxima verificacao em (\d+)min", icon="bi-check-lg")
def _balanced(m, c):
    return {"text": "Nada a treinar agora", "note": f"confere em {time(int(m[1]) * 60)}", "tone": "good"}


@line(r"Fila de treino detectada -- proxima verificacao em (.+)", icon="bi-hourglass-split")
def _busy(m, c):
    return {"text": "Há treino em andamento", "note": f"confere em {dur(m[1])}"}


@line(r"Sistema aguardando conclusao da fila", icon="bi-hourglass-split", level="debug")
def _waiting(m, c):
    return "Espera o treino terminar"


# --- orders ---------------------------------------------------------------------------------------

@line(r"Treinando: (.+)", icon=ARMY, level="debug")
def _ordering(m, c):
    return format_html("Mandando treinar {}", told(m[1]))


@line(r"Treino iniciado: (.+)", icon=ARMY)
def _started(m, c):
    return {"text": format_html("Treino começou: {}", b(told(m[1]))), "tone": "good"}


@line(r"(.+?): treinando (.+?)( a mais para redistribuir depois)?$", icon=ARMY)
def _city(m, c):
    return {"text": format_html("{} treina {}", b(m[1]), b(told(m[2]))), "note": "parte vai para outras cidades" if m[3] else "", "tone": "good"}


@line(r"(.+?): (?:nada cabe agora|cabe (.+?) agora); para (.+) faltam (.+?) -- o resto vai para outra cidade", icon="bi-person-dash")
def _no_room(m, c):
    fits = format_html("{} treina só {}", b(m[1]), told(m[2])) if m[2] else format_html("{} não consegue treinar agora", b(m[1]))
    return {"text": fits, "note": f"para {told(m[3])} faltam {m[4]} · tenta em outra cidade"}


@line(r"Nenhuma cidade tem cidadaos/recursos livres para (.+?) agora", icon="bi-person-dash", calm=True)
def _nowhere(m, c):
    return {"text": format_html("Nenhuma cidade pode treinar {} agora", b(told(m[1]))), "note": "faltam cidadãos ou recursos · tenta na próxima vez"}


@line(r"Para (.+) faltam (.+?) -- completa na proxima verificacao|Faltam (.+?)(?: \(falta (.+?)\))? -- completa na proxima", icon="bi-person-dash")
def _rest(m, c):
    units, lack = m[1] or m[3], m[2] or m[4]
    return {"text": format_html("Ainda falta treinar {}", b(told(units))), "note": " · ".join(filter(None, (f"faltam {lack}" if lack else "", "completa na próxima vez")))}


@line(r"(?:(.+?): )?[oO] jogo nao aceitou (.+?) -- (?:a fila|tenta)[^(|]*(?:\(faltam (.+?)\))?(?: \| resposta do jogo: (.+))?", icon="bi-x-circle")
def _refused(m, c):
    where = format_html(" em {}", b(m[1])) if m[1] else ""
    return {"text": format_html("O jogo não aceitou o treino{}", where), "note": " · ".join(filter(None, (told(m[2]), f"faltam {m[3]}" if m[3] else "", m[4] or "")))}


@line(r"(.+?): pedido recusado pelo jogo há pouco; tenta de novo em (.+)", icon="bi-hourglass-split")
def _refused_before(m, c):
    return {"text": format_html("{} espera para tentar de novo", b(m[1])), "note": f"o jogo recusou há pouco · em {dur(m[2])}"}


@line(r"Ja treinado ou na fila para cobrir a falta \(.*?\): (.+)", icon="bi-check-lg")
def _covered(m, c):
    return {"text": format_html("Já treinados ou na fila: {}", told(m[1])), "note": "falta chegarem nas cidades"}


@line(r"(.+?): sem (barracks|shipyard) -- pode receber", icon="bi-dash", level="debug")
def _no_building(m, c):
    return {"text": format_html("{} não tem {}", m[1], PLACES[m[2]][0]), "note": "recebe de outras cidades"}


@line(r"(.+?): deficit restante sem (\w+) para treinar", icon="bi-person-dash")
def _stuck(m, c):
    return {"text": format_html("Ainda falta tropa em {}", b(m[1])), "note": f"não tem {PLACES.get(m[2], (m[2],))[0]} e as outras cidades não têm sobra"}


@line(r"(.+?): deficit sem \w+; treinando excedente em (.+?) para redistribuir depois \| (.+)", icon=ARMY)
def _for_other(m, c):
    return {"text": format_html("{} treina {} para {}", b(m[2]), b(told(m[3])), b(m[1])), "tone": "good"}


@line(r"Nenhum (\w+) encontrado na cidade (\d+)", icon="bi-geo")
def _no_place(m, c):
    return format_html("A cidade não tem {}", PLACES.get(m[1], (m[1],))[0])


@line(r"Cidade (\d+) ocupada -- custo dobrado", icon="bi-exclamation-triangle")
def _occupied(m, c):
    return {"text": "A cidade está ocupada", "note": "treinar custa o dobro"}


@line(r"Reposição já coberta|Nenhuma unidade para treinar", icon="bi-check-lg")
def _nothing(m, c):
    return "Nada a treinar agora"


@line(r"Reposição do saque aguarda recursos no quartel", icon="bi-hourglass-split")
def _after_raid(m, c):
    return {"text": "A reposição do saque espera recursos", "note": "faltam no quartel"}


@line(r"Distribuicao concluida: (.+)", icon="bi-check-all")
def _complete(m, c):
    return {"text": format_html("Treino completo: {}", b(told(m[1]))), "tone": "good"}


@line(r"Treino enviado, mas a fila nao foi lida|(.+?): treino iniciado, mas ETA", icon="bi-question-circle", calm=True)
def _sent_blind(m, c):
    return {"text": "O treino foi pedido, mas a fila não foi lida", "note": "confere na próxima vez"}


@line(r"(.+?): treino (?:falhou|nao enviado)", icon="bi-x-circle")
def _city_failed(m, c):
    return {"text": format_html("O treino em {} não saiu", b(m[1])), "note": "tenta na próxima vez"}


@line(r"Ciclo do Manter interrompido|Manter continua: nova tentativa em (\d+) min", icon="bi-exclamation-triangle")
def _interrupted(m, c):
    return {"text": "A rodada parou no meio", "note": f"tenta de novo em {time(int(m[1]) * 60)}" if m[1] else ""}


# --- between cities -------------------------------------------------------------------------------

@line(r"Job 1202 criado para redistribuir: (.+?) -> (.+?) \| (.+)", icon="bi-arrow-left-right")
def _move(m, c):
    return {"text": format_html("Tropas pedidas {} → {}", b(m[1]), b(m[2])), "note": told(m[3]), "tone": "good"}


@line(r"Job 13 criado para capturar movimentos", icon="bi-water", level="debug")
def _watch(m, c):
    return "Vai ler os movimentos quando as tropas saírem"


@line(r"(\d+) redistribuição\(ões\) agendada\(s\)", icon="bi-arrow-left-right")
def _moves(m, c):
    return {"text": many(m[1], "envio de tropas pedido", "envios de tropas pedidos"), "note": "confere o que ainda falta"}


@line(r"Transferencia \d+->\d+ falhou", icon="bi-arrow-left-right")
def _move_failed(m, c):
    return {"text": "Um envio de tropas não saiu", "note": "tenta na próxima vez"}


@line(r"Excedente: (.+?) -> exército principal (.+?) \| (.+)", icon="bi-arrow-left-right")
def _surplus(m, c):
    return {"text": format_html("Sobra vai de {} para {}", b(m[1]), b(m[2])), "note": told(m[3]), "tone": "good"}


@line(r"Excedente: dispensando em (.+?) \(menos de (\d+)% do alvo\) \| (.+)", icon="bi-person-x")
def _dismiss(m, c):
    return {"text": format_html("Sobra dispensada em {}: {}", b(m[1]), b(told(m[3]))), "note": f"era menos de {m[2]}% do pedido"}


@line(r"Excedente: (.+)", icon="bi-arrow-left-right")
def _surplus_stays(m, c):
    why = "nenhuma cidade com Mercado Negro" if "Mercado Negro" in m[1] else "não há cidade com o exército principal" if "exército principal" in m[1] else ""
    return {"text": "A sobra de tropas ficou onde está", "note": why}


# --- what seldom happens --------------------------------------------------------------------------

@line(r"Nenhuma das cidades escolhidas tem (barracks|shipyard|.+)|Nenhuma cidade escolhida oferece (.+?) -- fica fora|Nenhuma cidade selecionada", icon="bi-gear")
def _none_has(m, c):
    if m[2]:
        return {"text": format_html("Nenhuma cidade escolhida treina {}", b(m[2])), "note": "fica de fora"}
    return {"text": f"Nenhuma cidade escolhida tem {({'barracks': 'Quartel', 'shipyard': 'Estaleiro'}).get(m[1], m[1])}" if m[1] else "Falta escolher a cidade", "note": "nada foi treinado"}


@line(r"Unidades indisponíveis no quartel: (.+)", icon="bi-lock")
def _locked(m, c):
    return {"text": format_html("O quartel não treina {}", b(m[1])), "note": "falta pesquisa ou nível"}


@line(r"(.+?): (?:barracks|shipyard|\S+) nao lido -- fica fora desta rodada \((.*)\)", icon="bi-eye-slash")
def _unread_city(m, c):
    return {"text": format_html("{} fica fora desta rodada", b(m[1])), "note": why(m[2])}


@line(r"Nao foi possivel criar job 13", icon="bi-water")
def _no_movements(m, c):
    return {"text": "A leitura dos movimentos não foi pedida"}


@line(r"(?:Treino(?: multi-cidade)?|Distribuicao) falhou: (.*)|Falha ao obter sessao de jogo: (.*)", icon="bi-x-circle")
def _training_failed(m, c):
    return {"text": "Não conseguiu entrar no jogo" if m[2] else "O treino não foi feito", "note": why(m[1] or m[2])}
