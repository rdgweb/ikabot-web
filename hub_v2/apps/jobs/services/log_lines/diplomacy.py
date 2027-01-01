"""Verificar Diplomacia (30)."""

from __future__ import annotations

from .engine import b, line, many


@line(r"Verificando inbox de diplomacia", icon="bi-envelope-open", level="debug")
def _opening(m, c):
    return "Abrindo as mensagens do jogo"


@line(r"Inbox: (\d+) mensagens encontradas; (?:(\d+) amigo\(s\)|amigos não lidos)", icon="bi-envelope")
def _inbox(m, c):
    friends = "a lista de amigos não abriu" if m[2] is None else many(m[2], "amigo", "amigos") if m[2] != "0" else ""
    return {"text": many(m[1], "mensagem na caixa", "mensagens na caixa") if m[1] != "0" else "Nenhuma mensagem na caixa", "note": friends}


@line(r"Mensagens salvas no hub: (\d+) \((\d+) novas\)", icon="bi-check-lg", level="debug")
def _saved(m, c):
    return {"text": "Mensagens guardadas na Diplomacia", "note": many(m[2], "nova", "novas") if m[2] != "0" else "nenhuma nova"}


@line(r"Nenhuma mensagem nova não lida", icon="bi-check-lg")
def _nothing(m, c):
    return {"text": "Nenhuma mensagem nova", "tone": "good"}


@line(r"(\d+) mensagem\(ns\) nova\(s\) não lida\(s\)", icon="bi-envelope-exclamation")
def _new(m, c):
    return {"text": b(many(m[1], "mensagem nova", "mensagens novas")), "note": "veja em Diplomacia"}


@line(r"Falha ao salvar mensagens no hub", icon="bi-cloud-slash")
def _unsaved(m, c):
    return {"text": "As mensagens lidas não foram guardadas", "note": "lê de novo na próxima vez"}


@line(r"Erro ao verificar diplomacia", icon="bi-envelope-x")
def _failed(m, c):
    return "As mensagens do jogo não abriram"
