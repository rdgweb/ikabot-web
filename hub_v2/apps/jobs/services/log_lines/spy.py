"""Espionagem (15)."""

from __future__ import annotations

import re

from django.utils.html import format_html
from django.utils.safestring import mark_safe

from .engine import HOME, MISSIONS, PHASES, b, line, many, missions, pct, place, resources, spies, time, why

@line(r"Safehouse resolvida pelo snapshot: cidade=(\d+) pos=(\d+)", image=HOME, level="debug")
def _house(m, c):
    return {"text": format_html("Esconderijo de {} localizado", place(c, m[1])), "note": f"terreno {m[2]}"}


@line(r"Safehouse não encontrada", image=HOME)
def _no_house(m, c):
    return "Não achou o Esconderijo na última leitura da cidade; tentando no terreno de costume"


@line(r"Relatórios: (\d+) total \((\d+) novos\)", icon="bi-envelope-paper")
def _reports(m, c):
    if m[2] == "0":
        return {"text": "Nenhum relatório novo de espião", "note": f"{m[1]} guardados no jogo", "level": "debug"}
    return {"text": many(m[2], "relatório novo de espião", "relatórios novos de espião"), "note": f"{m[1]} guardados no jogo"}


@line(r"Missões já cobertas por relatórios válidos: (\[.*?\])", icon="bi-check2-all")
def _covered(m, c):
    return {"text": format_html("{}: já há relatório que ainda vale", b(missions(m[1]))), "note": "não precisa repetir"}


@line(r"\[(\w+)\] Lendo safehouse (\d+)", image=HOME, level="debug")
def _phase(m, c):
    return {"text": format_html("Abrindo o Esconderijo de {}", place(c, m[2])), "note": "etapa: " + PHASES.get(m[1].lower(), m[1].lower())}


@line(r"Safehouse: total=(\d+) dispon[ií]veis=(\d+) em_uso=(\d+) capacidade=(\d+) vagas=(\d+)", image=HOME)
def _house_state(m, c):
    room = many(m[5], "vaga para treinar", "vagas para treinar") if m[5] != "0" else "Esconderijo cheio"
    return {"text": format_html("{} em casa e {} fora", b(spies(m[2])), m[3]), "note": f"{m[1]} de {m[4]}, {room}"}


@line(r"Safehouse groups: total=(\d+) matched_target=(\d+)", icon="bi-people", level="debug")
def _groups(m, c):
    if m[1] == "0":
        return "Nenhum grupo de espiões fora de casa"
    return {"text": many(m[1], "grupo de espiões fora de casa", "grupos de espiões fora de casa"),
            "note": "nenhum neste alvo" if m[2] == "0" else f"{m[2]} neste alvo"}


@line(r"group\[\d+\]: (.+)/(.+?) count=(\d+) (\S+) eta=(.*)", icon="bi-people", level="debug")
def _group(m, c):
    eta = "" if m[5].strip() in ("-", "") else f" · chega em {m[5].strip()}"
    where = {"estacionado": "parados no alvo", "voltando": "voltando para casa", "indo": "a caminho"}.get(m[4], m[4])
    return {"text": format_html("{} com {}", spies(m[3]), b(m[1])), "note": f"{m[2]} · {where}{eta}"}


@line(r"Alvo (.+)/(.+?): estacionados=(\d+) em_transito=(\d+) \(ant=(\d+) no_progress=(\d+)\)", icon="bi-crosshair")
def _target(m, c):
    now, going, before, stuck = (int(m[i]) for i in (3, 4, 5, 6))
    text = format_html("{} tem {} nossos em {}", b(m[1]), spies(now), m[2]) if now else format_html("Nenhum espião nosso em {}, de {}", m[2], b(m[1]))
    notes = [f"mais {spies(going)} a caminho"] if going else []
    if now != before:
        notes.append(f"antes eram {before}")
    if stuck:
        notes.append(f"{stuck}ª vez sem avançar")
    return {"text": text, "note": " · ".join(notes)}


@line(r"Sweep órfãos: (\d+) grupos no safehouse, (\d+) alvos ativos no hub", icon="bi-search", level="debug")
def _sweep(m, c):
    return {"text": "Conferindo se sobrou espião esquecido em algum alvo", "note": f"{many(m[1], 'grupo fora', 'grupos fora')} · {many(m[2], 'alvo em andamento', 'alvos em andamento')}"}


@line(r"sweep: (.+)/(.+?) tcid=(\S*) spy_id=(\S*) count=(\d+) waiting=(\w+) is_own=(\w+) has_active=(\w+)", icon="bi-search", level="debug")
def _sweep_group(m, c):
    if m[7] == "True":
        why = "são desta espionagem"
    elif m[8] == "True":
        why = "são de outra espionagem em andamento"
    else:
        why = "sem espionagem em andamento, serão chamados de volta"
    return {"text": format_html("{} em {}, de {}", spies(m[5]), m[2], b(m[1])), "note": why}


@line(r"Recall órfão: (.+)/(.+?) \((\d+) espiões", icon="bi-arrow-return-left")
def _orphan(m, c):
    return {"text": format_html("Chamando de volta {} esquecidos em {}, de {}", b(spies(m[3])), m[2], b(m[1])), "note": "nenhuma espionagem usa mais este grupo"}


@line(r"Recall órfão OK: (.+)/(.+?) — ", icon="bi-arrow-return-left")
def _orphan_ok(m, c):
    return {"text": format_html("Espiões esquecidos em {} estão voltando", m[2]), "tone": "good"}


@line(r"Alvo: lv=(\S+) inativo=(\w+) free_spies=(\S+) remaining_risk=([\d.]+) ?\|? ?(.*)", icon="bi-eye")
def _risk(m, c):
    notes = [f"cidade nível {m[1]}", "jogador inativo" if m[2] == "True" else "jogador ativo"]
    if m[3] not in ("0", "None"):
        notes.append(f"{m[3]} espiões dele livres para vigiar")
    before = re.search(r"decaiu ([\d.]+)→[\d.]+ em (\d+)min", m[5])
    if before:
        notes.append(f"há {time(int(before[2]) * 60)} era {pct(before[1])}")
    return {"text": format_html("Alerta no alvo em {}", b(pct(m[4]))), "note": " · ".join(notes)}


@line(r"Acumulação: necessários=(\d+) estacionados=(\d+) em_transito=(\d+) total=\S+ eff_risk=(\d+)%", icon="bi-calculator")
def _gather(m, c):
    need, here, going = int(m[1]), int(m[2]), int(m[3])
    missing = max(0, need - here - going)
    text = format_html("Precisa de {} no alvo", b(spies(need)))
    state = f"já tem {here}" + (f" e {going} a caminho" if going else "") + (f", {'falta' if missing == 1 else 'faltam'} {missing}" if missing else "")
    return {"text": text, "note": f"{state} · risco máximo {m[4]}%"}


@line(r"Espiões suficientes \((\d+)/(\d+)\)", icon="bi-check-lg")
def _enough(m, c):
    return "Já tem espiões suficientes, vai para a missão"


@line(r"remaining_risk=([\d.]+) mas missão (\d+) ainda segura \(([\d.]+)% < (\d+)%\)", icon="bi-shield-check")
def _safe(m, c):
    return {"text": format_html("Dá para fazer {} agora", b(missions(m[2]))), "note": f"risco de {pct(m[3])}, abaixo do limite de {m[4]}%"}


@line(r"remaining_risk=([\d.]+) \+ missão (\d+) \(base=(\d+)\) = ([\d.]+)% > (\d+)% max\. Aguardando (\d+)s", icon="bi-hourglass-split")
def _wait_risk(m, c):
    return {"text": format_html("{} espera {} para o alerta baixar", b(missions(m[2])), b(time(m[6]))), "note": f"risco seria de {pct(m[4])}, acima do limite de {m[5]}%"}


@line(r"\[TABELA (.+?)\] disponíveis=(\d+)\n(.+)", icon="bi-table", level="debug")
def _table(m, c):
    rows, mark = [], None
    for raw in m[3].splitlines()[1:]:
        cells = re.match(r"\s*(\d+)\s+(\d+)\s+([\d.]+)%\s+([\d.]+)%\s+([\d.]+)%\s+(-?[\d.]+)\s*(.*)", raw)
        if not cells:
            continue
        if "ESCOLHA" in cells[7]:
            mark = len(rows)
        rows.append([cells[1], cells[2], pct(cells[3]), pct(cells[4]), pct(cells[5]) if cells[2] != "0" else "—", cells[6].replace(".", ",")])
    if not rows:
        return None
    chosen = rows[mark] if mark is not None else None
    note = f"escolheu {spies(chosen[0])} e {many(chosen[1], 'chamariz', 'chamarizes')}: {chosen[2]} de chance, {chosen[3]} de risco" if chosen else "nenhuma serviu"
    return {"text": format_html("Comparou {} para {}", many(len(rows), "combinação", "combinações"), b(m[1])), "note": note,
            "table": {"head": ["Espiões", "Chamarizes", "Chance", "Risco", "Risco do chamariz", "Nota"], "rows": rows, "mark": mark}}


@line(r"Executando (.+?) \((\d+)\) com (\d+)ag\+(\d+)dec → sucesso=([\d.]+)% risco_agente=([\d.]+)% risco_chamariz=([\d.]+)%", icon="bi-eye")
def _mission(m, c):
    team = spies(m[3]) + (f" e {many(m[4], 'chamariz', 'chamarizes')}" if m[4] != "0" else "")
    return {"text": format_html("Fazendo {} com {}", b(m[1]), team), "note": f"{pct(m[5])} de chance · {pct(m[6])} de risco"}


@line(r"(.+?): ✓ sucesso\. Concluídas: (\[.*?\]) \| Pendentes: (\[.*?\])\. riskAfter=(\d+) → aguardando (\d+)s", icon="bi-check-lg")
def _won(m, c):
    left = missions(m[3])
    return {"text": format_html("{} deu certo", b(m[1])), "tone": "good",
            "note": (f"falta {left} · " if left else "era a última · ") + f"espera {time(m[5])} para o alerta baixar"}


@line(r"(.+?): ✗ falhou \(tentativa (\d+)/(\d+)\)\. riskAfter=(\d+) → aguardando (\d+)s", icon="bi-x-lg")
def _lost(m, c):
    return {"text": format_html("{} falhou", b(m[1])), "note": f"tentativa {m[2]} de {m[3]} · tenta de novo depois de {time(m[5])}"}


@line(r"(.+?): ✗ falhou (\d+)x\. Pulando", icon="bi-x-lg")
def _gave_up(m, c):
    return {"text": format_html("{} falhou {} vezes", b(m[1]), m[2]), "note": "desistiu desta missão"}


@line(r"(.+?): perdidos (\d+) espiões na execução \((\d+)→(\d+)\)", icon="bi-person-dash")
def _caught(m, c):
    return {"text": format_html("{} em {}", b(many(m[2], "espião capturado", "espiões capturados")), m[1]), "note": f"restam {m[4]} no alvo"}


@line(r"Infiltração: (\d+)ag\+(\d+)dec → sucesso=([\d.]+)% risco=([\d.]+)% \(precisamos (\d+) estacionados no total, temos (\d+)\)", icon="bi-send")
def _send(m, c):
    team = spies(m[1]) + (f" e {many(m[2], 'chamariz', 'chamarizes')}" if m[2] != "0" else "")
    return {"text": format_html("Vai enviar {}", b(team)), "note": f"{pct(m[3])} de chance · {pct(m[4])} de risco"}


@line(r"Recovery: ETA do safehouse após \S+ = (\d+)s", icon="bi-clock", level="debug")
def _eta(m, c):
    return f"O jogo mostra {time(m[1])} de viagem"


@line(r"Infiltração enviada \((.*?)\)\. Viagem=(\d+)s form=(\d+)s risk_after=([\d.]+) → aguardando (\d+)s", icon="bi-send-check")
def _sent_spies(m, c):
    return {"text": "Espiões a caminho", "note": f"chegam em {time(m[2])}", "tone": "good"}


@line(r"Treinando (\d+) espião\(ões\) \(custo: (\d+) ouro, (\d+) cristal\) → pronto em (\d+)s", icon="bi-person-plus")
def _train(m, c):
    return {"text": format_html("Treinando {} por {}", b(spies(m[1])), resources([("gold", m[2]), ("crystal", m[3])])), "note": f"prontos em {time(m[4])}"}


@line(r"Intel coberta, mas (\d+) espião\(ões\) em viagem\. Aguardando (\d+)s", icon="bi-check-lg")
def _done_wait(m, c):
    return {"text": "Todas as missões têm relatório", "note": f"espera {spies(m[1])} chegar para chamar de volta, em {time(m[2])}", "tone": "good"}


@line(r"Recall: chamando (\d+) espião\(ões\) de volta \(risco=([\d.]+)%\)", icon="bi-arrow-return-left")
def _recall(m, c):
    return {"text": format_html("Chamando {} de volta", b(spies(m[1]))), "note": f"risco de {pct(m[2])}"}


@line(r"Recall enviado\. Espiões retornam em ~(\d+)s", icon="bi-arrow-return-left")
def _recalled(m, c):
    return {"text": "Espiões voltando para casa", "note": f"chegam em {time(m[1])}"}


@line(r"Espionagem concluída! ✓ \[(.*?)\] \| ✗ \[(.*?)\]", icon="bi-check-lg")
def _spy_done(m, c):
    clean = lambda text: text.replace("'", "")  # noqa: E731
    return {"text": format_html("Espionagem concluída: {}", b(clean(m[1]) or "nenhuma missão")), "note": f"não deu: {clean(m[2])}" if m[2] else "", "tone": "good"}


_MISSION_DATA = re.compile(r"missionData\[(\d+)\]: successChance=(\S+) riskBefore=(\S+) riskPerSpy=(\S+) riskAfter=(\S+)")


def mission_table(messages) -> dict | None:
    """The lines "missionData[5]: ..." come one per mission, in a row: together they are one table."""
    rows = []
    for message in messages:
        found = _MISSION_DATA.match(message.strip())
        if found and int(found[1]) in MISSIONS and found[2] != "None":
            rows.append([MISSIONS[int(found[1])], *(pct(found[i]) for i in (2, 3, 4, 5))])
    return {
        "text": mark_safe("Chances que o jogo dá para cada missão neste alvo"), "icon": "bi-table", "level": "debug",
        "note": "antes de somar a equipe",
        "table": {"head": ["Missão", "Chance", "Risco", "A mais por espião", "Alerta que deixa"], "rows": rows, "mark": None},
    } if rows else None


def is_mission_data(message) -> bool:
    return bool(_MISSION_DATA.match(str(message or "").strip()))


# --- what seldom happens --------------------------------------------------------------------------

@line(r"Inputs obrigatórios ausentes: city_id, target_city_id", icon="bi-gear")
def _incomplete(m, c):
    return {"text": "Falta escolher a cidade e o alvo", "note": "edite o job"}


@line(r"Alvo (.+)/(.+?): (a cidade não existe mais na ilha|a cidade mudou de dono|.+?)\.? Espionagem encerrada", icon="bi-geo-alt")
def _target_gone(m, c):
    return {"text": format_html("{} em {}", b((m[3][:1].upper() + m[3][1:])), m[2]), "note": f"{m[1]} · a espionagem termina aqui"}


@line(r"Alvo devolvido à campanha", icon="bi-arrow-return-left")
def _given_back(m, c):
    return {"text": "O alvo voltou para a fila", "note": "outra conta vai espionar"}


@line(r"Alvo (.+)/(.+?) não está mais inativo", icon="bi-person-check")
def _awake(m, c):
    return {"text": format_html("{} voltou a jogar", b(m[1])), "note": "a espionagem de inativo termina aqui"}


@line(r"Ilha \S+ atualizada no dump|Falha ao atualizar ilha \S+: (.*)", icon="bi-map", level="debug")
def _island_read(m, c):
    return {"text": "A ilha do alvo não foi atualizada", "note": why(m[1])} if m[1] is not None else "A ilha do alvo foi lida de novo"


@line(r"⚠ Detectada perda de (\d+) espi\S+ desde o último ciclo \(era (\d+), agora (\d+)\)", icon="bi-person-dash")
def _lost_since(m, c):
    return {"text": b(many(m[1], "espião perdido", "espiões perdidos")), "note": f"eram {m[2]}, agora {m[3]} · junta mais antes de seguir"}


@line(r"Intel já coberta, mas ainda há (\d+) espi", icon="bi-check-lg")
def _covered_recall(m, c):
    return {"text": "Todas as missões têm relatório", "note": f"chama {spies(m[1])} de volta", "tone": "good"}


@line(r"Todas as missões já têm intel válido|Todas as missões concluídas: (\[.*?\])\. (Recall|Sem recall)", icon="bi-check-all")
def _all_done(m, c):
    back = {"Recall": "agora chama os espiões de volta", "Sem recall": "os espiões ficam no alvo"}.get(m[2], "nenhum espião ficou fora")
    return {"text": "Todas as missões foram feitas" if m[1] else "Todas as missões têm relatório", "note": back, "tone": "good"}


@line(r"\[INFILTRATING_ONLY\] Enviando (\d+)ag\+(\d+)dec → sucesso=([\d.]+)% risco=([\d.]+)%", icon="bi-send")
def _only_infiltrate(m, c):
    team = f"{spies(m[1])} e {many(m[2], 'chamariz', 'chamarizes')}" if m[2] != "0" else spies(m[1])
    return {"text": format_html("Vai enviar {}", b(team)), "note": f"{pct(m[3])} de chance · {pct(m[4])} de risco"}


@line(r"Infiltração enviada\. Retorno estimado em (\d+)s", icon="bi-send-check")
def _sent_only(m, c):
    return {"text": "Espiões a caminho", "note": f"voltam em {time(m[1])}", "tone": "good"}


@line(r"Infiltração impossível(?: com|:) (\d+) dispon\S+ (?:e )?risco≤(\d+)%", icon="bi-slash-circle")
def _cannot(m, c):
    return {"text": "Nenhum envio fica dentro do risco pedido", "note": f"{spies(m[1])} em casa · risco máximo {m[2]}%"}


@line(r"Infiltração impossível com (\d+) \(mín=(\d+)\) e safehouse cheia", image=HOME)
def _cannot_full(m, c):
    return {"text": format_html("Faltam espiões: tem {} de {}", b(m[1]), m[2]), "note": "o Esconderijo está cheio"}


@line(r"Sem espiões disponíveis e safehouse cheia", image=HOME)
def _none_home(m, c):
    return {"text": "Nenhum espião em casa", "note": "espera os que estão fora voltarem"}


@line(r"Origem (.+?) suspensa para (.+?)\. Capacidade (\d+), equipe projetada (\S+?), risco máximo (\d+)%", image=HOME)
def _origin_out(m, c):
    return {"text": format_html("{} deixa de espionar {}", b(c.city(m[1]) or ("esta cidade" if m[1].isdigit() else m[1])), b(m[2])), "note": f"cabem {m[3]} espiões e o alvo pede {m[4]} · risco máximo {m[5]}%"}


@line(r"Reforço em trânsito suficiente \((\d+)/(\d+)\)\. Aguardando chegada em (\d+)s", icon="bi-hourglass-split")
def _enough_coming(m, c):
    return {"text": "Os espiões que faltam já estão a caminho", "note": f"chegam em {time(m[3])}"}


@line(r"Espiões não estacionados ainda .*Aguardando (\d+)s", icon="bi-hourglass-split")
def _not_there(m, c):
    return {"text": "Os espiões ainda não chegaram no alvo", "note": f"confere em {time(m[1])}"}


@line(r"Recovery: (\d+) em trânsito não detectados \(chegam em (\d+)s\)", icon="bi-clock", level="debug")
def _seen_late(m, c):
    return {"text": f"{spies(m[1])} a caminho", "note": f"chegam em {time(m[2])}"}


@line(r"Treinando (\d+) espi\S+ para infiltrar \(mín=(\d+)\) → pronto em (\d+)s|Reposi\S+: treinando (\d+) espi\S+ → prontos em ~(\d+)s", icon="bi-person-plus")
def _training(m, c):
    return {"text": format_html("Treinando {}", b(spies(m[1] or m[4]))), "note": f"prontos em {time(m[3] or m[5])}"}


@line(r"(?:Reposi\S+: )?[Tt]reino falhou(?: \((.*?)\)|: (.*?))\.(?: Aguardando (\d+)s)?", icon="bi-person-plus")
def _not_trained(m, c):
    return {"text": "Os espiões não foram treinados", "note": " · ".join(filter(None, (why(m[1] or m[2]), f"tenta de novo em {time(m[3])}" if m[3] else "")))}


@line(r"Reposi\S+: (?:safehouse sem vagas para treino \((\d+)/(\d+)\)|falha ao reler safehouse|erro: (.*))", image=HOME)
def _no_refill(m, c):
    if m[1]:
        return {"text": "O Esconderijo está cheio", "note": f"{m[1]} de {m[2]} · nada a repor"}
    return {"text": "A reposição de espiões não foi conferida", "note": why(m[3]) if m[3] else "usa a leitura de antes"}


@line(r"(.+?): chamarizes precisam de (\w+) \(.*?= (\d+)\)\. Disponível: (\d+) → reduzindo para (\d+)", icon="bi-people")
def _fewer_decoys(m, c):
    return {"text": format_html("{} vai com {}", b(m[1]), many(m[5], "chamariz", "chamarizes")), "note": format_html("faltam recursos: tem {} de {}", resources([(m[2], m[4])]), m[3])}


@line(r"Transporte solicitado: (\d+) (\w+) de (.+?) → (.+?)\.$", image="game/units/barco_mercante.png")
def _asked_goods(m, c):
    return {"text": format_html("{} → {}: {}", b(m[3]), b(m[4]), resources([(m[2], m[1])])), "note": "para os chamarizes"}


@line(r"Falha no transporte de (.+?): (.*)", image="game/units/barco_mercante.png")
def _no_goods(m, c):
    return {"text": format_html("Os recursos não saíram de {}", b(m[1])), "note": why(m[2])}


@line(r"(.+?): remaining_risk=([\d.]+) > threshold=([\d.]+)\. Aguardando (\d+)s", icon="bi-hourglass-split")
def _alert_high(m, c):
    return {"text": format_html("{} espera {} para o alerta baixar", b(m[1]), b(time(m[4]))), "note": f"está em {pct(m[2])}, o limite é {pct(m[3])}"}


@line(r"(.+?): (?:impossível com (\d+) estacionados|precisa (\d+)ag mas só tem (\d+) estacionados)", icon="bi-person-dash")
def _few_there(m, c):
    return {"text": format_html("Faltam espiões no alvo para {}", b(m[1])), "note": f"tem {m[2] or m[4]}{f' de {m[3]}' if m[3] else ''} · junta mais"}


@line(r"(.+?): impossível mesmo na capacidade máxima com risco≤(\d+)%", icon="bi-slash-circle")
def _never(m, c):
    return {"text": format_html("{} fica de fora", b(m[1])), "note": f"nem com todos os espiões o risco fica até {m[2]}%"}


@line(r"(.+?) adiada \(recurso solicitado\)", icon="bi-hourglass-split")
def _later(m, c):
    return {"text": format_html("{} espera os recursos chegarem", b(m[1]))}


@line(r"(.+?): falhou ao enviar \((.*)\)\. Reagendando em (\d+)s", icon="bi-x-lg")
def _not_sent(m, c):
    return {"text": format_html("{} não saiu", b(m[1])), "note": f"{why(m[2])} · tenta de novo em {time(m[3])}"}


@line(r"(.+?): recursos insuficientes \((.*)\)\. Aguardando (\d+)min", icon="bi-hourglass-split")
def _no_resources(m, c):
    return {"text": format_html("Faltam recursos para {}", b(m[1])), "note": f"{m[2]} · tenta de novo em {m[3]}min"}


@line(r"Recall: risco alto \(([\d.]+)% > 60%\)\. Aguardando (\d+)s", icon="bi-hourglass-split")
def _recall_waits(m, c):
    return {"text": format_html("Os espiões esperam {} para voltar", b(time(m[2]))), "note": f"o risco está em {pct(m[1])}"}


@line(r"Recall falhou: (.*?)\. Tentando em 10min", icon="bi-arrow-return-left")
def _recall_failed(m, c):
    return {"text": "Os espiões não voltaram", "note": f"{why(m[1])} · tenta de novo em 10min"}


@line(r"(?:Recall órfão (?:falhou|pulado)|Erro no recall órfão) ?:? ?(.+?)/(.+?)(?: — |: )(.*)", icon="bi-arrow-return-left")
def _orphan_stays(m, c):
    return {"text": format_html("Espiões esquecidos em {} não foram chamados", m[2]), "note": "a ilha dele ainda não foi lida" if "island_id" in m[3] else why(m[3])}


@line(r"Infiltração falhou: (.*)", icon="bi-x-lg")
def _not_infiltrated(m, c):
    return {"text": "Os espiões não saíram", "note": why(m[1])}


@line(r"missionData\[", icon="bi-braces", level="debug")
def _mission_data(m, c):
    return {"text": "Chances que o jogo dá para a missão", "note": "detalhes em Texto original"}


@line(r"(?:Falha no sweep de órfãos|Não foi possível buscar riscos ao vivo|Falha ao consultar missões cobertas|Erro ao coletar relatórios|Erro ao verificar recursos|Falha ao salvar report de missão pulada): (.*)", icon="bi-cloud-slash")
def _unread(m, c):
    what = {"Falha no sweep": "Os espiões esquecidos não foram conferidos", "Não foi": "O risco no alvo não foi lido agora", "Falha ao consultar": "Os relatórios que já existem não foram conferidos",
            "Erro ao coletar": "Os relatórios não foram lidos", "Erro ao verificar": "Os recursos da cidade não foram conferidos", "Falha ao salvar": "A missão pulada não foi anotada no IkaHub"}
    return {"text": next(text for start, text in what.items() if m[0].startswith(start)), "note": why(m[1])}


@line(r"Erro inesperado: (?:\w+: )?(.*)", icon="bi-x-circle")
def _broke(m, c):
    return {"text": "A espionagem parou no meio", "note": why(m[1])}


@line(r"Espionagem abortada: imposs[ií]vel acumular espi[oõ]es suficientes ap[oó]s (\d+) ciclos\.?(?: Miss[oõ]es puladas: (.*))?", icon="bi-x-circle")
def _gave_up(m, c):
    left = " e ".join(re.findall(r"'([^']+)'", m[2] or ""))
    return {"text": "A espionagem parou: não chegaram espiões que bastassem", "note": f"{m[1]} tentativas" + (f" · ficou sem {left}" if left else "")}
