"""Lines any job can have: the agent's own steps, the login, and what the hub writes."""

from __future__ import annotations

import re

from django.utils.html import format_html

from .engine import b, clock, line, many, time, why


@line(r"Job started on (.+)", icon="bi-play-fill")
def _started(m, c):
    return {"text": "Começou", "note": f"agente {m[1]}"}


@line(r"Rescheduled in (\d+)s$", image="game/resources/icon_time.png")
def _rescheduled(m, c):
    return {"text": format_html("Volta daqui a {}", b(time(m[1]))), "when": int(m[1])}


@line(r"Erro de rede transit[oó]rio \((\w+)\): (.+?)\. Reagendando em (\d+)\s?min", icon="bi-wifi-off")
def _network(m, c):
    return {"text": "A conexão falhou no meio do caminho", "note": f"tenta de novo em {m[3]}min"}


# --- entering the game ----------------------------------------------------------------------------

@line(r"Reutilizando sessao cached via proxy (\S+)", icon="bi-person-check", level="debug")
def _session(m, c):
    return {"text": "Entrou no jogo com a sessão que já estava aberta", "note": f"proxy {m[1].replace('/', ' de ')}", "once": True}


@line(r"Login: (\S+) \| (\S+) \| proxy (\S+)", icon="bi-person-check")
def _login(m, c):
    return {"text": "Entrando no jogo com um login novo", "note": f"{m[1]} · proxy {m[3].replace('/', ' de ')}"}


@line(r"Login OK$", icon="bi-person-check", level="debug")
def _login_ok(m, c):
    return "Entrou no jogo"


@line(r"Sessao do servidor expirou; reabrindo", icon="bi-person-check", calm=True, level="debug")
def _session_over(m, c):
    return "A sessão do jogo tinha vencido, abrindo outra"


@line(r"O proxy não respondeu \(tentativa (\d+)\)|Proxy/lobby falhou na tentativa (\d+)/\d+", icon="bi-wifi-off")
def _proxy(m, c):
    return {"text": "O proxy não respondeu, tentando pelo próximo", "note": f"tentativa {m[1] or m[2]}"}


@line(r"O hub atrelou outro proxy a este lobby", icon="bi-wifi")
def _other_proxy(m, c):
    return "Este login passou para outro proxy, tentando por ele"


@line(r"Falha de proxy/lobby apos (\d+) tentativas; conta em backoff de (\d+)h\. Reagendando em (\d+)s", icon="bi-wifi-off")
def _proxies_out(m, c):
    return {"text": format_html("Nenhum proxy respondeu em {} tentativas", m[1]), "note": f"login da conta pausado por {m[2]}h · volta em {time(m[3])}"}


@line(r"loginLink 400 detectado; conta em backoff de (\d+)h\. Reagendando em (\d+)s", icon="bi-person-lock")
def _login_refused(m, c):
    return {"text": "O jogo recusou o login desta vez", "note": f"login pausado por {m[1]}h · volta em {time(m[2])}"}


@line(r"Login com conflito \(409\)", icon="bi-person-lock")
def _conflict(m, c):
    return {"text": "O jogo está terminando outro login desta conta", "note": "tenta de novo em alguns minutos"}


@line(r"Conflito no login: status=(\d+)", icon="bi-person-lock")
def _rejected(m, c):
    return {"text": "O jogo recusou o login", "note": "disse que o e-mail ou a senha não conferem" if "CREDENTIALS_INVALID" in m.string else f"resposta {m[1]}"}


@line(r"(?:\[Order \S+\] )?Credenciais n[aã]o encontradas", icon="bi-key")
def _no_login(m, c):
    return {"text": "Não há login guardado para esta conta", "note": "nada foi feito"}


@line(r"(?:Missing required inputs|Faltam dados|(?:game_account_id|receiver_id|city_id|new_name)\b.*(?:[oó]brigat|ausente|nao informado)|content é obrigatório|game_account_id ausente|premium_(?:mode|item_id)\b|donation_type invalido|donation_method invalido|method_value invalido|Quantidade invalida)", icon="bi-gear")
def _incomplete(m, c):
    return {"text": "Falta preencher algo neste job", "note": "nada foi feito"}


@line(r"Nenhuma cidade disponivel", icon="bi-geo-alt")
def _no_city(m, c):
    return {"text": "Nenhuma cidade da conta para usar", "note": "nada foi feito"}


@line(r"Login em cooldown ate (\S+) \(backoff=(\d+)h\)\. Reagendando em (\d+)s", icon="bi-person-lock")
def _cooldown(m, c):
    return {"text": "Login da conta em pausa", "note": f"liberado {clock(m[1])} · volta em {time(m[3])}"}


@line(r"Login temporariamente bloqueado; reagendando em (\d+)s", icon="bi-person-lock")
def _blocked(m, c):
    return {"text": "Login da conta em pausa", "note": f"volta em {time(m[1])}"}


@line(r"Check status nao criado: login em cooldown ate (\S+) .*?Reagendando job atual em (\d+)s", icon="bi-person-lock")
def _status_blocked(m, c):
    return {"text": "Login da conta em pausa", "note": f"liberado {clock(m[1])} · volta em {time(m[2])}"}


@line(r"Falha ao consultar cooldown de login antes do check_status", icon="bi-cloud-slash", level="debug")
def _pause_unknown(m, c):
    return "Não deu para saber se o login está em pausa, segue mesmo assim"


@line(r"No runner implemented for action_code=", icon="bi-tools")
def _unknown_action(m, c):
    return {"text": "Este agente ainda não sabe fazer esta ação", "note": "atualize o agente"}


@line(r"Conta em modo ferias", icon="bi-umbrella")
def _vacation(m, c):
    return {"text": "A conta está de férias", "note": "o jogo não deixa entrar"}


@line(r"O hub não respondeu durante o login; tentando de novo em (\d+)s", icon="bi-cloud-slash")
def _hub_away(m, c):
    return {"text": "O IkaHub não respondeu durante o login", "note": f"tenta de novo em {time(m[1])}"}


@line(r"Diagnostico de login: ", icon="bi-bug", calm=True, level="debug")
def _diagnostic(m, c):
    found = re.search(r'"status": (\d+)', m.string)
    return {"text": "Detalhes do login que falhou", "note": " · ".join(filter(None, (f"resposta {found[1]}" if found else "", "em Texto original")))}


@line(r"Check status solicitado", icon="bi-arrow-clockwise", level="debug")
def _status_asked(m, c):
    return "Pediu uma leitura nova da conta"


@line(r"N[aã]o foi poss[ií]vel solicitar check_status", icon="bi-arrow-clockwise")
def _status_failed(m, c):
    return {"text": "Não deu para pedir uma leitura nova da conta", "note": "a próxima leitura normal resolve"}


@line(r"(?:Falha ao buscar snapshot atual|Nao foi possivel obter snapshot)", icon="bi-cloud-slash")
def _no_snapshot(m, c):
    return {"text": "O IkaHub não entregou a última leitura da conta", "note": "tenta na próxima vez"}


@line(r"Recovery d.*: tentativa (\d+)", icon="bi-arrow-counterclockwise", calm=True, level="debug")
def _recovered(m, c):
    return {"text": "Retomado depois de uma falha", "note": f"{m[1]}ª vez"}


@line(r"✨ (.+?) pedido: o envio usa (\d+) de (\d+) navios", icon="bi-stars")
def _miracle(m, c):
    return {"text": format_html("{} pedido para este envio", b(m[1])), "note": f"usa {m[2]} dos {m[3]} barcos"}


# --- other players --------------------------------------------------------------------------------

@line(r"Interação (recusada|em espera): (.+?)\.$", icon="bi-people")
def _interaction(m, c):
    return {"text": "Não mexe com este jogador" if m[1] == "recusada" else "Espera para falar com este jogador", "note": m[2]}


@line(r"O jogo recusou por partilha de IP: .*Nova tentativa em (\d+) min", icon="bi-people")
def _ip_sharing(m, c):
    return {"text": "O jogo recusou: outra conta do mesmo IP falou com este jogador há pouco", "note": f"tenta de novo em {time(int(m[1]) * 60)}"}


# --- ships, asked by every action that sails ------------------------------------------------------

@line(r"(\d+) barco\(s\) mercante\(s\) reservados ficam de fora", image="game/units/barco_mercante.png")
def _held(m, c):
    return {"text": many(m[1], "barco mercante fica reservado", "barcos mercantes ficam reservados"), "note": "não são usados neste envio"}


@line(r"Reserva de mercantes indisponível", image="game/units/barco_mercante.png", calm=True)
def _held_unknown(m, c):
    return {"text": "Não deu para saber quantos mercantes estão reservados", "note": "pergunta de novo antes de enviar"}


# --- what the hub writes ----------------------------------------------------------------------------

@line(r"Conta em controle manual: job em espera", icon="bi-controller")
def _manual(m, c):
    return {"text": "Esperando o controle manual da conta terminar", "note": "volta sozinho"}


@line(r"Reagendado por job relacionado na mesma cadeia raiz; novo ETA em (\d+)s", icon="bi-arrow-repeat", level="debug")
def _moved(m, c):
    return {"text": "Horário ajustado para quando os barcos voltam", "note": f"daqui a {time(m[1])}"}


@line(r"Execucao orfa recuperada apos (\d+)s (.*)", icon="bi-exclamation-triangle")
def _orphan(m, c):
    after = "continua sozinho daqui a pouco" if "recorrente" in m[2] or "continua no job" in m[2] else "a próxima execução já estava marcada" if "ja" in m[2] else ""
    return {"text": "O agente parou no meio desta execução", "note": " · ".join(filter(None, (f"ficou {time(m[1])} sem resposta", after)))}


@line(r"Retomada do loop", icon="bi-arrow-repeat")
def _resumed(m, c):
    return {"text": "Continuando de onde a execução anterior parou", "note": "o agente tinha parado no meio"}


@line(r"Agendamento ignorado manualmente", icon="bi-hand-index")
def _run_now(m, c):
    return {"text": "Você mandou executar agora", "note": "continua em uma execução nova"}


@line(r"Retry manual solicitado|Recomecar solicitado", icon="bi-hand-index")
def _retry(m, c):
    return {"text": "Você mandou tentar de novo", "note": "continua em uma execução nova"}


@line(r"Job destravado manualmente\. Cancelado e reagendado em (\d+) min", icon="bi-hand-index", calm=True)
def _unstuck(m, c):
    return {"text": "Você destravou este job", "note": f"volta em {m[1]}min em uma execução nova"}


@line(r"Workflow retomado\. Reagendado para (\S+)", icon="bi-play-fill")
def _workflow_back(m, c):
    return {"text": "Você retomou", "note": f"volta {clock(m[1])}"}


@line(r"((?:Blackbox nao ficou pronto|\d{3} (?:Server|Client) Error|\S+\(\) (?:got an unexpected|missing|takes) ).*)", icon="bi-x-circle")
def _broke(m, c):
    return {"text": "Parou no meio desta vez", "note": why(m[1])}


@line(r"Nenhum proxy reservado dispon[ií]vel", icon="bi-wifi-off")
def _no_proxy(m, c):
    return {"text": "Nenhum proxy livre para esta conta", "note": "nada foi feito"}
