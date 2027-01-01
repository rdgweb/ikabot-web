"""Conduzir Ensaio (26) and Ajustar Cientistas (27)."""

from __future__ import annotations

from django.utils.html import format_html

from .engine import b, line, num, res, why

ACADEMY = "game/buildings/academy.png"


@line(r"Academia: cidade=(.+?) \| cristal=(\d+) \| ensaio=(\d+) RP \| custo=(\d+)", image=ACADEMY)
def _start(m, c):
    return {"text": format_html("Ensaio em {}: {} pontos por {}", b(m[1]), b(num(m[3])), res("crystal", m[4])), "note": f"a cidade tem {num(m[2])} de cristal"}


@line(r"Ensaio indisponivel: cidade=(.+?) \| motivo=(.*)", image=ACADEMY)
def _unavailable(m, c):
    return {"text": format_html("{} não pode fazer o ensaio agora", b(m[1])), "note": "" if m[2].startswith("Experimento indispon") else m[2]}


@line(r"Cristal insuficiente para ensaio: cidade=(.+?) \| disponivel=(\d+) \| custo=(\d+)", image="game/resources/icon_glass.png")
def _no_crystal(m, c):
    return {"text": format_html("Falta cristal em {}: tem {} de {}", b(m[1]), b(num(m[2])), num(m[3]))}


@line(r"Pergaminho de Atena indisponivel em (.+)", image=ACADEMY)
def _no_scroll(m, c):
    return {"text": format_html("Nenhum Pergaminho de Atena em {}", b(m[1])), "note": "o ensaio não foi feito"}


@line(r"Ensaio concluido: cidade=(.+?) \| ganho=(\d+) RP \| cristal_antes=(\d+) \| cristal_depois=(\d+)", image=ACADEMY)
def _done(m, c):
    return {"text": format_html("Ensaio feito em {}: {} pontos de pesquisa", b(m[1]), b(f"+{num(m[2])}")), "note": f"cristal de {num(m[3])} para {num(m[4])}", "tone": "good"}


@line(r"Falha ao conduzir ensaio: (.*)", icon="bi-x-circle")
def _failed(m, c):
    return {"text": "O ensaio não foi feito", "note": why(m[1])}


@line(r"Nenhuma cidade com academia foi selecionada|Cidade da academia nao informada|Academia nao encontrada", image=ACADEMY)
def _setup(m, c):
    return {"text": "A cidade escolhida não tem Academia" if "nao encontrada" in m[0] else "Falta escolher a cidade da Academia", "note": "nada foi feito"}


# --- scientists: one table, a line for each city --------------------------------------------------

@line(r"Cientistas: cidade=(.+?) \| atual=(\d+) \| alvo=(\d+) \| max=(\d+) \| cidadaos=(\d+)", image=ACADEMY)
def _scientists(m, c):
    return {"text": "Cientistas de cada cidade", "columns": ("Cidade", "Tinha", "Pedido", "Máximo", "Cidadãos livres", "Ficou"),
            "part": ("scientists", m[1], {"Tinha": num(m[2]), "Pedido": num(m[3]), "Máximo": num(m[4]), "Cidadãos livres": num(m[5])})}


@line(r"Cientistas ajustados: cidade=(.+?) \| antes=(\d+) \| depois=(\d+)", image=ACADEMY)
def _adjusted(m, c):
    return {"text": "Cientistas de cada cidade", "columns": ("Cidade", "Tinha", "Pedido", "Máximo", "Cidadãos livres", "Ficou"),
            "part": ("scientists", m[1], {"Tinha": num(m[2]), "Ficou": num(m[3])})}


@line(r"Falha ao ajustar cientistas(?: em (.+?))?: (.*)", icon="bi-x-circle")
def _not_adjusted(m, c):
    return {"text": format_html("Os cientistas de {} não mudaram", b(m[1])) if m[1] else "Os cientistas não mudaram", "note": why(m[2])}


@line(r"Nao foi possivel persistir estado da academia", icon="bi-cloud-slash")
def _not_kept(m, c):
    return {"text": "A Academia não foi atualizada no IkaHub", "note": "a próxima leitura corrige"}
