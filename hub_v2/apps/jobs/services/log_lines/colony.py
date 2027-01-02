"""Abandonar Colônia (821)."""

from __future__ import annotations

from django.utils.html import format_html

from .engine import b, line, time

HOUSE = "bi-house-dash"


@line(r"Abandonando colonia para conta", icon=HOUSE)
def _start(m, c):
    return "Abrindo a colônia no jogo"


@line(r"Pedido de abandono enviado para (.+?) \(\d+\)", icon=HOUSE)
def _asked(m, c):
    return {"text": format_html("Pediu para abandonar {}", b(m[1])), "note": "espera o jogo confirmar"}


@line(r"Colonia \d+ removida com sucesso", icon="bi-check-lg")
def _gone(m, c):
    return {"text": b("Colônia abandonada"), "tone": "good"}


@line(r"Aguardando confirmação da saída", icon="bi-hourglass-split")
def _waiting(m, c):
    return "Espera o jogo confirmar a saída"


@line(r"Captcha recusado pelo jogo \((\d+)/(\d+)\)", icon="bi-image")
def _captcha(m, c):
    return {"text": "O jogo recusou a resposta da imagem", "note": f"tentativa {m[1]} de {m[2]}"}


@line(r"Sem resposta para o captcha", icon="bi-image")
def _unanswered(m, c):
    return "Ninguém respondeu a imagem a tempo"


@line(r"Próxima tentativa (com ajuda manual|automática) em (\d+) min", icon="bi-arrow-repeat")
def _retry(m, c):
    return {"text": f"Tenta de novo em {time(int(m[2]) * 60)}", "note": "vai pedir a sua ajuda" if "manual" in m[1] else ""}


@line(r"SEGURANÇA: posição da colônia", icon="bi-shield-exclamation")
def _unsafe(m, c):
    return {"text": "Nada foi abandonado", "note": "não deu para ter certeza de qual é a colônia"}


@line(r"(?:O hub não registrou a saída|Falha ao registrar a confirmação)", icon="bi-cloud-slash")
def _unsaved(m, c):
    return {"text": "O resultado não foi guardado no painel"}


@line(r"Abandon colony failed", icon="bi-x-circle")
def _failed(m, c):
    return "A colônia não foi abandonada"


@line(r"Colonize failed", icon="bi-x-circle")
def _not_founded(m, c):
    return "A colônia não foi fundada"
