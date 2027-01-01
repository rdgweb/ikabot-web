"""Pesquisar (18)."""

from __future__ import annotations

import re

from django.utils.html import format_html

from .engine import b, dur, line, time

ACADEMY = "game/buildings/academy.png"


@line(r"Pesquisa global: cidade=(.+?) \| ramos=(.+)", image=ACADEMY)
def _branches(m, c):
    rows = []
    for part in m[2].split("; "):
        found = re.match(r"(.+?): (.+) \((.+?)\)$", part)
        if found:
            done = "atingido" in found[2].lower()
            rows.append([found[1], "completo" if done else found[2], "" if done else "pode pesquisar" if found[3] == "0s" else dur(found[3])])
    if not rows:
        return None
    return {"text": "O próximo de cada ramo", "table": {"head": ["Ramo", "Pesquisa", "Falta"], "rows": rows, "mark": None, "open": True}}


@line(r"Pesquisa concluida \(verificada\): ramo=(.+?) \| descoberta=(.+?) \| proxima=(.+)", image=ACADEMY)
def _done(m, c):
    return {"text": format_html("Descobriu {}", b(m[2])), "note": f"{m[1]} · " + ("ramo completo" if "maximo" in m[3] else f"depois vem {m[3]}"), "tone": "good"}


@line(r"Pesquisa aguardando pontos: ramo=(.+?) \| pesquisa=(.+?) \| custo=(.+?) \| eta=(.+?) \| proximo_em=(\d+)s", icon="bi-hourglass-split")
def _waiting(m, c):
    return {"text": format_html("Juntando pontos para {}", b(m[2])), "note": f"{m[1]} · custa {m[3]} · falta {dur(m[4])}"}


@line(r"Pesquisa sem pontos suficientes: ramo=(.+?) \|", icon="bi-hourglass-split")
def _few(m, c):
    return {"text": format_html("Ainda faltam pontos em {}", b(m[1]))}


@line(r"Pesquisa (?:pulada \(bloqueio conhecido\)|bloqueada por requisito|NAO avancou): ramo=(.+?) \| pesquisa=(.+?) (?:\||—) (?:motivo=|motivo do jogo: )?(.+?)(?:\. (?:Nao|Proximos).*)?$", icon="bi-lock")
def _locked(m, c):
    return {"text": format_html("{} está bloqueada", b(m[2])), "note": f"{m[1]} · {m[3]}"}


@line(r"Nenhuma pesquisa avancou: ramos recusados=(.+?)\. .*em (\d+)s", icon="bi-lock")
def _none(m, c):
    return {"text": "Nenhuma pesquisa avançou", "note": f"{m[1]} · tenta em {time(m[2])}"}


@line(r"Pesquisa encerrada: todos os ramos", icon="bi-check-all")
def _complete(m, c):
    return {"text": "Os ramos escolhidos estão completos", "tone": "good"}


@line(r"Nenhum ramo selecionado|Nenhum dos ramos selecionados", icon="bi-gear")
def _setup(m, c):
    return {"text": "Nenhum ramo escolhido", "note": "edite o job"}


@line(r"Nenhuma cidade com academia", image=ACADEMY)
def _no_academy(m, c):
    return "Nenhuma cidade tem Academia"


@line(r"Pre-check da arvore falhou|Nao foi possivel (?:obter snapshot para pesquisa|persistir estado)", icon="bi-cloud-slash")
def _unread(m, c):
    return {"text": "Uma parte da leitura falhou", "note": "segue mesmo assim"}


@line(r"Falha ao pesquisar: .*retry_em=(\d+)s", icon="bi-x-circle")
def _failed(m, c):
    return {"text": "A pesquisa falhou agora", "note": f"tenta em {time(m[1])}"}
