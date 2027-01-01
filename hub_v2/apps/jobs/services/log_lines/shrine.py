"""Santuário em Loop (1007) and Trocar Favor (39)."""

from __future__ import annotations

import re

from django.utils.html import format_html

from .engine import b, line, many, num, time, why

FAVOR, SHRINE = "game/gods/favor.png", "game/buildings/shrineOfOlympus_l.png"
GODS = {"dioni": "dionysus", "tique": "tyche", "teia": "theia", "hefes": "hephaestus", "pan": "pan", "pluto": "plutus"}


def _god(name) -> dict:
    found = next((picture for start, picture in GODS.items() if name.lower().startswith(start)), "favor")
    return {"image": f"game/gods/{found}.png"}


@line(r"Santuario: (.+?) \| nivel=(\d+) \| favor=(\d+) \| deuses=(.*?) \| cidades_extra=(\d+)", image=SHRINE)
def _start(m, c):
    return {"text": format_html("Santuário de {} com {} de favor", b(m[1]), b(num(m[3]))), "note": f"cuida de {m[4]}" if m[4] else ""}


@line(r"Em graça: (.+)", icon="bi-brightness-high")
def _grace(m, c):
    return {"text": "Deuses com graça ativa", "note": " · ".join(f"{name} por mais {time(int(h) * 3600 + int(mins) * 60)}" for name, h, mins in re.findall(r"(\w+) \((\d+)h(\d+)\)", m[1])) or m[1]}


@line(r"Favor doado para (.+)", image=FAVOR)
def _donated(m, c):
    return {"text": format_html("Favor doado para {}", b(m[1])), "tone": "good", **_god(m[1])}


@line(r"Barras: (.+?)(?: \| favor (\d+) \(reserva (\d+)\))?$", image=FAVOR)
def _bars(m, c):
    told = " · ".join(f"{name} {num(end)} de {num(top)}, +{num(more)}" for name, more, end, top in re.findall(r"(\w+) \+(\d+) → (\d+)/(\d+)", m[1]))
    return {"text": "Barras dos deuses completadas", "note": " · ".join(filter(None, (told or m[1], f"sobram {num(m[2])} de favor" if m[2] else ""))), "tone": "good"}


@line(r"Deuses ignorados por pesquisa ausente: (.+)", icon="bi-lock")
def _locked(m, c):
    return {"text": format_html("Sem pesquisa para {}", b(m[1])), "note": "ficam de fora"}


@line(r"Sem cidade adorando \(favor não doado\): (.+)", icon="bi-house-dash")
def _unworshipped(m, c):
    return {"text": format_html("Nenhuma cidade adora {}", b(m[1])), "note": "nenhum favor foi doado"}


@line(r"(.+?) continua sem graça depois da doação", icon="bi-question-circle")
def _no_grace(m, c):
    return {"text": format_html("{} continua sem graça depois da doação", b(m[1]))}


@line(r"Todos os deuses em graça; proxima verificacao em (\d+)s", icon="bi-check-lg")
def _all(m, c):
    return {"text": "Todos os deuses estão com graça", "note": f"confere em {time(m[1])}", "tone": "good"}


@line(r"(?:Loop do santuario aguardando favor|Favor insuficiente): atual=(\d+) \| necessario=(\d+) \| (?:proximo_em|recheck_em)=(\d+)s", image=FAVOR)
def _waiting(m, c):
    return {"text": format_html("Falta favor: tem {} de {}", b(num(m[1])), num(m[2])), "note": f"confere em {time(m[3])}"}


@line(r"Loop do santuario concluido: favor_restante=(\d+) \| proximo_em=(\d+)s", icon="bi-check-lg")
def _done(m, c):
    return {"text": format_html("Pronto, sobram {} de favor", b(num(m[1]))), "note": f"confere em {time(m[2])}", "tone": "good"}


@line(r"Erro no loop do santuario: .*retry_em=(\d+)s", icon="bi-x-circle")
def _failed(m, c):
    return {"text": "O santuário falhou agora", "note": f"tenta em {time(m[1])}"}


@line(r"Snapshot antigo para santuario", icon="bi-clock-history", calm=True)
def _old(m, c):
    return {"text": "A última leitura da conta está velha", "note": "pediu uma nova"}


@line(r"Nenhum Santuario|Nenhum deus selecionado", icon="bi-gear")
def _none(m, c):
    return "Nenhuma cidade tem Santuário" if "Santuario" in m[0] else {"text": "Nenhum deus escolhido", "note": "edite o job"}


@line(r"Nao foi possivel persistir estado do santuario", icon="bi-cloud-slash")
def _unsaved(m, c):
    return {"text": "O estado do santuário não foi guardado"}


# --- Trocar Favor (39) ----------------------------------------------------------------------------

@line(r"Favor trocado: (.+?) por (\d+) \((.+?)\)(?: \| (.+?): \+(\d+))? \| favor (\d+)", image=FAVOR)
def _traded(m, c):
    prize = re.sub(r"^(\d{4,})", lambda n: num(n[1]), m[1])
    notes = [f"custou {num(m[2])} de favor, sobram {num(m[6])}", f"chegou em {m[4]}" if m[4] else "", "" if m[3] == "sua ordem" else m[3]]
    return {"text": format_html("Trocou favor por {}", b(prize)), "note": " · ".join(filter(None, notes)), "tone": "good"}


@line(r"Favor (\d+) \| guardado (\d+) \| livre (\d+) \| (.+)", image=FAVOR)
def _saving(m, c):
    saving = m[4].startswith("juntando")
    return {"text": "Juntando favor para a próxima troca" if saving else "Nenhuma recompensa escolhida está livre agora", "note": f"tem {num(m[1])}, guarda {num(m[2])}"}


@line(r"Trocar Favor concluido: trocas=(\d+) \| favor=(\d+) \| proxima em (\d+)s", icon="bi-check-lg")
def _traded_all(m, c):
    return {"text": many(m[1], "troca feita", "trocas feitas") if m[1] != "0" else "Nenhuma troca agora", "note": f"tem {num(m[2])} de favor · volta em {time(m[3])}", "tone": "good" if m[1] != "0" else ""}


@line(r"(.+?): o jogo nao confirmou a troca", icon="bi-question-circle")
def _unconfirmed(m, c):
    return {"text": format_html("O jogo não confirmou a troca por {}", b(m[1])), "note": "não tenta de novo agora"}


@line(r"(?:Santuario nao lido|Nao foi possivel ver as cidades no hub), nenhum favor gasto", icon="bi-cloud-slash")
def _not_spent(m, c):
    return {"text": "O Santuário não foi lido" if m[0].startswith("San") else "As cidades não foram lidas", "note": "nenhum favor foi gasto"}


@line(r"Nenhuma recompensa escolhida|Nao foi possivel guardar as recompensas", icon="bi-gear")
def _no_prize(m, c):
    return {"text": "Nenhuma recompensa escolhida", "note": "edite o job"} if m[0].startswith("Nenhuma") else {"text": "As recompensas não foram guardadas no painel"}


# --- 5, once, and 36, the god of each city -----------------------------------------------------------

@line(r"Santuario ativado uma vez: favor_restante=(\d+)", image=SHRINE)
def _once(m, c):
    return {"text": "Santuário ativado", "note": f"sobram {num(m[1])} de favor", "tone": "good"}


@line(r"Erro ao ativar santuario: (.*) \| retry_em=(\d+)s", image=SHRINE)
def _not_activated(m, c):
    return {"text": "O santuário não foi ativado", "note": f"{why(m[1])} · tenta de novo em {time(m[2])}"}


@line(r"Nenhum Santuario dos Deuses encontrado", image=SHRINE)
def _no_shrine(m, c):
    return {"text": "Nenhuma cidade tem Santuário dos Deuses", "note": "nada foi feito"}


@line(r"Nenhuma cidade para mudar|Todas as cidades ja adoram o deus escolhido", icon="bi-check-lg")
def _nothing_to_change(m, c):
    return "Nenhuma cidade para mudar" if m[0].startswith("Nenhuma") else "Todas as cidades já adoram o deus escolhido"


@line(r"(.+?): (adora|nao passou a adorar) (.+)", image=SHRINE)
def _worships(m, c):
    changed = m[2] == "adora"
    return {"text": format_html("{} agora adora {}" if changed else "{} não passou a adorar {}", b(m[1]), b(m[3])), "tone": "good" if changed else "", **_god(m[3])}


@line(r"O santuario nao aceita mais cidades agora; ficaram de fora: (.+)", image=SHRINE)
def _no_room(m, c):
    return {"text": "O santuário está cheio", "note": f"ficaram de fora: {m[1]}"}


@line(r"Nova tentativa para (\d+) cidade\(s\) em (\d+) h \((\d+)/(\d+)\)", icon="bi-arrow-repeat")
def _again(m, c):
    return {"text": f"Tenta de novo em {m[2]}h", "note": f"{many(m[1], 'cidade', 'cidades')} · tentativa {m[3]} de {m[4]}"}


@line(r"Favor insuficiente para a graça de (.+?) \((\d+)\)", image=FAVOR)
def _no_favor(m, c):
    return {"text": format_html("Falta favor para a graça de {}", b(m[1])), "note": f"tem {num(m[2])} de 100", **_god(m[1])}


@line(r"Graça renovada: (.+)", image=FAVOR)
def _renewed(m, c):
    return {"text": format_html("Graça renovada: {}", b(m[1])), "tone": "good"}
