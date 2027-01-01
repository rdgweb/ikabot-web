"""Enviar Mensagem (31) and Compartilhamento de IP (32)."""

from __future__ import annotations

from django.utils.html import format_html

from .engine import b, line, many, why


def _sent(kind) -> str:
    return {"50": "Mensagem enviada", "60": "Tratado comercial proposto", "77": "Tratado cultural proposto"}.get(str(kind), "Pedido enviado")


@line(r"(Aceitando|Recusando) tratado cultural de player_id=", icon="bi-envelope-paper", level="debug")
def _answering(m, c):
    return f"{m[1]} o tratado cultural"


@line(r"Tratado (aceito|recusado)", icon="bi-envelope-paper")
def _answered(m, c):
    return {"text": format_html("Tratado cultural {}", b(m[1])), "tone": "good"}


@line(r"Enviando msg para player_id=\S+ msg_type=(\d+)", icon="bi-send", level="debug")
def _sending(m, c):
    return "Enviando ao jogador"


@line(r"Enviado \(tipo (\d+)\)", icon="bi-send-check")
def _done(m, c):
    return {"text": _sent(m[1]), "tone": "good"}


@line(r"Erro ao enviar diplomacia: (.*)", icon="bi-x-circle")
def _failed(m, c):
    return {"text": "O jogo não aceitou", "note": why(m[1])}


@line(r"Partilha verificada no jogo: (\d+) parceiro", icon="bi-people")
def _read(m, c):
    return {"text": "Partilha de IP lida no jogo", "note": many(m[1], "parceiro", "parceiros"), "tone": "good"}


@line(r"Partilha: (\d+) de (\d+) acordo\(s\) fechado", icon="bi-check-all")
def _closed(m, c):
    return {"text": format_html("{} de {} acordos fechados", b(m[1]), m[2]), "tone": "good" if m[1] == m[2] else ""}


@line(r"Partilha: leitura final de (.+?) falhou: (.*)", icon="bi-eye-slash")
def _not_read(m, c):
    return {"text": format_html("{} não foi lida no fim", b(m[1])), "note": why(m[2])}


@line(r"Partilha: (.+?) e (.+?) -- (?:acordo ativo|não fechou: (.*))", icon="bi-people")
def _pair(m, c):
    if m[3] is None:
        return {"text": format_html("{} e {} com acordo ativo", b(m[1]), b(m[2])), "tone": "good"}
    return {"text": format_html("{} e {} sem acordo", b(m[1]), b(m[2])), "note": why(m[3])}


@line(r"Partilha: (.*?)\. Verifique o estado", icon="bi-x-circle")
def _broke(m, c):
    return {"text": "A partilha não foi feita", "note": f"{why(m[1])} · confira no jogo antes de repetir"}
