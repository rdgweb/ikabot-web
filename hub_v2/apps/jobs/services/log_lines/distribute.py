"""Distribuir Recursos (3); the shipments it asks for are told by transport.py."""

from __future__ import annotations

import re

from django.utils.html import format_html

from .engine import RESOURCE_NAMES, SPELLED, amounts, b, line, many, num, time

SHIP = "game/units/barco_mercante.png"
SUMS = ("Recurso", "Estoque", "Guardado para obra", "Falta", "Sobra", "Cidades fora da média")


def _sum(resource, **found):
    name = RESOURCE_NAMES.get(SPELLED.get(resource, resource), resource)
    return {"text": "Conta de cada recurso", "columns": SUMS, "icon": "bi-calculator", "blank": "0", "part": ("distribution", name, {key.replace("_", " "): value for key, value in found.items()})}


@line(r"Tolerancia (\w+): \d+% da media \([\d,]+\) = [\d,]+ \| (\d+) cidade\(s\) fora da faixa")
def _band(m, c):
    return _sum(m[1], Cidades_fora_da_média=m[2])


@line(r"Reservado para obras em (\w+): ([\d,]+) de ([\d,]+)")
def _reserved(m, c):
    return _sum(m[1], Guardado_para_obra=num(m[2]), Estoque=num(m[3]))


@line(r"Planejamento (\w+): cidades=\d+ \| estoque_total=([\d,]+) \| necessidade_total=([\d,]+) \| disponivel_total=([\d,]+)")
def _planned(m, c):
    return _sum(m[1], Estoque=num(m[2]), Falta=num(m[3]), Sobra=num(m[4]))


@line(r"Reservas ativas de construcao detectadas em (\d+) cidade", icon="bi-lock", level="debug")
def _kept(m, c):
    return {"text": many(m[1], "cidade tem recurso guardado para obra", "cidades têm recurso guardado para obra"), "note": "não entra na divisão"}


@line(r"Frota \((.+?)\): (\d+) mercante\(s\) livre\(s\)(?:, (\d+) já contado\(s\) para envios pendentes)? \| capacidade/navio=(\d+)", image=SHIP)
def _fleet(m, c):
    return {"text": b(many(m[2], "barco mercante livre", "barcos mercantes livres")), "note": " · ".join(filter(None, (f"cabem {num(m[4])} em cada", f"{m[3]} já contados para envios pedidos" if m[3] else "")))}


@line(r"Plano gerou (\d+) rotas; selecionando até (\d+)", icon="bi-signpost-split", calm=True)
def _routes(m, c):
    return {"text": many(m[1], "envio possível", "envios possíveis"), "note": f"até {m[2]} por rodada"}


@line(r"(\d+) rota\(s\) ficaram para depois por falta de navio", icon="bi-hourglass-split")
def _later(m, c):
    return {"text": many(m[1], "envio fica para a próxima rodada", "envios ficam para a próxima rodada"), "note": "por falta de barco livre"}


@line(r"Frota insuficiente para (.+?) -> (.+?): ([\d,]+) pede (\d+) mercante\(s\) e há (\d+)", image=SHIP, calm=True)
def _few_ships(m, c):
    return {"text": "Envios esperando barco", "columns": ("Envio", "Quanto", "Barcos que pede", "Livres"), "counts": ("envio", "envios"),
            "part": ("waiting", f"{m[1]} → {m[2]}", {"Quanto": num(m[3]), "Barcos que pede": m[4], "Livres": m[5]})}


@line(r"Rota (.+?) -> (.+?) reduzida de ([\d,]+) para ([\d,]+): é o que (\d+) mercante", image=SHIP)
def _trimmed(m, c):
    return {"text": format_html("{} → {} leva {} agora", b(m[1]), b(m[2]), b(num(m[4]))), "note": f"é o que cabe em {many(m[5], 'barco livre', 'barcos livres')} · eram {num(m[3])}"}


@line(r"\s*↳ (mercante|cargueiro) × (\d+) \(([\d,]+)\)(?: — cargueiros restantes: (\d+))?", image=SHIP, level="debug")
def _ships(m, c):
    freight = m[1] == "cargueiro"
    told = {"text": many(m[2], *(("cargueiro leva", "cargueiros levam") if freight else ("barco mercante leva", "barcos mercantes levam"))) + f" {num(m[3])}"}
    return {**told, "note": f"sobram {m[4]} livres" if m[4] else "", "image": "game/units/cargueiro.png" if freight else SHIP}


@line(r"Job de remessa criado: (.+?) -> (.+?) \| total=([\d,]+) \| (.+)", image=SHIP)
def _asked(m, c):
    return {"text": format_html("Envio pedido {} → {}: {}", b(m[1]), b(m[2]), amounts(m[4])), "tone": "good"}


@line(r"Rota ja coberta por transporte ativo: (.+?) -> (.+?) \|.*?ativo=(.+)", image=SHIP, level="debug")
def _covered(m, c):
    return {"text": format_html("{} → {} já está a caminho", m[1], m[2]), "note": amounts(m[3])}


@line(r"Rota parcialmente coberta por transporte ativo: (.+?) -> (.+?) \|.*?ativo=(.+?) \| restante=(.+)", image=SHIP, level="debug")
def _partly(m, c):
    return {"text": format_html("{} → {} já leva {}", m[1], m[2], amounts(m[3])), "note": format_html("ainda faltam {}", amounts(m[4]))}


@line(r"Resto de ([\d,]+) em (.+?) -> (.+?) abaixo do mínimo útil de ([\d,]+)", image=SHIP, level="debug")
def _rest(m, c):
    return {"text": format_html("{} → {}: {} ficam para juntar mais", m[2], m[3], num(m[1])), "note": f"manda a partir de {num(m[4])}"}


@line(r"Rota (.+?) -> (.+?) ficaria com ([\d,]+), abaixo do mínimo útil de ([\d,]+)", image=SHIP, level="debug")
def _too_small(m, c):
    return {"text": format_html("{} → {}: só {} cabem", m[1], m[2], num(m[3])), "note": f"manda a partir de {num(m[4])}"}


@line(r"Rota (.+?) -> (.+?) adiada: .* sem ponto de ação livre", icon="bi-lightning")
def _tired(m, c):
    return {"text": format_html("{} → {} espera", b(m[1]), b(m[2])), "note": f"{m[1]} sem pontos de ação"}


@line(r"Armazém cheio em (.+?): (.+?) — tentando", image="game/buildings/warehouse.png")
def _full(m, c):
    found = re.findall(r"(\w+) \(livre=([\d,]+)\)", m[2])
    return {"text": format_html("Armazém cheio em {}", b(m[1])), "note": " · ".join(f"{RESOURCE_NAMES.get(SPELLED.get(key, key), key).lower()}: cabem {num(free)}" for key, free in found) or m[2]}


@line(r"(.+?) fica de fora como doadora neste ciclo: sem ponto de ação", icon="bi-lightning", calm=True)
def _no_points(m, c):
    return {"text": format_html("{} não manda nada agora", b(m[1])), "note": "sem pontos de ação"}


@line(r"(.+?) fica de fora como doadora neste ciclo: já tem ([\d,]+) na fila do porto", image="game/buildings/port.png", calm=True)
def _queue(m, c):
    return {"text": format_html("{} não manda nada agora", b(m[1])), "note": f"o porto ainda carrega {num(m[2])}"}


@line(r"(.+?) fica de fora como doadora: (sem porto|porto nível (\S+)), carrega ~([\d,]+)/h \(uma rota de ([\d,]+) levaria ([\d.]+)h; limite de (\d+) min", image="game/buildings/port.png", calm=True)
def _slow_port(m, c):
    return {"text": format_html("{} não manda: {}", b(m[1]), "não tem porto" if not m[3] else f"o porto {m[3]} é lento"),
            "note": f"carregar {num(m[5])} levaria {time(float(m[6]) * 3600)}, o limite é {time(int(m[7]) * 60)}"}


@line(r"Porto bloqueado em (\d+) cidade\(s\): (.+?)\. Fora da distribuicao", image="game/buildings/port.png")
def _blocked(m, c):
    return {"text": b(many(m[1], "porto bloqueado", "portos bloqueados")), "note": f"{m[2]} · volta quando o bloqueio acabar"}


@line(r"Distribuicao sem rotas neste ciclo", icon="bi-dash-circle")
def _none_left(m, c):
    return {"text": "Nada para dividir agora", "note": "com os portos bloqueados resta menos de duas cidades"}


@line(r"Nenhum recurso selecionado|Nenhuma cidade selecionada|Distribuicao precisa de pelo menos duas", icon="bi-gear")
def _setup(m, c):
    return {"text": "Falta escolher os recursos" if "recurso" in m[0] else "Falta escolher pelo menos duas cidades", "note": "edite o job"}


@line(r"Só (\d+) das cidades marcadas apareceu", icon="bi-geo-alt", calm=True)
def _missing_once(m, c):
    return {"text": "Uma cidade marcada não apareceu na leitura", "note": "confere mais uma vez"}


@line(r"(\d+) cidade\(s\) marcada\(s\) não existe", icon="bi-geo-alt")
def _gone(m, c):
    return {"text": many(m[1], "cidade marcada não existe mais", "cidades marcadas não existem mais"), "note": "edite o job e marque outra"}


@line(r"Proxima avaliacao de distribuicao em (\d+)s", icon="bi-clock", level="debug")
def _next(m, c):
    return f"Divide de novo em {time(m[1])}"


@line(r"Snapshot antigo demais para distribuir", icon="bi-clock-history", calm=True)
def _old(m, c):
    return {"text": "A última leitura da conta está velha", "note": "pediu uma nova antes de dividir"}


@line(r"Não foi possível (?:ler os navios livres no jogo|corrigir a contagem de navios)", image=SHIP)
def _ships_unread(m, c):
    return {"text": "Os barcos livres não foram lidos no jogo", "note": "usa a última contagem"}


@line(r"Falha ao buscar (?:transportes ativos|reservas de construcao)", icon="bi-cloud-slash")
def _unread(m, c):
    return {"text": "Não deu para ver os envios ou as reservas", "note": "segue sem eles nesta rodada"}
