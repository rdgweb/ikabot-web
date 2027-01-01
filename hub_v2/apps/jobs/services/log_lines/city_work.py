"""What changes a city: Reorganizar (1302) and Demolir Edifícios (1303), Fundar Colônia (820), Dispensar Unidades (1204), Revolta (9002)."""

from __future__ import annotations

from django.utils.html import format_html

from .engine import b, building, line, many, place, time, troops, why

HAMMER = "bi-hammer"


def _told(text) -> str:
    """The short reasons the agent writes without accents."""
    for plain, right in (("nao ha edificio", "não há edifício"), ("edificio", "edifício"), ("posicao", "posição"), ("construcao", "construção"), ("invalid", "inválid"), ("nao ", "não "),
                         ("nivel", "nível"), (" e o que", " é o que"), (" e diferente", " é diferente")):
        text = text.replace(plain, right)
    return text


def _pictured(name) -> dict:
    picture = building(name)[1]
    return {"image": picture} if picture else {"icon": HAMMER}


# --- 1302 -------------------------------------------------------------------------------------------

@line(r"Troca .*? ignorada: (.+)", icon=HAMMER)
def _swap_out(m, c):
    return {"text": "Uma troca de lugar ficou de fora", "note": _told(m[1])}


@line(r"Nenhuma troca valida para salvar", icon=HAMMER)
def _no_swap(m, c):
    return {"text": "Nenhuma troca para fazer", "note": "a cidade ficou como estava"}


@line(r"Salvando (\d+) troca\(s\) na cidade (\d+)", icon=HAMMER)
def _swapping(m, c):
    return format_html("Trocando {} em {}", many(m[1], "edifício de lugar", "edifícios de lugar"), b(place(c, m[2])))


@line(r"Edificios reorganizados: (\d+) troca\(s\) aplicada\(s\), (\d+)", icon="bi-check-all")
def _swapped(m, c):
    return {"text": b(many(m[1], "troca feita", "trocas feitas")), "note": f"{m[2]} de fora" if m[2] != "0" else "", "tone": "good"}


@line(r"O jogo nao ficou com o layout esperado", icon=HAMMER)
def _swap_wrong(m, c):
    return {"text": "Os edifícios não ficaram nos lugares pedidos", "note": "o IkaHub mostra como o jogo ficou"}


@line(r"Falha ao reorganizar edificios: (.*)", icon="bi-x-circle")
def _swap_failed(m, c):
    return {"text": "Os edifícios não trocaram de lugar", "note": why(m[1])}


# --- 1303 -------------------------------------------------------------------------------------------

@line(r"(SIMULACAO )?(.+?) \(posicao \d+, nivel (\d+)\): (?:passaria nas travas para )?(demolir completamente|tirar \d+ nivel\(is\), ate o nivel (\d+))")
def _demolishing(m, c):
    name = building(m[2])[0]
    text = format_html("Demolir {} inteiro", b(f"{name} {m[3]}")) if m[5] is None else format_html("Descer {} do nível {} para o {}", b(name), m[3], b(m[5]))
    seen = ("o jogo não abriu a tela de confirmação" if "NAO abriu" in m.string else "nada é demolido") if m[1] else ""
    return {"text": text, "note": f"só confere · {seen}" if m[1] else "", **_pictured(m[2])}


@line(r"(.+?) \(posicao \d+, nivel (\d+)\) NAO demolido: (.+?)\.$")
def _kept(m, c):
    return {"text": format_html("{} não foi demolido", b(f"{building(m[1])[0]} {m[2]}")), "note": _told(m[3]), **_pictured(m[1])}


@line(r"(.+?) \(posicao \d+\): (?:agora no nivel (\d+)|edificio removido|demolido completamente)")
def _demolished(m, c):
    name = building(m[1])[0]
    return {"text": format_html("{} desceu para o nível {}", b(name), b(m[2])) if m[2] else format_html("{} demolido, o lugar ficou livre", b(name)), "tone": "good", **_pictured(m[1])}


@line(r"(.+?) \(posicao \d+\): (o jogo nao ficou no nivel (\d+)|ficou no nivel 0|estado inesperado)")
def _not_demolished(m, c):
    note = f"devia estar no nível {m[3]} · parou aqui" if m[3] else "está no nível 0 e continua no lugar · confira no jogo" if "nivel 0" in m[2] else "o jogo mostrou algo diferente · parou aqui"
    return {"text": format_html("{} não ficou como pedido", b(building(m[1])[0])), "note": note, **_pictured(m[1])}


@line(r"Aguardando resolucao manual do captcha", icon="bi-image")
def _captcha(m, c):
    return {"text": "Esperando você responder a imagem do jogo", "note": "a demolição inteira pede"}


@line(r"(.+?): (?:a tela de demolicao completa veio sem a imagem|falha ao resolver o captcha|captcha sem solucao|o jogo nao aceitou o captcha).*?\(tentativa (\d+)\)", icon="bi-image")
def _captcha_failed(m, c):
    what = "O jogo não mostrou a imagem" if "sem a imagem" in m[0] else "O jogo recusou a resposta da imagem" if "nao aceitou" in m[0] else "A imagem ficou sem resposta"
    return {"text": what, "note": f"{building(m[1])[0]} · tentativa {m[2]}"}


@line(r"SIMULACAO: nada sera demolido", icon="bi-eye")
def _dry(m, c):
    return {"text": "Só confere, nada é demolido"}


@line(r"Simulacao concluida: (\d+) item\(ns\) passariam, (\d+)", icon="bi-eye")
def _dry_done(m, c):
    return {"text": format_html("{} seriam demolidos", b(m[1])), "note": f"{m[2]} ficariam de fora · nada foi demolido"}


@line(r"Demolicao: (\d+) concluido\(s\), (\d+) pulado\(s\), (\d+) com falha", icon="bi-check-all")
def _demolition_done(m, c):
    left = " · ".join(filter(None, (f"{m[2]} de fora" if m[2] != "0" else "", f"{m[3]} com falha" if m[3] != "0" else "")))
    return {"text": b(many(m[1], "edifício demolido ou rebaixado", "edifícios demolidos ou rebaixados")), "note": left, "tone": "" if m[3] != "0" else "good"}


@line(r"Falha ao (?:demolir \(.*?\)|refletir (?:a demolicao|o novo layout) no snapshot): (.*)", icon="bi-x-circle")
def _demolish_failed(m, c):
    if "refletir" in m[0]:
        return {"text": "A cidade mostrada no IkaHub não mudou", "note": "a próxima leitura corrige"}
    return {"text": "A demolição parou", "note": f"{why(m[1])} · o que já foi demolido continua assim"}


@line(r"Jogo: (.+)", icon="bi-chat-left-text")
def _game_said(m, c):
    return {"text": "O jogo respondeu", "note": why(m[1])}


# --- 820 --------------------------------------------------------------------------------------------

@line(r"Colonizando para conta \S+ \| fase=(\w+)", icon="bi-house-add", level="debug")
def _colonizing(m, c):
    return "Conferindo se a colônia já foi fundada" if m[1] == "wait_founding" else "Abrindo a ilha no jogo"


@line(r"Colonia ainda nao apareceu", icon="bi-hourglass-split")
def _not_yet(m, c):
    return {"text": "A colônia ainda não foi fundada", "note": "confere de novo"}


@line(r"Colonia fundada detectada: (.+?) \(\d+\)", icon="bi-house-check")
def _founded(m, c):
    return {"text": format_html("Colônia fundada: {}", b(m[1])), "tone": "good"}


@line(r"Preview colonizacao ok: ilha \S+ pos visual (\d+) req \S+, chegada (.+)", icon="bi-house-add", level="debug")
def _preview(m, c):
    return {"text": "O lugar está livre", "note": f"lugar {m[1]} da ilha" + (f" · chegada {m[2]} do jogo" if m[2] != "-" else "")}


@line(r"(.+?) \| aguardando (\d+)s pela fundacao", image="game/units/barco_mercante.png")
def _sailing(m, c):
    return {"text": b("Os barcos saíram para fundar a colônia"), "note": f"confere em {time(m[2])}", "tone": "good"}


@line(r"Colonize failed: (.*)", icon="bi-x-circle")
def _not_founded(m, c):
    return {"text": "A colônia não foi fundada", "note": why(m[1])}


# --- 1204 -------------------------------------------------------------------------------------------

@line(r"Dispensa não confirmada|Nenhuma unidade escolhida para dispensar", icon="bi-gear")
def _dismiss_setup(m, c):
    return {"text": "Falta confirmar a dispensa" if m[0][0] == "D" else "Falta escolher as unidades", "note": "nada foi feito"}


@line(r"Cidade (\d+): dispensado (.+)", icon="bi-person-dash")
def _dismissed(m, c):
    return {"text": format_html("Dispensadas em {}: {}", b(place(c, m[1])), troops(m[2])), "tone": "good"}


@line(r"Cidade (\d+): (?:nenhuma das unidades escolhidas está na cidade \((\w+)\)|falha ao dispensar \((\w+)\): (.*))", icon="bi-person-dash")
def _not_dismissed(m, c):
    if m[2]:
        return {"text": format_html("{} não tem {}", b(place(c, m[1])), "esses barcos" if m[2] == "fleet" else "essas tropas"), "note": "nada foi dispensado"}
    return {"text": format_html("As unidades de {} não foram dispensadas", b(place(c, m[1]))), "note": why(m[4])}


# --- 9002 -------------------------------------------------------------------------------------------

@line(r"Revolt: iniciando contra (frotas|tropas) em (.+?) \(id=", icon="bi-fire")
def _revolt(m, c):
    return format_html("Revolta contra as {} em {}", m[1], b(m[2]))


@line(r"O porto nao esta ocupado|Esta cidade nao esta ocupada", icon="bi-fire")
def _free(m, c):
    return {"text": "O porto não está ocupado" if "porto" in m[0] else "A cidade não está ocupada", "note": "nada a fazer"}


@line(r"Revolta iniciada: (.*)", icon="bi-fire")
def _revolted(m, c):
    return {"text": b("Revolta iniciada"), "note": why(m[1]), "tone": "good"}


@line(r"Revolta falhou: (.*)", icon="bi-fire")
def _revolt_failed(m, c):
    return {"text": "A revolta não começou", "note": why(m[1])}


@line(r"Revolta \((?:frotas|tropas)\) sem confirmacao explicita do jogo para (.+)", icon="bi-question-circle")
def _revolt_unknown(m, c):
    return {"text": format_html("O jogo não confirmou a revolta em {}", b(m[1])), "note": "confira no jogo"}


@line(r"(?:Snapshot ajustado apos revolta|Nao foi possivel ajustar snapshot apos revolta|Check Status pos-revolta nao agendado|Nao foi possivel agendar Check Status apos revolta)", icon="bi-arrow-clockwise")
def _after_revolt(m, c):
    return {"text": "Cidade atualizada no IkaHub"} if m[0].startswith("Snapshot") else {"text": "A cidade mostrada no IkaHub não mudou", "note": "a próxima leitura corrige"}
