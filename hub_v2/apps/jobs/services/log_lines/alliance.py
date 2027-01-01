"""Sincronizar aliança (703)."""

from __future__ import annotations

from .engine import line

EMBASSY = "game/buildings/embassy.png"


@line(r"Embaixada indisponível", image=EMBASSY)
def _closed(m, c):
    return {"text": "A Embaixada não abriu", "note": "ficam os dados da leitura anterior"}


@line(r"Leitura incompleta, mantida a anterior: (.+)", image=EMBASSY)
def _partial(m, c):
    return {"text": "Uma parte não foi lida", "note": f"{m[1]} · fica a leitura anterior"}


@line(r"Leitura militar da aliança incompleta", image=EMBASSY)
def _military(m, c):
    return {"text": "As tropas da aliança não foram lidas inteiras", "note": "o resto foi atualizado"}


@line(r"Sem permissão na Embaixada, ignorado: (.+)", icon="bi-lock")
def _denied(m, c):
    return {"text": "O seu cargo não mostra tudo", "note": m[1]}


# --- 704, sent once after the confirmation, and 705 ----------------------------------------------------

@line(r"Enviado ao jogo: (\w+) \(uma vez", icon="bi-send", calm=True)
def _sent(m, c):
    what = {"circular": "Circular enviada ao jogo", "interior": "Página interna enviada ao jogo", "exterior": "Página externa enviada ao jogo", "offices": "Cargos enviados ao jogo",
            "rank": "Estatuto do membro enviado ao jogo", "ally": "Dados da aliança enviados ao jogo", "leader": "Troca de liderança enviada ao jogo", "addrank": "Estatuto novo enviado ao jogo"}
    return {"text": what.get(m[1], "Enviado ao jogo"), "note": "uma vez só, nunca repete"}


@line(r"Sem resposta do jogo \(\w+\)\. Não será repetido", icon="bi-question-circle")
def _silent(m, c):
    return {"text": "O jogo não respondeu", "note": "não repete · confira no jogo"}


@line(r"Formulários na tela: ", icon="bi-braces", level="debug", calm=True)
def _forms(m, c):
    return {"text": "O que a tela do jogo mostrou", "note": "detalhes em Texto original"}


@line(r"CAPTURE ", icon="bi-braces", level="debug")
def _capture(m, c):
    return {"text": "Tela da Embaixada guardada", "note": "detalhes em Texto original", "once": True}


@line(r"Captura da Embaixada: (\d+) telas", image=EMBASSY)
def _captured(m, c):
    return {"text": f"{m[1]} telas da Embaixada lidas", "note": "nada foi mudado no jogo", "tone": "good"}


@line(r"(Circular enviada à aliança|Página (?:interna|externa) salva e conferida|Cargos distribuídos e conferidos|Estatuto (?:atribuído|criado) e conferido|Dados da aliança salvos e conferidos|Liderança passada e conferida)\.", icon="bi-check-all")
def _confirmed(m, c):
    from .engine import b

    return {"text": b(m[1]), "tone": "good"}


@line(r"O jogo recusou: (.+)", icon="bi-x-circle")
def _refused(m, c):
    return {"text": "O jogo recusou", "note": m[1]}


@line(r"O jogo não confirmou\.", icon="bi-question-circle")
def _unconfirmed(m, c):
    return {"text": "O jogo não confirmou", "note": "confira no jogo antes de repetir"}


@line(r"(.+?)[.;]? Nada foi enviado\.$", icon="bi-slash-circle")
def _not_sent(m, c):
    return {"text": "Nada foi enviado", "note": m[1].replace("o hub", "o IkaHub")}
