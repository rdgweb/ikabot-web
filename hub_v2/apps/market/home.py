"""N-355: the market page -- one page for buying between the accounts and from other players.

Tabs: Agora (what is at sea and what needs Rodrigo), Histórico (every purchase, paginated, with its story beside it),
Ofertas (what the scans saw), Balanço (internal and general market together) and Contas (who buys and sells, and what
each one really has available).
"""

from __future__ import annotations

from datetime import timedelta

from django.core.paginator import Paginator
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.accounts.models import GameAccount
from apps.game.models import AccountSnapshot

from .models import InternalMarketOrder, PublicMarketOrder, PublicMarketPurchase, SurplusSale
from .public_buy import SEARCH, found_no_offer, searches

RESOURCES = [(0, "Madeira", "wood"), (1, "Vinho", "wine"), (2, "Mármore", "marble"), (3, "Cristal", "glass"),
             (4, "Enxofre", "sulfur")]
LABEL = {idx: label for idx, label, _ in RESOURCES}
ICON = {idx: f"game/resources/icon_{name}.png" for idx, _, name in RESOURCES}
STOCK_KEYS = {0: ("wood",), 1: ("wine",), 2: ("marble",), 3: ("crystal", "glas"), 4: ("sulfur",)}
INTERNAL_ACTIVE = ("created", "matched", "jobs_created", "jobs_running")
PAGE_SIZE = 20


def _int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _ga_name(ga) -> str:
    return (getattr(ga, "name", "") or "") if ga is not None else ""


def _internal_purpose(order) -> str:
    """What asked for an internal purchase, as the construction wrote it ("Esconderijo Lv 32 em Tribunal")."""
    from .balance import why

    found = why(order)
    if found:
        return f"{found['building']} Lv {found['level']} em {found['city']}"
    parts = [part.strip() for part in (order.reason_detail or "").split("|")]
    if len(parts) >= 2 and parts[0] and parts[1]:
        return f"{parts[1]} em {parts[0]}"
    return (order.reason_detail or "")[:120]


def _order_purpose(order: PublicMarketOrder) -> str:
    """The order's reason; orders saved before the building was recorded kept only the city names."""
    purpose = (order.purpose or "").strip()
    if purpose and " Lv " not in purpose and not purpose.startswith("obras em "):
        return f"obras em {purpose}"
    return purpose


# ---- trips at sea -----------------------------------------------------------------------------------------------
def trip_view(purchase: PublicMarketPurchase, now=None) -> dict:
    """Where the ships of a purchase are: going to the seller with the gold (first half of the trip) or coming back
    loaded (second half); `pos` is the ship's place on the strip (percent from the buyer's side)."""
    now = now or timezone.now()
    start, end = purchase.bought_at, purchase.arrival_at
    out = {"purchase": purchase, "phase": "sea", "pos": 50, "eta": None, "eta_label": "", "cargo": purchase.amount,
           "cargo_icon": ICON.get(purchase.order.resource_idx), "back": False, "eta_seconds": None}
    if not start or not end or end <= start:
        return out
    total = (end - start).total_seconds()
    half = start + timedelta(seconds=total / 2)
    if now < half:
        share = max(0.0, (now - start).total_seconds() / (total / 2))
        out.update(phase="out", pos=int(14 + share * 70), eta=half, eta_label="chega ao vendedor",
                   cargo=purchase.total_gold, cargo_icon="game/resources/icon_gold.png")
    else:
        share = min(1.0, (now - half).total_seconds() / (total / 2))
        out.update(phase="back", pos=int(84 - share * 70), eta=end, eta_label="volta carregado", back=True)
    out["eta_seconds"] = max(0, int((out["eta"] - now).total_seconds()))
    return out


def at_sea(now=None) -> list[dict]:
    """Open purchases of the general market (with their trips) and running internal ones."""
    from .balance import delivered_amount

    now = now or timezone.now()
    cards = []
    for order in (PublicMarketOrder.objects.filter(status="open").select_related("game_account")
                  .prefetch_related("purchases").order_by("created_at")):
        trips = [trip_view(p, now) for p in order.purchases.all() if p.status == "traveling"]
        trips.sort(key=lambda t: t.get("eta_seconds") or 10 ** 9)
        cards.append({
            "kind": "geral", "pk": order.pk, "resource": order.resource_idx, "icon": ICON.get(order.resource_idx),
            "title": f"{LABEL.get(order.resource_idx, '')} para {order.buyer_city_name}", "account": _ga_name(order.game_account),
            "purpose": _order_purpose(order), "done": order.amount_delivered, "total": order.amount_target,
            "pct": min(100, int(order.amount_delivered * 100 / order.amount_target)) if order.amount_target else 0,
            # bought but still on the way back: shown apart, it only counts as delivered when it lands
            "sea": max(0, order.amount_bought - order.amount_delivered),
            "bought_pct": min(100, int(order.amount_bought * 100 / order.amount_target)) if order.amount_target else 0,
            "trips": trips, "buyer_city": order.buyer_city_name, "account_name": _ga_name(order.game_account),
            "next": trips[0]["eta_seconds"] if trips else None,
        })
    for order in (InternalMarketOrder.objects.filter(status__in=INTERNAL_ACTIVE)
                  .select_related("buyer_game_account", "seller_game_account").order_by("created_at")):
        done = delivered_amount(order)
        total = _int(order.amount)
        cards.append({
            "kind": "interno", "pk": order.pk, "resource": order.resource_idx, "icon": ICON.get(order.resource_idx),
            "title": f"{LABEL.get(order.resource_idx, '')} entre as contas", "account": _ga_name(order.buyer_game_account),
            "purpose": _internal_purpose(order), "done": done, "total": total,
            "pct": min(100, int(done * 100 / total)) if total else 0, "sea": 0, "bought_pct": 0, "trips": [],
            "seller": _ga_name(order.seller_game_account), "status_label": order.get_status_display(), "next": None,
        })
    for sale in SurplusSale.objects.filter(status="open").select_related("game_account").order_by("created_at"):
        cards.append({
            "kind": "sobra", "pk": sale.pk, "resource": sale.resource_idx, "icon": ICON.get(sale.resource_idx),
            "title": f"Vendendo {LABEL.get(sale.resource_idx, '').lower()} de {sale.city_name}", "account": _ga_name(sale.game_account),
            "purpose": sale.purpose, "done": sale.gold_received, "total": sale.gold_target, "pct": sale.progress_pct,
            "sea": 0, "bought_pct": 0, "trips": [], "next": None, "unit": "ouro",
        })
    cards.sort(key=lambda c: (c["next"] is None, c["next"] or 0))
    return cards


def kpis(cards: list[dict], attention: list[dict], now=None) -> dict:
    now = now or timezone.now()
    trips = [t for c in cards for t in c["trips"]]
    day = now - timedelta(hours=24)
    public_gold = sum(p.total_gold for p in PublicMarketPurchase.objects.filter(bought_at__gte=day).only("total_gold"))
    internal_gold = 0
    from .balance import delivered_amount

    for order in InternalMarketOrder.objects.filter(status="completed", updated_at__gte=day):
        internal_gold += delivered_amount(order) * _int(order.unit_price)
    return {
        "trips": len(trips) + sum(1 for c in cards if c["kind"] == "interno"),
        "next_hour": sum(1 for t in trips if t.get("eta_seconds") is not None and t["phase"] == "back"
                         and t["eta_seconds"] <= 3600),
        "gold_day": public_gold + internal_gold, "gold_public": public_gold, "gold_internal": internal_gold,
        "attention": len(attention),
    }


def needs_you(now=None) -> list[dict]:
    """What failed in the last day, the latest per account and resource. An order that ended without buying (no free
    gold, no offer, price above the limit) is not here: nothing to do about it, it is "encerrada" in the history."""
    now = now or timezone.now()
    day = now - timedelta(hours=24)
    seen, items = set(), []
    for order in (PublicMarketOrder.objects.filter(status="failed", finished_at__gte=day, attention_cleared_at=None)
                  .select_related("game_account").order_by("-finished_at")):
        key = (order.game_account_id, order.resource_idx)
        if key in seen:
            continue
        seen.add(key)
        items.append({"title": f"Compra de {LABEL.get(order.resource_idx, '').lower()} de {_ga_name(order.game_account)} falhou",
                      "reason": order.reason or "", "action": "Ver compra", "link": f"?tab=historico&open=geral:{order.pk}",
                      "icon": "bi-exclamation-triangle", "tone": "bad", "when": order.finished_at,
                      "resolve": reverse("market:attention-resolve", args=["geral", order.pk])})
    for order in (InternalMarketOrder.objects.filter(status="failed", updated_at__gte=day, attention_cleared_at=None)
                  .select_related("buyer_game_account").order_by("-updated_at")[:5]):
        items.append({"title": f"Compra de {LABEL.get(order.resource_idx, '').lower()} entre as contas falhou",
                      "reason": (order.result_note or "")[:140] or _ga_name(order.buyer_game_account),
                      "action": "Ver compra", "link": f"?tab=historico&open=interno:{order.pk}",
                      "icon": "bi-exclamation-triangle", "tone": "bad", "when": order.updated_at,
                      "resolve": reverse("market:attention-resolve", args=["interno", order.pk])})
    items.sort(key=lambda i: i["when"], reverse=True)
    return items


def arrived_today(now=None) -> list[dict]:
    now = now or timezone.now()
    start = timezone.localtime(now).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = [{"icon": ICON.get(p.order.resource_idx), "amount": p.amount, "city": p.order.buyer_city_name,
             "account": _ga_name(p.order.game_account), "when": p.delivered_at}
            for p in PublicMarketPurchase.objects.filter(status="delivered", delivered_at__gte=start)
            .select_related("order", "order__game_account")]
    from .balance import delivered_amount

    for order in InternalMarketOrder.objects.filter(status="completed", updated_at__gte=start).select_related("buyer_game_account"):
        rows.append({"icon": ICON.get(order.resource_idx), "amount": delivered_amount(order), "city": "",
                     "account": _ga_name(order.buyer_game_account), "when": order.updated_at})
    rows.sort(key=lambda r: r["when"], reverse=True)
    return rows[:8]


# ---- history ----------------------------------------------------------------------------------------------------
STATE_LABELS = {"sea": "no mar", "buying": "comprando", "selling": "vendendo", "done": "concluída", "stopped": "encerrada", "search": "procurando oferta", "failed": "falhou",
                "cancelled": "cancelada"}


def _public_entry(order: PublicMarketOrder) -> dict:
    traveling = any(p.status == "traveling" for p in order.purchases.all())
    # N-408: an order that looked for days before buying is listed when it bought
    bought = [p.bought_at for p in order.purchases.all()] if order.attempts > 1 else []
    started = min(bought) if bought else order.created_at
    if order.status == "open":
        state = "sea" if traveling else "buying"
    else:
        state = order.status if order.status in STATE_LABELS else "done"
    return {"kind": "geral", "key": f"geral:{order.pk}", "date": started, "account": _ga_name(order.game_account),
            "resource": order.resource_idx, "icon": ICON.get(order.resource_idx),
            "title": f"{LABEL.get(order.resource_idx, '')} para {order.buyer_city_name}", "purpose": _order_purpose(order),
            "amount": order.amount_target, "delivered": order.amount_delivered, "gold": order.gold_spent,
            "sea": max(0, order.amount_bought - order.amount_delivered) if order.status == "open" else 0,
            "state": state, "state_label": STATE_LABELS[state], "reason": order.reason}


def _search_entry(group: dict) -> dict:
    """N-408: every try that found nobody selling, in one line (it stays under Encerradas)."""
    order = group["order"]
    tries = group["tries"]
    entry = _public_entry(order)
    state = entry["state"] if entry["state"] != "buying" else "stopped"
    return {**entry, "date": group["last"], "state": state,
            "state_label": STATE_LABELS["search"] if group["looking"] else "sem oferta",
            "reason": f"{tries} tentativa{'s' if tries != 1 else ''}", "tries": tries}


def _internal_entry(order: InternalMarketOrder) -> dict:
    from .balance import delivered_amount

    amount = delivered_amount(order)
    state = {"completed": "done", "failed": "failed", "canceled": "cancelled"}.get(order.status, "sea")
    return {"kind": "interno", "key": f"interno:{order.pk}", "date": order.created_at,
            "account": _ga_name(order.buyer_game_account), "resource": order.resource_idx, "icon": ICON.get(order.resource_idx),
            "title": f"{LABEL.get(order.resource_idx, '')} de {_ga_name(order.seller_game_account) or 'outra conta'}",
            "purpose": _internal_purpose(order), "amount": _int(order.amount),
            "delivered": amount, "gold": amount * _int(order.unit_price), "state": state, "sea": 0,
            "state_label": STATE_LABELS[state], "reason": (order.result_note or "")[:140]}


def _surplus_entry(sale: SurplusSale) -> dict:
    state = "selling" if sale.status == "open" else (sale.status if sale.status in STATE_LABELS else "done")
    return {"kind": "sobra", "key": f"sobra:{sale.pk}", "date": sale.created_at, "account": _ga_name(sale.game_account),
            "resource": sale.resource_idx, "icon": ICON.get(sale.resource_idx),
            "title": f"{LABEL.get(sale.resource_idx, '')} vendido de {sale.city_name}", "purpose": sale.purpose,
            "amount": sale.amount_max, "delivered": sale.amount_sold, "gold": sale.gold_received, "sea": 0,
            "state": state, "state_label": STATE_LABELS[state], "reason": sale.reason}


def history(params, *, limit: int = 600) -> dict:
    """Every purchase, newest first, filtered and paginated."""
    state, kind = params.get("state") or "", params.get("kind") or ""
    resource = _int(params.get("resource"), -1)
    account = params.get("account") or params.get("buyer") or ""
    seller = params.get("seller") or ""           # sales of one account: only between the accounts
    entries = []
    if kind in ("", "geral") and not seller:
        qs = PublicMarketOrder.objects.select_related("game_account").prefetch_related("purchases").order_by("-created_at")
        if account:
            qs = qs.filter(game_account_id=account)
        if resource >= 0:
            qs = qs.filter(resource_idx=resource)
        entries += [_public_entry(o) for o in qs.exclude(SEARCH)[:limit]]
        entries += [_search_entry(g) for g in searches(qs.filter(SEARCH)[:5000])]
    if kind in ("", "interno"):
        qs = (InternalMarketOrder.objects.select_related("buyer_game_account", "seller_game_account", "buy_job")
              .exclude(seller_account=None).order_by("-created_at"))
        if account:
            qs = qs.filter(buyer_game_account_id=account)
        if seller:
            qs = qs.filter(seller_game_account_id=seller)
        if resource >= 0:
            qs = qs.filter(resource_idx=resource)
        entries += [_internal_entry(o) for o in qs[:limit]]
    if kind in ("", "sobra") and not seller:
        qs = SurplusSale.objects.select_related("game_account").order_by("-created_at")
        if account:
            qs = qs.filter(game_account_id=account)
        if resource >= 0:
            qs = qs.filter(resource_idx=resource)
        entries += [_surplus_entry(s) for s in qs[:limit]]
    entries.sort(key=lambda e: e["date"], reverse=True)
    counts = {"": len(entries)}
    for key in ("sea", "done", "stopped", "failed"):
        counts[key] = sum(1 for e in entries if e["state"] == key or (key == "sea" and e["state"] in ("buying", "selling")))
    if state:
        entries = [e for e in entries if e["state"] == state or (state == "sea" and e["state"] in ("buying", "selling"))]
    page = Paginator(entries, PAGE_SIZE).get_page(params.get("page") or 1)
    return {"page": page, "counts": counts}


def order_story(key: str) -> dict | None:
    """The drawer beside the list: what happened to one purchase, step by step."""
    kind, _, pk = (key or "").partition(":")
    now = timezone.now()
    if kind == "geral":
        order = (PublicMarketOrder.objects.filter(pk=pk or None).select_related("game_account")
                 .prefetch_related("purchases").first())
        if order is None:
            return None
        entry = _public_entry(order)
        group = None
        if order.status == "stopped" and found_no_offer(order):
            group = next(iter(searches(PublicMarketOrder.objects.select_related("game_account").prefetch_related("purchases").filter(
                SEARCH, game_account=order.game_account, resource_idx=order.resource_idx, buyer_city_id=order.buyer_city_id))), None)
        if group:
            entry = _search_entry(group)
        needs = ", ".join(f"{t.get('need', 0)} em {t.get('city_name') or t.get('city_id')}" for t in order.targets or [])
        steps = [{"tone": "done", "title": "Pedido pelo plano", "text": order.purpose or needs,
                  "sub": f"faltava {needs}" if needs and order.purpose else "", "when": order.created_at}]
        # every step in the order it happened; what is still at sea goes last, by when it arrives
        purchases = list(order.purchases.all().order_by("bought_at"))
        many = len(purchases) > 1
        for number, p in enumerate(purchases, 1):
            tag = f" · viagem {number}" if many else ""
            steps.append({"tone": "done", "title": f"Comprado de {p.seller_player or p.seller_city_name}{tag}",
                          "text": f"{p.amount:,} × {p.unit_price} em {p.seller_city_name} · {p.ships} barcos".replace(",", "."),
                          "when": p.bought_at})
            if p.status == "traveling":
                trip = trip_view(p, now)
                steps.append({"tone": "now", "title": ("Indo com o ouro" if trip["phase"] == "out" else "Voltando carregado") + tag,
                              "text": trip["eta_label"], "when": trip.get("eta"), "eta": True})
            elif p.status == "delivered":
                steps.append({"tone": "done", "title": f"Chegou em {order.buyer_city_name}{tag}",
                              "text": "seguiu para as cidades do pedido" if p.forwarded else "", "when": p.delivered_at})
            elif p.status == "refunded":
                steps.append({"tone": "end", "title": f"Devolvida pelo vendedor{tag}",
                              "text": "não entregou; o ouro voltou e a compra seguiu com outro vendedor", "when": p.delivered_at})
            else:
                steps.append({"tone": "bad", "title": f"Viagem não confirmada{tag}", "text": p.note, "when": p.delivered_at})
        if group:
            steps[0]["when"] = group["since"]
            steps.append({"tone": "end", "title": f"Sem oferta ao alcance · {entry['reason']}",
                          "text": "", "when": group["last"]})
            if group["looking"]:
                steps.append({"tone": "now", "title": "Procura de novo", "text": "", "when": group["next"], "eta": True})
        elif order.status != "open":
            steps.append({"tone": "bad" if order.status == "failed" else ("end" if order.status == "stopped" else "done"),
                          "title": {"done": "Concluída", "stopped": "Encerrada", "failed": "Falhou",
                                    "cancelled": "Cancelada"}.get(order.status, order.status),
                          "text": order.reason, "when": order.finished_at})
        far = now + timedelta(days=3650)
        steps[1:] = sorted(steps[1:], key=lambda step: (bool(step.get("eta")), step["when"] or far))   # the request stays first
        if order.attention_cleared_at:
            steps.append({"tone": "done", "title": "Marcada como resolvida", "text": order.attention_cleared_by, "when": order.attention_cleared_at})
        avg = round(order.gold_spent / order.amount_bought, 1) if order.amount_bought else None
        return {**entry, "steps": steps, "price": avg, "where": "mercado geral"}
    if kind == "interno":
        order = (InternalMarketOrder.objects.filter(pk=pk or None)
                 .select_related("buyer_game_account", "seller_game_account").first())
        if order is None:
            return None
        entry = _internal_entry(order)
        steps = [{"tone": "done", "title": "Pedido", "text": entry["purpose"], "when": order.created_at}]
        if order.seller_game_account_id:
            steps.append({"tone": "done", "title": f"Vendedor: {_ga_name(order.seller_game_account)}",
                          "text": f"{_int(order.amount):,} × {order.unit_price}".replace(",", "."), "when": None})
        final = {"completed": ("done", "Concluída"), "failed": ("bad", "Falhou"), "canceled": ("warn", "Cancelada")}
        tone, title = final.get(order.status, ("now", order.get_status_display()))
        steps.append({"tone": tone, "title": title, "text": entry["reason"], "when": order.updated_at})
        if order.attention_cleared_at:
            steps.append({"tone": "done", "title": "Marcada como resolvida", "text": order.attention_cleared_by, "when": order.attention_cleared_at})
        return {**entry, "steps": steps, "price": order.unit_price, "where": "entre as contas", "pk": order.pk}
    if kind == "sobra":
        sale = SurplusSale.objects.filter(pk=pk or None).select_related("game_account").first()
        if sale is None:
            return None
        entry = _surplus_entry(sale)
        steps = [{"tone": "done", "title": "Faltou ouro para comprar", "text": sale.purpose,
                  "sub": f"juntar {sale.gold_target:,} de ouro · sobra {sale.amount_max:,} acima do limite do armazém".replace(",", "."),
                  "when": sale.created_at}]
        for s in sale.sales or []:
            if not isinstance(s, dict):
                continue
            steps.append({"tone": "done", "title": f"Vendido para {s.get('buyer_player') or s.get('buyer_city') or '?'}",
                          "text": f"{_int(s.get('amount')):,} × {_int(s.get('unit_price'))} em {s.get('buyer_city') or '?'} · "
                                  f"{_int(s.get('ships'))} barcos · o ouro entra na chegada".replace(",", "."),
                          "when": parse_datetime(str(s.get("at") or "")) if s.get("at") else None})
        if sale.status != "open":
            steps.append({"tone": "bad" if sale.status == "failed" else ("end" if sale.status == "stopped" else "done"),
                          "title": {"done": "Concluída", "stopped": "Encerrada", "failed": "Falhou",
                                    "cancelled": "Cancelada"}.get(sale.status, sale.status),
                          "text": sale.reason, "when": sale.finished_at})
        price = round(sale.gold_received / sale.amount_sold, 1) if sale.amount_sold else None
        return {**entry, "steps": steps, "price": price, "where": "venda da sobra"}
    return None


# ---- accounts ---------------------------------------------------------------------------------------------------
def account_rows(params) -> dict:
    """Who buys and sells, with what each account really has: gold = now - reserved - Res. Ouro; each resource =
    what every city has above the minimum stock, less what is promised in sales between the accounts."""
    from .services import buyer_market_gold_position
    from .views import _build_participant_rows, _snapshot_cities

    view = params.get("view") or ""
    selling = {}
    for order in InternalMarketOrder.objects.filter(status__in=INTERNAL_ACTIVE).only("seller_game_account_id", "resource_idx", "amount"):
        key = (order.seller_game_account_id, order.resource_idx)
        selling[key] = selling.get(key, 0) + _int(order.amount)
    rows = []
    every = _build_participant_rows()
    for row in every:
        ga = row["ga"]
        if view == "geral" and not ga.open_for_public_market:
            continue
        if view == "fechadas" and (ga.open_for_market or ga.open_for_public_market):
            continue
        pos = row["gold_position"] or buyer_market_gold_position(ga)
        current, reserved, minimum = pos["current"], pos["reserved"], pos["minimum"]
        available = max(0, current - reserved - minimum)
        base = max(1, current)
        cities = _snapshot_cities(ga)
        stock = []
        for idx, _label, _icon in RESOURCES:
            total = sum(max((_int(c.get(k)) for k in STOCK_KEYS[idx]), default=0) for c in cities)
            above = sum(max(0, max((_int(c.get(k)) for k in STOCK_KEYS[idx]), default=0)
                            - ga.min_stock_for(c.get("warehouse_capacity"))) for c in cities)
            promised = selling.get((ga.pk, idx), 0)
            free = max(0, above - promised)
            stock.append({"idx": idx, "free": free, "total": total, "promised": promised,
                          "pct": min(100, int(free * 100 / total)) if total else 0})
        rows.append({**row, "available": available, "reserved": reserved, "minimum": minimum, "current": current,
                     "bar": {"reserved": min(100, reserved * 100 // base), "minimum": min(100, minimum * 100 // base),
                             "free": min(100, available * 100 // base)},
                     "stock_free": stock})
    counts = {"all": len(every)}
    page = Paginator(rows, PAGE_SIZE).get_page(params.get("page") or 1)
    return {"page": page, "counts": counts}


# ---- balance: the general market beside the purchases between the accounts ----------------------------------------
def public_balance(days: int, now=None) -> dict:
    now = now or timezone.now()
    # N-360: a purchase the seller did not deliver cost nothing (the gold came back)
    qs = PublicMarketPurchase.objects.select_related("order", "order__game_account").exclude(status="refunded")
    if days:
        qs = qs.filter(bought_at__gte=now - timedelta(days=days))
    totals = {"gold": 0, "amount": 0, "delivered": 0, "trips": 0}
    by_account, by_seller, by_resource = {}, {}, {}
    for p in qs:
        totals["gold"] += p.total_gold
        totals["amount"] += p.amount
        totals["trips"] += 1
        if p.status == "delivered":
            totals["delivered"] += p.amount
        name = _ga_name(p.order.game_account)
        acc = by_account.setdefault(name, {"name": name, "gold": 0, "amount": 0})
        acc["gold"] += p.total_gold
        acc["amount"] += p.amount
        seller = by_seller.setdefault(p.seller_player or p.seller_city_name, {"name": p.seller_player or p.seller_city_name,
                                                                              "gold": 0, "amount": 0, "buyers": set()})
        seller["gold"] += p.total_gold
        seller["amount"] += p.amount
        seller["buyers"].add(name)
        res = by_resource.setdefault(p.order.resource_idx, {"gold": 0, "amount": 0})
        res["gold"] += p.total_gold
        res["amount"] += p.amount
    sellers = sorted(by_seller.values(), key=lambda s: -s["gold"])
    for s in sellers:
        s["buyers"] = ", ".join(sorted(s["buyers"]))
    return {"totals": totals, "accounts": sorted(by_account.values(), key=lambda a: -a["gold"]), "sellers": sellers[:8],
            "prices": {idx: round(v["gold"] / v["amount"], 1) for idx, v in by_resource.items() if v["amount"]}}


def account_choices() -> list:
    from apps.jobs.services.eligibility import enabled_game_accounts

    return list(GameAccount.objects.filter(enabled_game_accounts()).order_by("name").only("pk", "name"))


def freshness() -> dict:
    """When the movements (snapshots) and the offers were last read."""
    from .models import PublicMarketScan

    snap = AccountSnapshot.objects.order_by("-updated_at").values_list("updated_at", flat=True).first()
    scan = PublicMarketScan.objects.order_by("-scanned_at").values_list("scanned_at", flat=True).first()
    return {"moves": snap, "offers": scan}
