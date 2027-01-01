"""Login Diário (6)."""

from __future__ import annotations

from django.utils.html import format_html

from .engine import b, line, many, num, time

FAVOR, GIFT, AMBROSIA = "game/gods/favor.png", "bi-gift", "game/resources/icon_ambrosia.png"


@line(r"Collecting daily login bonus", icon=GIFT, level="debug")
def _start(m, c):
    return "Buscando o bônus do dia"


@line(r"Daily tasks: cidade=(.+?) \| favor=(\d+)/(\d+) \| tarefas=(\d+)/(\d+) \| coletaveis=(\d+)", image=FAVOR)
def _before(m, c):
    ready = many(m[6], "pronta para recolher", "prontas para recolher") if m[6] != "0" else "nenhuma para recolher"
    return {"text": format_html("Favor {} de {}", b(num(m[2])), num(m[3])), "note": f"{m[4]} de {m[5]} tarefas feitas, {ready} · {m[1]}"}


@line(r"Passada de coleta: bonus diario ja enviado", icon=GIFT, level="debug")
def _sweep(m, c):
    return {"text": "O bônus de hoje já foi recebido", "note": "veio só recolher favor"}


@line(r"Bonus diario enviado para (.+)", icon=GIFT)
def _bonus(m, c):
    return {"text": format_html("Bônus do dia recebido em {}", b(m[1])), "tone": "good"}


@line(r"Favor cheio; (\d+) tarefa", image=FAVOR)
def _full(m, c):
    return {"text": "O favor está cheio", "note": f"{many(m[1], 'tarefa espera', 'tarefas esperam')} sobrar lugar"}


@line(r"Favor recolhido da task \d+: (.+)", image=FAVOR)
def _collected(m, c):
    return {"text": "Favor recolhido", "note": m[1].rstrip("."), "tone": "good"}


@line(r"Fonte de ambrosia (coletada|nao estava ativa)", image=AMBROSIA)
def _fountain(m, c):
    if m[1] == "coletada":
        return {"text": "Ambrosia da fonte recolhida", "tone": "good"}
    return {"text": "A fonte de ambrosia está vazia", "level": "debug"}


@line(r"Cineteatro disponivel", icon="bi-film")
def _theatre(m, c):
    return {"text": "O cineteatro tem recompensa", "note": "vai no resumo do dia no Telegram"}


@line(r"Login diario concluido: favor=(\d+)/(\d+) \| tarefas=(\d+)/(\d+) \| coletadas=(\d+) \| pendentes=(\d+) \| proxima=(.+?) em (\d+)s", icon="bi-check-lg")
def _done(m, c):
    notes = [many(m[5], "tarefa recolhida", "tarefas recolhidas") if m[5] != "0" else "nada recolhido", f"{many(m[6], 'esperando', 'esperando')}" if m[6] != "0" else "",
             f"{'volta a recolher' if 'coleta' in m[7] else 'volta depois da virada do dia'} em {time(m[8])}"]
    return {"text": format_html("Pronto: favor {} de {}", b(num(m[1])), num(m[2])), "note": " · ".join(filter(None, notes)), "tone": "good"}


@line(r"Daily login failed: (.+)", icon="bi-x-circle")
def _failed(m, c):
    return {"text": "O login diário não foi feito", "note": "a sessão caiu logo depois de entrar" if "expirou" in m[1] else ""}


@line(r"Login diario: falha; nova tentativa em (\d+)s", icon="bi-arrow-repeat", calm=True)
def _retry(m, c):
    return f"Tenta de novo em {time(m[1])}"


@line(r"Recompensas do favor nao lidas|Falha ao informar o estado do cineteatro|Nao foi possivel persistir estado", icon="bi-cloud-slash")
def _unread(m, c):
    return {"text": "As recompensas do favor não foram lidas" if "Recompensas" in m[0] else "O estado do dia não foi guardado", "note": "tenta na próxima vez"}
