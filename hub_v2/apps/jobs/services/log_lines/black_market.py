"""Mercado Negro: selling (803), buying (804) and reading the offers of troops and ships (808)."""

from __future__ import annotations

import re

from django.utils.html import format_html

from .engine import b, line, many, num, place, troops, units, why

MARKET, SHIP, GOLD = "game/buildings/blackmarket.png", "game/units/barco_mercante.png", "game/resources/icon_gold.png"


def _unit(code) -> str:
    """The unit by its name (never its number)."""
    from core.catalogs import TRAINING_UNITS

    return {str(unit["id"]): unit["name"] for group in TRAINING_UNITS.values() for unit in group}.get(str(code), "a unidade escolhida")


@line(r"(?:Black Market|Branch Office) nao encontrado na cidade (\d+)", image=MARKET)
def _no_building(m, c):
    return {"text": format_html("{} não tem {}", b(place(c, m[1])), "Mercado Negro" if "Black" in m[0] else "Mercado"), "note": "nada foi feito"}


@line(r"Garrison (fleet|troops): \{(.*)\}", icon="bi-people", level="debug")
def _garrison(m, c):
    found = [(code, amount) for code, amount in re.findall(r"(\d+): (\d+)", m[2]) if amount != "0"]
    return format_html("Na cidade: {}", units(found)) if found else "Nenhuma unidade na cidade"


@line(r"Unidade id=(\d+) nao encontrada no garrison", icon="bi-people")
def _not_here(m, c):
    return {"text": format_html("Nenhuma unidade de {} na cidade", b(_unit(m[1]))), "note": "nada foi posto à venda"}


@line(r"Quantidade (\d+) (?:> garrison|acima do maximo disponivel) (\d+), ajustando", icon="bi-people", calm=True)
def _less(m, c):
    return {"text": format_html("Vende {} de {}", b(num(m[2])), num(m[1])), "note": "é o que a cidade tem"}


@line(r"Falha ao checar garrison", icon="bi-eye-slash")
def _garrison_unread(m, c):
    return {"text": "As unidades da cidade não foram conferidas", "note": "segue mesmo assim"}


@line(r"BM state: \d+ unidades, slots (\d+)/(\d+)", image=MARKET, level="debug")
def _state(m, c):
    return f"{m[1]} de {m[2]} ofertas em uso"


@line(r"BM ofertas (proprias ativas|ativas apos criar): (?:(\d+)$)?", image=MARKET, level="debug")
def _own(m, c):
    return {"text": f"{m[2]} ofertas ativas" if m[2] else "A conta já tem ofertas ativas", "note": "" if m[2] else "detalhes em Texto original"}


@line(r"BM flags: market_blocked=(\w+) cooldown_active=(\w+)", image=MARKET)
def _flags(m, c):
    return {"text": "O Mercado Negro está bloqueado para esta conta" if m[1] == "True" else "O Mercado Negro está em espera", "note": "regra do jogo"}


@line(r"Falha ao (?:persistir cotacoes BM|ler ofertas ativas do BM)", icon="bi-cloud-slash")
def _quotes(m, c):
    return {"text": "Os preços não foram guardados no IkaHub" if "persistir" in m[0] else "As ofertas ativas não foram lidas depois"}


@line(r"Unidade \d+ \((.+?)\) esta desabilitada no Mercado Negro", image=MARKET)
def _disabled(m, c):
    return {"text": format_html("O jogo não deixa vender {}", b(m[1])), "note": "faltam unidades na cidade ou ela não é vendável"}


@line(r"Preco (\d+) fora dos limites \[(\d+)-(\d+)\], ajustando para (\d+)", image=GOLD, calm=True)
def _price(m, c):
    return {"text": format_html("Preço mudou de {} para {}", num(m[1]), b(num(m[4]))), "note": f"o jogo aceita de {num(m[2])} a {num(m[3])}"}


@line(r"Preco validado: (\d+)", image=GOLD, level="debug")
def _price_ok(m, c):
    return f"Preço aceito: {num(m[1])} de ouro cada"


@line(r"Limites de preco nao obtidos", image=GOLD)
def _no_limits(m, c):
    return {"text": "Os limites de preço não apareceram", "note": "segue com o preço do job"}


@line(r"Mercado Negro cheio: (\d+)/(\d+)", image=MARKET)
def _full(m, c):
    return {"text": "Todas as ofertas estão em uso", "note": f"{m[1]} de {m[2]}"}


@line(r"Oferta criada: (\d+)x (.+?) por (\d+) ouro", image=MARKET)
def _offered(m, c):
    unit = _unit(m[2][3:]) if m[2].startswith("id=") else m[2]
    return {"text": format_html("À venda: {}", troops(f"{m[1]} {unit}")), "note": f"{num(m[3])} de ouro cada", "tone": "good"}


@line(r"game_offer_id capturado", image=MARKET, level="debug")
def _offer_id(m, c):
    return "A oferta apareceu na lista do jogo"


@line(r"Oferta criada mas nao confirmada", image=MARKET)
def _unconfirmed(m, c):
    return {"text": "A oferta não apareceu na lista do jogo", "note": "confira no Mercado Negro"}


@line(r"Mercado Negro rejeitou a venda com acesso restrito", image=MARKET)
def _restricted(m, c):
    return {"text": "O jogo não deixa esta conta vender no Mercado Negro", "note": "a tela abre, mas a venda é recusada"}


@line(r"(?:Mercado Negro (venda|compra) falhou|Verificar ofertas falhou): (.*)", icon="bi-x-circle")
def _failed(m, c):
    return {"text": {"venda": "A venda não foi feita", "compra": "A compra não foi feita"}.get(m[1], "As ofertas não foram lidas"), "note": why(m[2])}


# --- buying ----------------------------------------------------------------------------------------

@line(r"Buscando ofertas para unidade (\d+)", image=MARKET)
def _looking(m, c):
    return format_html("Procurando ofertas de {}", b(_unit(m[1])))


@line(r"Nenhuma oferta para unit=(\d+) com preco <= (\d+)", image=MARKET)
def _none(m, c):
    return {"text": format_html("Nenhuma oferta de {}", b(_unit(m[1]))), "note": f"até {num(m[2])} de ouro cada"}


@line(r"Oferta para unidade (\d+) nao encontrada", image=MARKET)
def _gone(m, c):
    return {"text": format_html("A oferta de {} não está mais lá", b(_unit(m[1])))}


@line(r"Barcos insuficientes para comprar (\d+)x unidade (\d+): precisa (\d+), disponiveis (\d+)", image=SHIP)
def _no_ships(m, c):
    return {"text": format_html("Faltam barcos para {}", units([(m[2], m[1])])), "note": f"precisa de {m[3]}, tem {m[4]}"}


@line(r"Comprando (\d+)x unidade (\d+) de (.+?) por (\d+) ouro/un \| (\d+) navios", image=MARKET)
def _buying(m, c):
    return {"text": format_html("Comprando {} de {}", units([(m[2], m[1])]), b("outro jogador" if m[3].startswith("id=") else m[3])), "note": f"{num(m[4])} de ouro cada · {many(m[5], 'barco', 'barcos')}"}


@line(r"Compra de (.+?) falhou: (.*)\. Tentando proximo vendedor", image=MARKET)
def _next(m, c):
    return {"text": format_html("{} não vendeu, tenta o próximo", b(m[1])), "note": why(m[2])}


@line(r"Comprado (\d+)/(\d+)", image=MARKET)
def _part(m, c):
    return {"text": format_html("Comprou {} de {}", b(num(m[1])), num(m[2])), "note": "não havia mais à venda"}


@line(r"Preco (\d+) acima do limite (\d+)", image=GOLD)
def _expensive(m, c):
    return {"text": format_html("Está a {} de ouro, acima do limite", b(num(m[1]))), "note": f"o job paga até {num(m[2])}"}


@line(r"Buscando ofertas no Branch Office pos=\S+ cidade=(\d+)", image=MARKET)
def _reading(m, c):
    return format_html("Lendo as ofertas em {}", b(place(c, m[1])))


@line(r"Encontradas (\d+) ofertas", image=MARKET)
def _found(m, c):
    return {"text": b(many(m[1], "oferta encontrada", "ofertas encontradas")), "tone": "good"}


# --- 8031, taking an offer back ----------------------------------------------------------------------

@line(r"Removendo oferta game_offer_id=\S+ da cidade (\d+)|Oferta removida com sucesso", image=MARKET)
def _removed(m, c):
    return {"text": format_html("Tirando a oferta de {}", b(place(c, m[1])))} if m[1] else {"text": "Oferta tirada da venda", "tone": "good"}


@line(r"game_offer_id (?:ausente|resolvido)", image=MARKET, level="debug")
def _finding(m, c):
    return "Procurando a oferta no jogo" if "ausente" in m[0] else "Oferta encontrada no jogo"


@line(r"Nao foi possivel resolver a oferta ativa|Mercado Negro cancelamento falhou: (.*)", icon="bi-x-circle")
def _not_removed(m, c):
    return {"text": "A oferta continua à venda" if m[1] else "A oferta não está mais no jogo", "note": why(m[1]) if m[1] else ""}


@line(r"Falha ao atualizar status no hub", icon="bi-cloud-slash")
def _not_shown(m, c):
    return {"text": "A oferta mostrada no IkaHub não mudou"}
