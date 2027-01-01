"""Verificar Status (100)."""

from __future__ import annotations

from django.templatetags.static import static
from django.utils.html import format_html

from .engine import CITY, ICONS, RESOURCE_NAMES, b, line, many, num, place, res, why

@line(r"Iniciando verifica[cç][aã]o de status", icon="bi-clipboard-data", level="debug")
def _status(m, c):
    return "Começando a leitura da conta"


@line(r"Servidor: (\S+) \| Email: (.+)", icon="bi-hdd-network", level="debug")
def _server(m, c):
    return {"text": format_html("Servidor {}", m[1]), "note": f"conta {m[2]}"}


@line(r"Conta: (.+?) \| (s\S*)$", icon="bi-person", level="debug")
def _account(m, c):
    return "O jogo não informou o nome da conta nesta entrada" if m[1] == "?" else {"text": format_html("Conta {}", b(m[1])), "note": m[2]}


@line(r"Buscando lista de cidades", icon="bi-list-ul", level="debug")
def _list(m, c):
    return "Pedindo a lista de cidades"


@line(r"Encontradas (\d+) cidades", image=CITY, level="debug")
def _found(m, c):
    return many(m[1], "cidade na conta", "cidades na conta")


@line(r"Buscando dados globais", icon="bi-coin", level="debug")
def _global(m, c):
    return "Lendo ouro, pesquisa, navios e favor"


@line(r"Buscando cidade (\d+)/(\d+) \(id=(\d+)\)", icon="bi-arrow-right-short", level="debug")
def _city_read(m, c):
    return {"text": format_html("Abrindo {}", place(c, m[3])), "note": f"{m[1]} de {m[2]}"}


@line(r"(.+?) — Madeira: ([\d,]+) \| Vinho: ([\d,]+) \| M[aá]rmore: ([\d,]+) \| Cristal: ([\d,]+) \| Enxofre: ([\d,]+)", image="game/city/b/townhall_l.png")
def _city(m, c):
    keys = ("wood", "wine", "marble", "crystal", "sulfur")
    return {"text": b(m[1]), "cells": [(static(f"game/resources/icon_{ICONS[k]}.png"), RESOURCE_NAMES[k], num(m[i + 2])) for i, k in enumerate(keys)]}


@line(r"Buscando dados militares", image="game/buildings/barracks.png", level="debug")
def _military(m, c):
    return "Lendo tropas e frotas de cada cidade"


@line(r"Enviando snapshot ao hub", icon="bi-cloud-arrow-up", level="debug")
def _sending(m, c):
    return "Salvando a leitura"


@line(r"Snapshot enviado com sucesso", icon="bi-cloud-check", level="debug")
def _sent(m, c):
    return "Leitura salva"


@line(r"Premium: (\d+) itens \((\d+) usaveis direto\)", icon="bi-gem")
def _premium(m, c):
    return {"text": many(m[1], "item premium", "itens premium"), "note": f"{m[2]} para usar direto"}


@line(r"Porto: (\d+) mercantes comprados \+ (\d+) bonus", image="game/units/barco_mercante.png")
def _port(m, c):
    return {"text": many(int(m[1]) + int(m[2]), "barco mercante", "barcos mercantes"), "note": f"{m[1]} comprados e {m[2]} de bônus"}


@line(r"Pontuacao total: ([\d,]+) \(ranking #([\d,]+)\)", icon="bi-trophy")
def _score(m, c):
    return {"text": format_html("{} no ranking", b(num(m[2]) + "º")), "note": f"{num(m[1])} pontos"}


@line(r"Alian[cç]a: (.+)", image="game/buildings/embassy.png")
def _alliance(m, c):
    return "Sem aliança" if m[1] == "nenhuma" else format_html("Aliança {}", b(m[1]))


@line(r"Status conclu[ií]do: (\d+) cidades, ouro=([\d,]+)", icon="bi-check-lg")
def _status_done(m, c):
    return {"text": format_html("Leitura completa: {} e {}", many(m[1], "cidade", "cidades"), res("gold", m[2])), "tone": "good"}


# --- what seldom happens --------------------------------------------------------------------------

@line(r"Leitura de templos e milagres agendada|Leitura da Oficina agendada|Sync de edificios agendado", icon="bi-calendar-plus", level="debug")
def _asked_more(m, c):
    return {"text": {"t": "Pediu a leitura dos templos", "O": "Pediu a leitura da Oficina", "e": "Pediu a leitura dos edifícios"}["O" if "Oficina" in m[0] else m[0].split()[2][0]], "note": "a última está velha" if "sem atualizar" in m[0] else ""}


@line(r"Nao foi possivel agendar (?:a leitura dos (templos)|a leitura da (Oficina)|sync de (edificios)): (.*)", icon="bi-calendar-x")
def _not_asked(m, c):
    return {"text": f"A leitura {'dos templos' if m[1] else 'da Oficina' if m[2] else 'dos edifícios'} não foi pedida", "note": why(m[4])}


@line(r"(?:Leitura (premium|do porto|da pontuacao|da aliança) ignorada|Negociante (premium) indisponivel|Detalhamento (da pontuacao) ignorado): (.*)", icon="bi-eye-slash")
def _skipped(m, c):
    part = {"premium": "Os itens premium não foram lidos", "do porto": "O porto não foi lido", "da pontuacao": "A pontuação não foi lida", "da aliança": "A aliança não foi lida"}
    return {"text": "O negociante não foi lido" if m[2] else part[m[1] or m[3]], "note": why(m[4])}


@line(r"Permissões da Embaixada ainda não verificadas", image="game/buildings/embassy.png", calm=True)
def _embassy(m, c):
    return {"text": "O cargo na Embaixada ainda não foi lido", "note": "a Sincronizar Aliança lê"}


@line(r"(?:Falha ao enviar snapshot|Falha no login|Erro inesperado): (.*)|Sessão expirada imediatamente após login", icon="bi-x-circle")
def _broke(m, c):
    what = "A leitura não chegou ao IkaHub" if "snapshot" in m[0] else "Não conseguiu entrar no jogo" if "login" in m[0] else "A leitura parou no meio"
    return {"text": what, "note": why(m[1]) if m[1] else "o jogo fechou a sessão logo depois"}


@line(r"(Militar|Cidades): (?:pagina de )?(\d+) cidade\(s\) nao (?:pode ser lida|puderam ser lidas); mantidos", icon="bi-eye-slash")
def _kept(m, c):
    what = "tropas de " if m[1] == "Militar" else ""
    return {"text": f"Não leu {'as ' if what else ''}{what}{many(m[2], 'cidade', 'cidades')}", "note": "ficam os números da leitura anterior"}
