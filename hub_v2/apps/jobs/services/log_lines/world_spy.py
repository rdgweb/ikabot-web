"""Espionagem Mundial (16)."""

from __future__ import annotations

from django.utils.html import format_html

from .engine import CITY, HOME, b, line, many, missions, num, place, time, why

@line(r"\[WorldSpy\] Inbox: (\d+) notifica", icon="bi-inbox")
def _inbox(m, c):
    return many(m[1], "espionagem terminou", "espionagens terminaram")


@line(r"\[WorldSpy\]\s+↳ job=(\S+) src=(\d+) tgt=(\d+) success=(\w+) done=(\[.*?\]) fail=(\[.*?\])", icon="bi-check-lg")
def _child(m, c):
    won, lost = missions(m[5]), missions(m[6])
    return {"text": format_html("{} {}", b(place(c, m[2])), f"conseguiu {won}" if won else "voltou sem relatório"),
            "note": f"não conseguiu {lost}" if lost else "", "tone": "good" if won else "", "level": "info"}


@line(r"\[WorldSpy\] safehouses=(\d+) \((\d+) conta\(s\)\) missions=(\[.*?\]) inactive=(\w+) region=\[(.*?)→(.*?)\]", icon="bi-sliders", level="debug")
def _world(m, c):
    region = "mundo inteiro" if (m[5], m[6]) == ("0:0", "99:99") else f"de [{m[5]}] até [{m[6]}]"
    return {"text": format_html("{} de {}, {}", many(m[1], "Esconderijo", "Esconderijos"), many(m[2], "conta", "contas"), region),
            "note": ("só inativos · " if m[4] == "True" else "") + missions(m[3])}


@line(r"\[WorldSpy\] Dump \S+: (\d+) alvos pendentes \| safehouses ocupadas=(\d+)/(\d+) livres=(\d+)", icon="bi-crosshair")
def _queue(m, c):
    return {"text": format_html("{} na fila", b(many(m[1], "alvo", "alvos"))), "note": f"{m[2]} de {m[3]} Esconderijos trabalhando, {many(m[4], 'livre', 'livres')}"}


@line(r"\[WorldSpy\] Fallback criado", icon="bi-arrow-repeat", level="debug")
def _fallback(m, c):
    return "Próxima rodada garantida, mesmo se esta parar no meio"


@line(r"\[WorldSpy\] (.+?): aguardando esconderijo livre", icon="bi-hourglass-split")
def _holder(m, c):
    return {"text": format_html("{} espera a vez", b(m[1])), "note": "a conta que já espiona este jogador está ocupada"}


@line(r"\[WorldSpy\] → (.+) \((.+?)\) missions=(\[.*?\]) \[([\w+]+)\] safehouse=(\d+)", icon="bi-send")
def _spawn(m, c):
    return {"text": format_html("{} vai espionar {}", b(place(c, m[5])), b(m[2])), "note": f"{m[1]} · {missions(m[3])}"}


@line(r"\[WorldSpy\] Safehouses livres esgotadas após (\d+) spawns\. (\d+) alvos", image=HOME)
def _full(m, c):
    return {"text": "Todos os Esconderijos ocupados", "note": f"{many(m[2], 'alvo fica', 'alvos ficam')} para a próxima rodada"}


@line(r"\[WorldSpy\] (\d+) job\(s\) criado\(s\)(?:, (\d+) ignorado\(s\))?", icon="bi-check-lg")
def _created(m, c):
    return {"text": format_html("{} nesta rodada", b(many(m[1], "espionagem nova", "espionagens novas"))), "note": f"{many(m[2], 'jogador ficou', 'jogadores ficaram')} para depois" if m[2] else ""}


@line(r"\[WorldSpy\] Raid alerts: checked=(\d+) alerted=(\d+) skipped=(\d+)", icon="bi-bell")
def _raid_alerts(m, c):
    return {"text": many(m[2], "aviso de saque enviado", "avisos de saque enviados") if m[2] != "0" else "Nenhum alvo novo para avisar saque", "note": f"{m[1]} conferidos"}


@line(r"\[WorldSpy\] Check status solicitado para ga=", image=CITY, level="debug")
def _refresh(m, c):
    return "Pediu uma leitura nova de uma das contas"


# --- what seldom happens --------------------------------------------------------------------------

@line(r"\[WorldSpy\] .*?Alerta de raid: (.+?) \((.+?)\) recursos=([\d.,]+) > threshold=([\d.,]+)", icon="bi-bell")
def _raid_alert(m, c):
    return {"text": format_html("Vale roubar {}: {} recursos", b(m[1]), b(num(m[3]))), "note": f"{m[2]} · avisa a partir de {num(m[4])}", "tone": "good"}


@line(r"city_ids não configurado", icon="bi-gear")
def _no_cities(m, c):
    return {"text": "Falta escolher as cidades que espionam", "note": "edite o job"}


@line(r"\[WorldSpy\] ✓ (?:Volta concluída.*Próxima volta em ([\d.,]+) h|Ciclo completo)", icon="bi-check-all")
def _round_done(m, c):
    return {"text": b("Todos os alvos da região foram lidos"), "note": f"próxima volta em {time(float(m[1].replace(',', '.')) * 3600)}" if m[1] else "termina aqui", "tone": "good"}


@line(r"\[WorldSpy\] (\d+) safehouse\(s\) ativas, sem novos alvos", icon="bi-hourglass-split")
def _working(m, c):
    return {"text": "Nenhum alvo novo agora", "note": f"{many(m[1], 'Esconderijo trabalhando', 'Esconderijos trabalhando')}"}


@line(r"\[WorldSpy\] (\d+) alvo\(s\) pendente\(s\) mas todas as (\d+) safehouses ocupadas", image=HOME)
def _busy(m, c):
    return {"text": "Todos os Esconderijos ocupados", "note": many(m[1], "alvo espera", "alvos esperam")}


@line(r"\[WorldSpy\] (.+?): nenhuma conta livre pode interagir", icon="bi-people")
def _nobody(m, c):
    return {"text": format_html("{} fica para depois", b(m[1])), "note": "nenhuma conta livre pode falar com este jogador agora"}


@line(r"\[WorldSpy\] Pulando (.+?) — sem missões pendentes", icon="bi-check-lg", level="debug")
def _skipped(m, c):
    return {"text": format_html("{} já foi espionado", m[1])}


@line(r"\[WorldSpy\] (.+?): (?:sem intel disponível no hub|recursos=([\d.,]+) < threshold=([\d.,]+))", icon="bi-bell-slash", level="debug")
def _no_alert(m, c):
    return {"text": format_html("{} não vale um aviso", m[1]), "note": f"tem {num(m[2])}, avisa a partir de {num(m[3])}" if m[2] else "ainda sem relatório"}


@line(r"\[WorldSpy\] ETA para raid em (.+?): (\d+)h (\d+)min", icon="bi-clock", level="debug")
def _raid_eta(m, c):
    return f"Viagem até {m[1]}: {time(int(m[2]) * 3600 + int(m[3]) * 60)}"


@line(r"\[WorldSpy\] (\d+) conta\(s\) refrescando", icon="bi-arrow-clockwise")
def _refreshing(m, c):
    return {"text": f"Lendo de novo {many(m[1], 'conta', 'contas')}", "note": "o aviso de saque sai na próxima rodada"}


@line(r"\[WorldSpy\] (?:Refresh pulado para|Falha refresh) ga=\S+: (.*)", icon="bi-arrow-clockwise")
def _not_refreshed(m, c):
    return {"text": "Uma conta não foi lida de novo", "note": "login em pausa" if "cooldown" in m[1] else why(m[1])}


@line(r"\[WorldSpy\] Fallback não criado \((.*)\)\. .*nova rodada em (\d+) min", icon="bi-cloud-slash")
def _stopped(m, c):
    return {"text": "Nenhuma espionagem saiu nesta rodada", "note": f"{why(m[1])} · tenta de novo em {m[2]}min"}


@line(r"(?:\[WorldSpy\] )?(?:Falha ao buscar intel de (.+?)|Falha ao criar job para (.+?)|Falha ao criar fallback \(tentativa (\d+)\)|Falha ao sincronizar claims do fallback \S+|Falha no scan de raid alerts|Erro ao buscar alvos): (.*)", icon="bi-cloud-slash")
def _failed(m, c):
    if m[1]:
        text = format_html("O relatório de {} não foi lido", b(m[1]))
    elif m[2]:
        text = format_html("A espionagem de {} não foi criada", b(m[2]))
    else:
        text = "Os alvos não foram lidos" if "alvos" in m[0] else "Os avisos de saque não foram conferidos" if "raid alerts" in m[0] else "A próxima rodada ainda não foi garantida"
    return {"text": text, "note": " · ".join(filter(None, (f"tentativa {m[3]}" if m[3] else "", why(m[4]))))}
