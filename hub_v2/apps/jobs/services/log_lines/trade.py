"""Trades between players: Compra and Venda Interna (801, 802), Comprar do Mercado (8), Vender no Mercado (9),
Varrer Mercado (810) and Vender para Pedido de Compra (811)."""

from __future__ import annotations

import re

from django.utils.html import format_html

from .engine import b, line, many, num, res, route, time, why

MARKET, SHIP, GOLD = "game/buildings/tradingpost.png", "game/units/barco_mercante.png", "game/resources/icon_gold.png"
ORDER = r"\[Order [\w-]+\] "


def _notes(*parts) -> str:
    return " · ".join(str(part) for part in parts if part)


def _wait(text, *notes):
    return {"text": text, "note": _notes(*notes)}


# --- 801 buying from another account ---------------------------------------------------------------

@line(ORDER + r"Compra interna: (.+?) -> (.+?) \| (\S+) x(\d+)", image=MARKET)
def _buying(m, c):
    return format_html("Comprar {}: {}", res(m[3], m[4]), route(m[1], m[2]))


@line(ORDER + r"Guard de ouro: saldo=(-?[\d,]+) \| minimo=([\d,]+) \| gastavel=(-?[\d,]+) \| preco=(\d+) \| max_unidades=(-?\d+)", image=GOLD, level="debug")
def _gold(m, c):
    return _wait(format_html("Ouro dá para {} unidades", b(num(m[5]))), f"tem {num(m[1])}", f"guarda {num(m[2])}" if m[2] != "0" else "", f"{m[4]} de ouro cada")


@line(ORDER + r"Guard de ouro pulado", image=GOLD)
def _gold_unknown(m, c):
    return _wait("O ouro da conta não foi conferido antes", "sem a última leitura da conta")


@line(ORDER + r"Previsao de compra \| fila=(\d+)s \| carregamento=(\d+)s \| ida=(\d+)s \| total_ate_compra=(\d+)s", image=SHIP)
def _forecast(m, c):
    return _wait(format_html("Chega em {}", b(time(m[4]))), f"carregar {time(m[2])}", f"viagem {time(m[3])}", f"fila do porto {time(m[1])}" if m[1] != "0" else "")


@line(ORDER + r"Compra executada \| destino=(.+?) \| origem=(.+?) \| quantidade=(\d+)/(\d+)", image=MARKET)
def _bought(m, c):
    return {"text": format_html("Comprou {} de {}", b(num(m[3])), b(m[2])), "note": _notes(f"para {m[1]}", "" if m[3] == m[4] else f"de {num(m[4])} pedidos"), "tone": "good"}


@line(ORDER + r"Compra (?:confirmada na cidade compradora|executada; confirmacao de chegada obrigatoria.*?em (\d+)s)", image=SHIP)
def _arrived(m, c):
    if m[1]:
        return _wait("Compra feita, falta chegar", f"confere em {time(m[1])}")
    return {"text": "A compra chegou", "tone": "good"}


@line(ORDER + r"Monitor de compra (?:re)?agendado em (\d+)s \| fase=(\w+)", image=SHIP, level="debug")
def _watch(m, c):
    return f"Confere a compra de novo em {time(m[1])}"


@line(ORDER + r"Compra parcial confirmada: (\d+)/(\d+)\. Restante=(\d+); proxima compra em (\d+)s", image=SHIP)
def _part_arrived(m, c):
    return {"text": format_html("Chegaram {} de {}", b(num(m[1])), num(m[2])), "note": f"compra os outros {num(m[3])} em {time(m[4])}", "tone": "good"}


@line(ORDER + r"Compra parcial (?:por navios disponiveis: (\d+)/(\d+) agora|reagendada por navios disponiveis; (\d+)/(\d+) agora)", image=SHIP)
def _part(m, c):
    return _wait(format_html("Compra {} de {} agora", b(num(m[1] or m[3])), num(m[2] or m[4])), "é o que cabe nos barcos livres")


@line(ORDER + r"Compra reduzida pelo ouro disponivel: (\d+)/(\d+) unidades a (\d+)", image=GOLD)
def _less_gold(m, c):
    return _wait(format_html("Compra {} de {} agora", b(num(m[1])), num(m[2])), f"é o que o ouro paga, a {m[3]} cada")


@line(ORDER + r"Ouro insuficiente(?: para 1 unidade)? \(tentativa (\d+)/(\d+)\) \| destino=(.+?); reagendando em (\d+)min", image=GOLD)
def _no_gold(m, c):
    return _wait(format_html("Falta ouro para a compra de {}", b(m[3])), f"tentativa {m[1]} de {m[2]}", f"volta em {m[4]}min")


@line(ORDER + r"Ouro insuficiente ap[oó]s (\d+) tentativas", image=GOLD)
def _gave_up_gold(m, c):
    return _wait("A compra foi encerrada por falta de ouro", f"{m[1]} tentativas")


@line(ORDER + r"Offer not found in listing \(attempt (\d+)/(\d+)\) \| origem=(.+?) \|", image=MARKET)
def _no_offer(m, c):
    return _wait(format_html("A oferta de {} ainda não apareceu", b(m[3])), f"tentativa {m[1]} de {m[2]}", "volta em 1min")


@line(ORDER + r"(?:Navios insuficientes para compra interna|Compra interna aguardando navios mercantes); necessario=(\d+) disponivel=(\d+).*?Retry em (\d+)s", image=SHIP)
def _no_ships(m, c):
    return _wait(format_html("Esperando barcos: {} livres de {}", b(m[2]), m[1]), f"volta em {time(m[3])}")


@line(ORDER + r"(.+?) sem pontos de acao; nada foi comprado\. Tentativa (\d+)/(\d+); nova tentativa em (\d+) min", icon="bi-lightning")
def _tired(m, c):
    return _wait(format_html("{} está sem pontos de ação", b(m[1])), f"tentativa {m[2]} de {m[3]}", f"volta em {m[4]}min")


@line(ORDER + r"(.+?) continua sem pontos de acao apos (\d+) tentativas", icon="bi-lightning")
def _too_tired(m, c):
    return _wait("A compra foi encerrada", f"{m[1]} sem pontos de ação em {m[2]} tentativas")


@line(ORDER + r"loginLink falhou no lobby \(tentativa (\d+)/(\d+)\); reagendando em (\d+)s", icon="bi-person-lock")
def _login(m, c):
    return _wait("O jogo não abriu a conta", f"tentativa {m[1]} de {m[2]}", f"volta em {time(m[3])}")


@line(ORDER + r"(Buy|Sell) failed: (.*)", icon="bi-x-circle")
def _failed(m, c):
    return _wait("A compra não foi feita" if m[1] == "Buy" else "A oferta não foi publicada", why(m[2]))


@line(ORDER + r"Falha ao marcar ordem como failed", icon="bi-cloud-slash")
def _not_closed(m, c):
    return _wait("A ordem não foi encerrada no IkaHub", "confira em Mercado Interno")


@line(ORDER + r"Order marked as completed", icon="bi-check-all")
def _done(m, c):
    return {"text": "Compra completa", "tone": "good"}


@line(r"(?:Ouro do (?:comprador|vendedor)|" + ORDER + r"(?:Snapshot de ouro|Falha ao atualizar snapshot de ouro)).*?(?:atualizado no snapshot: ([+-][\d,]+) -> saldo ([\d,]+))?$", image=GOLD, level="debug")
def _gold_shown(m, c):
    who = "de quem vende" if "vendedor" in m[0] else "de quem compra"
    return _wait(format_html("Ouro {} atualizado no IkaHub: {}", who, num(m[2])) if m[2] else f"Ouro {who} já estava atualizado no IkaHub", f"{'+' if m[1][0] == '+' else '−'}{num(m[1][1:])}" if m[1] else "") if "Falha" not in m[0] else "O ouro mostrado no IkaHub não foi atualizado"


@line(r"Falha ao refletir ouro do (comprador|vendedor) no snapshot", image=GOLD, calm=True, level="debug")
def _gold_not_shown(m, c):
    return _wait(f"O ouro de quem {'vende' if m[1] == 'vendedor' else 'compra'} não foi atualizado no IkaHub", "a próxima leitura corrige")


@line(r"Estoque da cidade compradora atualizado no snapshot: (.*)", image="game/buildings/warehouse.png", level="debug")
def _stock(m, c):
    from .engine import pairs, resources

    return format_html("Estoque atualizado no IkaHub: {}", resources(pairs(m[1])))


@line(r"Nao foi possivel atualizar o estoque da cidade compradora", image="game/buildings/warehouse.png")
def _stock_failed(m, c):
    return _wait("O estoque mostrado no IkaHub não foi atualizado", "a próxima leitura corrige")


@line(r"Raise-gold (em acompanhamento|confirmado|aguardando)", image=GOLD)
def _raising(m, c):
    return "O ouro da venda chegou" if m[1] == "confirmado" else "Esperando o ouro da venda chegar"


@line(r"(?:Proximo 1002 reagendado pela cadeia raiz em (\d+)s|Nao foi possivel reagendar o proximo 1002)", icon="bi-hammer")
def _plan(m, c):
    return _wait("O plano de construção continua quando o ouro chegar", f"em {time(m[1])}") if m[1] else _wait("O plano de construção não foi adiantado", "segue no horário dele")


# --- 802 the offer on the other side -----------------------------------------------------------------

@line(ORDER + r"Venda interna: (.+?) -> (.+?) \| (\S+) x(\d+) @(\S+)", image=MARKET)
def _selling(m, c):
    return _wait(format_html("Vender {}: {}", res(m[3], m[4]), route(m[1], m[2])), "preço automático" if m[5] == "auto" else f"{m[5]} de ouro cada")


@line(ORDER + r"Oferta publicada em (.+?) \| bo=\d+ \| (\S+) pedido=(\d+) total=(\d+) \| modo=\w+ \| preco=(\d+) \| limites=(\d+)-(\d+)", image=MARKET)
def _offered(m, c):
    return {"text": format_html("Oferta publicada em {}: {}", b(m[1]), res(m[2], m[3])), "note": _notes(f"{m[5]} de ouro cada", f"{num(m[4])} à venda no total" if m[3] != m[4] else ""), "tone": "good"}


@line(ORDER + r"Cleanup de oferta interna: (.+?) \| (\S+) total=(\d+)", image=MARKET)
def _cleaning(m, c):
    if m[3] == "0":
        return _wait(format_html("Tirando da venda o que sobrou em {}", b(m[1])))
    return _wait(format_html("Ajustando a oferta de {}: {}", b(m[1]), res(m[2], m[3])), "o que sobrou desta ordem sai da venda")


@line(ORDER + r"Cleanup: em oferta (\d+) -> (\d+)", image=MARKET, level="debug")
def _cleaned_from(m, c):
    return format_html("À venda: {} → {}", num(m[1]), b(num(m[2])))


@line(ORDER + r"Cleanup aplicado em (.+?) \| bo=\d+ \| (\S+) total=(\d+)", image=MARKET)
def _cleaned(m, c):
    return {"text": format_html("Oferta de {} ajustada: {}", b(m[1]), res(m[2], m[3])) if m[3] != "0" else format_html("Nada mais à venda em {}", b(m[1])), "tone": "good"}


@line(ORDER + r"Cleanup (?:sem nada a retirar: em oferta (\d+)|ignorado: total vivo (\d+) != esperado (\d+))", image=MARKET)
def _not_cleaned(m, c):
    return _wait("Nada a retirar da venda", f"{num(m[1])} à venda") if m[1] else _wait("A oferta mudou no jogo, ficou como está", f"tem {num(m[2])}, esperava {num(m[3])}")


@line(ORDER + r"Job derivado de compra criado", icon="bi-arrow-right-short", level="debug")
def _next(m, c):
    return "A compra foi pedida na outra conta"


# --- 8 and 9, the market of the game -------------------------------------------------------------------

@line(r"Compra no mercado: (\d+) de (\S+) de (.+?) para (.+?)(?:, pagando no maximo (\d+) de ouro por unidade\.| \(sem preco maximo\)\.)", image=MARKET)
def _market_buy(m, c):
    return _wait(format_html("Comprar {}: {}", res(m[2], m[1]), route(m[3], m[4])), f"paga até {m[5]} de ouro cada" if m[5] else "sem preço máximo")


@line(r"Pedido de (\d+), comprado (\d+)", image=MARKET)
def _market_part(m, c):
    return _wait(format_html("Comprou {} de {}", b(num(m[2])), num(m[1])), "a oferta ou os barcos livres não davam para tudo")


@line(r"Compra enviada: (\d+) de (\S+) a (\d+) de ouro \((\d+) no total\) em (\d+) barco", image=SHIP)
def _market_bought(m, c):
    return {"text": format_html("Comprou {} por {}", res(m[2], m[1]), res("gold", m[4])), "note": _notes(f"{m[3]} de ouro cada", many(m[5], "barco", "barcos")), "tone": "good"}


@line(r"Compra no mercado falhou: (.*)", icon="bi-x-circle")
def _market_failed(m, c):
    return _wait("A compra não foi feita", why(m[1]))


@line(r"Creating sell offer: city=(\d+) res=(\d+) x(\d+) @(.*)", image=MARKET)
def _sell_start(m, c):
    name = ("wood", "wine", "marble", "crystal", "sulfur")[int(m[2])] if int(m[2]) < 5 else ""
    return _wait(format_html("Pôr à venda: {}", res(name, m[3]) if name else num(m[3])), f"em {c.city(m[1])}" if c.city(m[1]) else "", "preço automático" if not m[4].strip().isdigit() or m[4].strip() == "0" else f"{m[4].strip()} de ouro cada")


@line(r"Adjusting sell price to live market range: (\d+) -> (\d+) \(limits (\d+)-(\d+)\)", image=GOLD)
def _sell_price(m, c):
    return _wait(format_html("Preço mudou de {} para {}", m[1], b(m[2])), f"o jogo aceita de {m[3]} a {m[4]}")


@line(r"Sell offer (created|failed: (.*))", image=MARKET)
def _sell_done(m, c):
    return {"text": "Oferta publicada", "tone": "good"} if m[1] == "created" else _wait("A oferta não foi publicada", why(m[2]))


# --- 810 reading the whole market --------------------------------------------------------------------

@line(r"(.+?)(?: \(mercado nv (\d+)\))?: (?:alcance salvo (?:era|e) (\d+)(?:, o nivel permite (\d+) -> ajustado para (\d+)| e o nivel permite (\d+), mas))", image=MARKET)
def _range(m, c):
    if m[5]:
        return _wait(format_html("{} agora procura até {} ilhas", b(m[1]), b(m[5])), f"eram {m[3]}", f"mercado nível {m[2]}")
    return _wait(format_html("{} continua procurando até {} ilhas", b(m[1]), m[3]), f"o nível permite {m[6]}, o jogo não confirmou a mudança")


@line(r"(.+?): nao foi possivel conferir o alcance do mercado: (.*)", image=MARKET)
def _range_unknown(m, c):
    return _wait(format_html("O alcance do mercado de {} não foi conferido", b(m[1])), why(m[2]))


@line(r"(.+?) \(mercado nv (\d+), alcance (\d+)\): (.+)", image=MARKET)
def _offers(m, c):
    told = {}
    for name, count, price in re.findall(r"(\S+): (\d+) oferta\(s\)(?:, a partir de (\d+) de ouro)?", m[4]):
        told[name.replace("Marmore", "Mármore")] = f"{count}, desde {price}" if price else count
    return {"text": "Ofertas em cada mercado", "columns": ("Cidade", *told), "blank": "0", "part": ("offers", m[1], told), "note": ""}


@line(r"(.+?): a lista de (.+?) tem mais de (\d+) pagina", image=MARKET)
def _truncated(m, c):
    return _wait(format_html("{} tem mais ofertas do que foi lido", b(m[1])), m[2], f"leu {m[3]} páginas, aumente no job para ver tudo")


@line(r"Varredura concluida: (\d+) oferta\(s\) em (\d+) cidade\(s\); alcance ajustado em (\d+)", icon="bi-check-all")
def _scanned(m, c):
    return {"text": format_html("{} em {}", b(many(m[1], "oferta encontrada", "ofertas encontradas")), many(m[2], "cidade", "cidades")), "note": "em Mercado Interno, Mercado geral", "tone": "good"}


@line(r"Falha ao varrer o mercado: (.*)|Nenhuma cidade com mercado", icon="bi-x-circle")
def _scan_failed(m, c):
    return _wait("O mercado não foi lido", why(m[1])) if m[1] else "Nenhuma cidade da conta tem mercado"


# --- 811 selling to who asks -------------------------------------------------------------------------

@line(r"(\[SIMULACAO\] )?Venda para pedido de compra: ate (\d+) de (\S+) de (.+?) para (.+?)(?:, aceitando no minimo (\d+) de ouro por unidade\.| \(preco atual do comprador\)\.)", image=MARKET)
def _order_start(m, c):
    return _wait(format_html("Vender até {}: {}", res(m[3], m[2]), route(m[4], m[5])), "só confere, nada é enviado" if m[1] else "", f"aceita a partir de {m[6]} de ouro cada" if m[6] else "pelo preço de quem compra")


@line(r"Pedido de venda de (\d+), limitado a (\d+): o comprador quer (\d+), estoque na cidade (\S+), barcos", image=MARKET)
def _order_part(m, c):
    return _wait(format_html("Vende {} de {}", b(num(m[2])), num(m[1])), f"o comprador quer {num(m[3])}", f"a cidade tem {num(m[4])}" if m[4].isdigit() else "")


@line(r"(?:\[SIMULACAO\] Seriam enviados|Venda enviada:) (\d+) de (\S+) em (\d+) barco\(s\) para (.+?) \((.+?)\)(?:, que paga| a) (\d+) por unidade \((\d+) de ouro", image=SHIP)
def _order_sent(m, c):
    dry = m.string.startswith("[")
    return {"text": format_html("{} {} para {}", "Enviaria" if dry else "Vendeu", res(m[2], m[1]), b(m[4])), "note": format_html("{} · {} · {} cada · {}", m[5], res("gold", m[7]), m[6], "nada foi enviado" if dry else "o ouro entra na chegada"), "tone": "" if dry else "good"}


@line(r"Venda para pedido de compra falhou: (.*)", icon="bi-x-circle")
def _order_failed(m, c):
    return _wait("A venda não foi feita", why(m[1]))


# --- 813, selling what is left over --------------------------------------------------------------------

@line(r"Venda da sobra em (.+?): ([\d.,]+) de (\S+), limite (\d+)% do armazem \(([\d.,]+)\); pode vender ([\d.,]+) para juntar ([\d.,]+) de ouro(?:, no minimo (\d+))?", image=MARKET)
def _surplus(m, c):
    return _wait(format_html("{} pode vender {}", b(m[1]), res(m[3], m[6])), f"tem {num(m[2])}, guarda {num(m[5])}", f"quer juntar {num(m[7])} de ouro", f"a partir de {m[8]} cada" if m[8] else "")


@line(r"Vendido ([\d.,]+) de (\S+) para (.+?) \((.+?)\) a (\d+) por unidade: ([\d.,]+) de ouro, (\d+) barco", image=SHIP)
def _surplus_sold(m, c):
    return {"text": format_html("Vendeu {} para {}", res(m[2], m[1]), b(m[3])), "note": format_html("{} · {} · {} cada · o ouro entra na chegada", m[4], res("gold", m[6]), m[5]), "tone": "good"}


@line(r"Venda para (.+?) nao feita: (.*)", image=MARKET)
def _surplus_no(m, c):
    return _wait(format_html("{} não comprou", b(m[1])), why(m[2]))


@line(r"Venda da sobra(?: (?:falhou|nao lida no hub))?(?: sem os dados do hub| ja encerrada no hub)?[:\s]*(.*)", image=MARKET)
def _surplus_end(m, c):
    return _wait("A venda da sobra não foi feita" if re.search("falhou|nao lida|sem os dados", m[0]) else "A venda da sobra terminou", why(m[1]) if "sem os dados" not in m[0] and "ja encerrada" not in m[0] else "")
