"""Alerta de Ataques (701): the military advisor and the rounds of the combats."""

from __future__ import annotations

from django.utils.html import format_html

from .engine import b, dur, line, many, num, time


@line(r"Coleta militar: (\d+) relatórios lidos", icon="bi-envelope-paper", level="debug")
def _reports(m, c):
    return {"text": many(m[1], "relatório de combate na lista", "relatórios de combate na lista")}


@line(r"Advisor militar: movimentos=(\d+) \| hostis=(\d+) \| alertaveis=(\d+) \| novos=(\d+)", icon="bi-shield-check")
def _advisor(m, c):
    sailing = many(m[1], "movimento no mar", "movimentos no mar") if m[1] != "0" else "nada no mar"
    if m[2] == "0":
        return {"text": "Nenhum ataque vindo", "note": sailing, "tone": "good"}
    notes = [f"{m[4]} {'novo' if m[4] == '1' else 'novos'}" if m[4] != "0" else "já avisado" if m[3] != "0" else "fora do que você pediu para avisar", sailing]
    return {"text": b(many(m[2], "ataque vindo", "ataques vindo")), "note": " · ".join(notes), "icon": "bi-shield-exclamation"}


@line(r"Ataque detectado: (.*?) \| (.*?) \((.*?)\) -> (.*?) \| tropas=(.*?) \| frotas=(.*?) \| eta=(.*)", icon="bi-shield-exclamation")
def _attack(m, c):
    force = [f"{num(count)} {name}" for count, name in ((m[5], "tropas"), (m[6], "frotas")) if count not in ("0", "None", "", "?")]
    return {"text": format_html("{} ataca {}", b(m[2] or "Alguém"), b(m[4])), "note": " · ".join(filter(None, (m[1], f"sai de {m[3]}" if m[3] else "", *force, f"chega em {dur(m[7])}")))}


@line(r"Ataque ativo", icon="bi-stopwatch")
def _active(m, c):
    return {"text": "Há ataque em andamento", "note": "olha de novo a cada 2min até acabar"}


@line(r"(\d+) combate\(s\) em andamento — próxima verificação em (\d+) min(.*)", icon="bi-stopwatch")
def _fighting(m, c):
    return {"text": many(m[1], "combate em andamento", "combates em andamento"), "note": f"olha de novo em {time(int(m[2]) * 60)}" + (", depois do próximo round" if "round" in m[3] else "")}


@line(r"Ataque seu a caminho — próxima verificação em (\d+) min", icon="bi-stopwatch")
def _own(m, c):
    return {"text": "Um ataque seu está a caminho", "note": f"olha de novo em {time(int(m[1]) * 60)}, logo depois de ele chegar"}


@line(r"Movimento a caminho — próxima verificação em (\d+) min", icon="bi-stopwatch", level="debug")
def _moving(m, c):
    return {"text": "Há barcos no mar", "note": f"olha de novo em {time(int(m[1]) * 60)}, quando o próximo chegar"}


@line(r"Combate (\d+) \((.*?)\): (\d+) round\(s\) (novo|levado)\(s\)[^—.]*(?:— (encerrado|em andamento))?", icon="bi-journal-text")
def _combat(m, c):
    if m[4] == "levado":
        return {"text": format_html("Combate antigo em {} guardado", m[2]), "note": f"{many(m[3], 'round', 'rounds')}, sem aviso", "level": "debug"}
    return {"text": format_html("Combate em {}: {}", b(m[2]), "acabou" if m[5] == "encerrado" else "continua"), "note": many(m[3], "round novo", "rounds novos")}


@line(r"Combate (\d+): (falha nos rounds|o resumo falhou|sem resumo|o Hub não guardou)", icon="bi-journal-x")
def _combat_failed(m, c):
    return {"text": "Um combate ainda não pôde ser lido", "note": "segue sem o resumo" if m[2] == "o resumo falhou" else "tenta de novo na próxima vez"}


@line(r"Lista de combates não pôde ser lida", icon="bi-journal-x")
def _list_failed(m, c):
    return {"text": "A lista de combates não abriu", "note": "os ataques foram conferidos mesmo assim"}


@line(r"A Embaixada não respondeu", icon="bi-building")
def _embassy(m, c):
    return {"text": "A Embaixada não respondeu", "note": "os ataques contra a sua conta foram conferidos"}


@line(r"Falha ao varrer advisor militar", icon="bi-shield-x")
def _failed(m, c):
    return {"text": "Não deu para conferir os ataques agora", "note": "tenta de novo na próxima vez"}


@line(r"Movimentos não foram salvos no hub", icon="bi-cloud-slash")
def _unsaved(m, c):
    return {"text": "Os movimentos lidos não foram guardados", "note": "a tela de Movimentos atualiza na próxima vez"}
