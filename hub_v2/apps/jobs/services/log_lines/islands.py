"""Monitor de Ilha (601)."""

from __future__ import annotations

from django.utils.html import format_html

from .engine import b, line, many

MAP, CITY = "bi-map", "game/buildings/townhall.png"
ISLAND = r"(?:Ilha )?(\[\d+:\d+\]|[^:]+?)(?: — ([^:]+?))?: "


def _at(m) -> str:
    return f"{m[1]} {m[2] or ''}".strip()


@line(r"Monitorando (\d+) ilhas", icon=MAP)
def _start(m, c):
    return f"Olhando {many(m[1], 'ilha', 'ilhas')}"


@line(r"Descobrindo ilhas na região (\[\d+:\d+\]) → (\[\d+:\d+\])", icon=MAP)
def _region(m, c):
    return {"text": "Procurando as ilhas da região", "note": f"de {m[1]} até {m[2]}"}


@line(r"(\d+) ilhas encontradas na região", icon=MAP)
def _found(m, c):
    return f"{many(m[1], 'ilha encontrada', 'ilhas encontradas')} na região"


@line(ISLAND + r"(\d+) cidades registradas \(1ª verificação\)", icon=MAP)
def _first(m, c):
    if m[3] == "0":      # an island without cities is "the first time" in every round
        return {"text": "Ilhas sem nenhuma cidade", "columns": ("Ilha", "Maravilha"), "counts": ("ilha", "ilhas"), "level": "debug", "part": ("empty", m[1], {"Maravilha": m[2] or ""})}
    return {"text": "Ilhas sem leitura anterior", "columns": ("Ilha", "Maravilha", "Cidades"), "counts": ("ilha", "ilhas"),
            "part": ("first", m[1], {"Maravilha": m[2] or "", "Cidades": m[3]})}


@line(ISLAND + r"nova cidade — (.+) / (.+)", image=CITY)
def _new(m, c):
    return {"text": format_html("Cidade nova em {}: {}, de {}", b(m[1]), b(m[4]), b(m[3])), "note": m[2] or "", "tone": "good"}


@line(ISLAND + r"cidade sumida — (.+) / (.+)", image=CITY)
def _left(m, c):
    return {"text": format_html("Cidade saiu de {}: {}, de {}", b(m[1]), b(m[4]), b(m[3])), "note": m[2] or ""}


@line(ISLAND + r"troca de jogador — (.+) → (.+)", image=CITY)
def _owner(m, c):
    return {"text": format_html("Cidade trocou de dono em {}: {} → {}", b(m[1]), b(m[3]), b(m[4])), "note": m[2] or ""}


@line(r"Ilha (\S+): (?:sem dados|erro ao buscar dados) \(tentativa (\d+)/(\d+)\)", icon="bi-wifi-off", calm=True, level="debug")
def _again(m, c):
    return {"text": f"A ilha {m[1]} não respondeu", "note": f"tentativa {m[2]} de {m[3]}"}


@line(r"Ilha (\S+): atualização pendente no Hub", icon="bi-cloud-slash")
def _pending(m, c):
    return {"text": f"A ilha {m[1]} foi lida, mas não guardada", "note": "tenta na próxima vez"}


@line(r"Ilha (\S+): (?:sem dados|erro)", icon="bi-wifi-off")
def _unread(m, c):
    return {"text": f"A ilha {m[1]} não foi lida", "note": "fica com a leitura anterior"}


@line(r"(?:Cidade|Coordenada) (.+?): erro ao resolver", icon="bi-geo-alt")
def _unknown(m, c):
    return {"text": f"Não achou a ilha de {m[1]}", "note": "fica de fora desta vez"}


@line(r"Monitor parcial: (\d+)/(\d+) ilhas falharam", icon="bi-wifi-off")
def _partial(m, c):
    return {"text": format_html("{} de {} ilhas não foram lidas", b(m[1]), m[2]), "note": "ficam com a leitura anterior"}


@line(r"Nenhuma ilha configurada", icon="bi-gear")
def _none(m, c):
    return {"text": "Nenhuma ilha escolhida", "note": "edite o job"}


@line(r"Concluído: (\d+)/(\d+) ilhas válidas, (\d+) mudanças", icon="bi-check-lg")
def _done(m, c):
    read = f"{m[1]} de {m[2]} ilhas lidas"
    return {"text": "Nada mudou nas ilhas", "note": read} if m[3] == "0" else {"text": b(many(m[3], "mudança", "mudanças")), "note": read, "tone": "good"}


@line(r"Telegram falhou", icon="bi-telegram")
def _telegram(m, c):
    return {"text": "O aviso no Telegram não saiu"}


# --- 602, the islands copied in batches ----------------------------------------------------------------

@line(r"(\d+) ilhas descobertas\. Batch 1/(\d+)", icon="bi-map")
def _dump_start(m, c):
    return {"text": b(many(m[1], "ilha para ler", "ilhas para ler")), "note": f"em {many(m[2], 'parte', 'partes')}"}


@line(r"Lendo de (.+) \(fortaleza nível (\d+)\)", image="game/buildings/piratefortress.png")
def _dump_from(m, c):
    from .engine import place

    return {"text": format_html("Lendo de {}", b(place(c, m[1]) if m[1].isdigit() else m[1])), "note": f"fortaleza nível {m[2]}"}


@line(r"Conta sem fortaleza dos piratas", image="game/buildings/piratefortress.png")
def _dump_blind(m, c):
    return {"text": "A conta não tem fortaleza dos piratas", "note": "o mapa sai sem as fortalezas dos jogadores"}


@line(r"A cidade da fortaleza não abriu", image="game/buildings/piratefortress.png")
def _dump_elsewhere(m, c):
    return {"text": "A cidade da fortaleza não abriu", "note": "lendo da cidade que está aberta"}


@line(r"Dump \w+: batch (\d+)–(\d+) de (\d+) \| restam (\d+)", icon="bi-map")
def _dump_part(m, c):
    from .engine import num

    return {"text": format_html("Lendo ilhas {} a {} de {}", num(m[1]), b(num(m[2])), num(m[3])), "note": f"faltam {num(m[4])}"}


@line(r"(?:Batch salvo|Dump \w+ criado): (\d+) ilhas, (\d+) cidades", icon="bi-map")
def _dump_saved(m, c):
    return {"text": format_html("{} guardadas", b(many(m[1], "ilha", "ilhas"))), "note": many(m[2], "cidade", "cidades"), "tone": "good"}


@line(r"Dump completo: (.+) \((\d+) ilhas no total\)", icon="bi-check-all")
def _dump_done(m, c):
    return {"text": "Leitura completa", "note": many(m[2], "ilha", "ilhas"), "tone": "good"}


@line(r"Dump \w+ atualizado in-place|Região grande dividida em", icon="bi-map", level="debug")
def _dump_step(m, c):
    return "A leitura anterior foi atualizada" if m[0].startswith("Dump") else "A região foi dividida em partes menores"


@line(r"Falha ao (?:escanear chunk \[(\d+):(\d+)\]→\[(\d+):(\d+)\]|resolver ilha \[(\d+):(\d+)\])(?::| -) (.*)", icon="bi-eye-slash")
def _dump_unread(m, c):
    from .engine import why

    what = f"A região [{m[1]}:{m[2]}] a [{m[3]}:{m[4]}] não foi lida" if m[1] else f"A ilha [{m[5]}:{m[6]}] não foi lida"
    return {"text": what, "note": why(m[7])}


@line(r"Falha ao escanear regi[aã]o|Nenhuma ilha encontrada", icon="bi-map")
def _dump_none(m, c):
    return {"text": "Nenhuma ilha encontrada", "note": "nada foi guardado"}


@line(r"(Cidade|Ilha) (\d+): erro - (.*)", icon="bi-eye-slash")
def _dump_error(m, c):
    from .engine import place, why

    return {"text": format_html("{} não foi lida", b(place(c, m[2]))) if m[1] == "Cidade" else "Uma ilha não foi lida", "note": why(m[3])}
