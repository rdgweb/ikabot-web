"""N-350: construction plans buying what they lack from other players (Mercado geral).

An account opened to the general market on the market page (like the internal one) gets, for a city and resource
whose level cannot start, an order bought by the purchase job (action 812) in as many trips as the free merchant
ships need. Each trip is recorded (seller, price, ships, going and coming back) and its gold leaves the snapshot when
the game takes it. Never from a city of an account registered in this hub, of any organization.
"""

from __future__ import annotations

import math
from datetime import timedelta

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from apps.accounts.models import GameAccount
from apps.game.models import AccountSnapshot

from .models import PublicMarketOrder, PublicMarketPurchase

BUY_ACTION_CODE = 812
MIN_ORDER_AMOUNT = 5_000
ROUND_TO = 100
STOPPED_COOLDOWN = timedelta(hours=1)
NO_OFFER_COOLDOWN = timedelta(hours=2)   # N-408: nobody sells it within reach -- from the second try in a row on
NO_OFFER_REASON = "sem oferta"           # how the purchase job starts the reason when it found no seller
NO_OFFER = Q(status="stopped", amount_bought=0, reason__startswith=NO_OFFER_REASON)
REFUND_SET_ASIDE = timedelta(hours=6)   # N-360: a seller that did not deliver stays out for this resource
RESOURCE_LABELS = {0: "Madeira", 1: "Vinho", 2: "Mármore", 3: "Cristal", 4: "Enxofre"}


def _int(value, default=0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _gold_reserve(ga: GameAccount) -> int:
    """Res. Ouro in gold: the amount, or the share of the gold the account has now."""
    from .services import buyer_market_gold_position

    return buyer_market_gold_position(ga)["minimum"]


def terms(ga: GameAccount) -> dict:
    """What the agent needs to decide: open to the general market, the internal market, price and gold reserve."""
    return {
        "open": bool(ga.open_for_public_market),
        "internal_open": bool(ga.open_for_market),
        "max_price": int(ga.public_market_max_price or 0),
        "min_gold": _gold_reserve(ga),
    }


def registered_city_ids(server_id: str) -> set[int]:
    """Every city of every account registered in this hub on the server -- of any organization."""
    ids: set[int] = set()
    rows = AccountSnapshot._base_manager.filter(game_account__server_id=server_id).values_list("cities", flat=True)
    for cities in rows:
        for city in cities if isinstance(cities, list) else []:
            if isinstance(city, dict) and _int(city.get("id")) > 0:
                ids.add(_int(city.get("id")))
    return ids


def registered_player_names(server_id: str) -> set[str]:
    names = GameAccount._base_manager.filter(server_id=server_id).exclude(name="").values_list("name", flat=True)
    return {str(name).strip().lower() for name in names if str(name).strip()}


def allowed_offers(ga: GameAccount, offers: list) -> list[int]:
    """The offer cities the account may buy from: none of a city or player registered in this hub."""
    cities = registered_city_ids(ga.server_id)
    players = registered_player_names(ga.server_id)
    allowed = []
    for offer in offers if isinstance(offers, list) else []:
        if not isinstance(offer, dict):
            continue
        city_id = _int(offer.get("city_id"))
        player = str(offer.get("player_name") or "").strip().lower()
        if city_id > 0 and city_id not in cities and (not player or player not in players):
            allowed.append(city_id)
    return allowed


def offer_limits(ga: GameAccount, resource_idx: int) -> dict:
    """N-360: what the sellers' listings still show but is already ours, and the sellers set aside.

    The game takes the goods from the seller only when the ships get there, so while they go the offer keeps
    the full amount and other orders (of this account or of another one of the organization, same world)
    bought the same lot again. taken = {seller city: amount bought and not loaded yet}; set_aside = sellers
    that did not deliver this resource in the last hours."""
    now = timezone.now()
    org_id = getattr(ga.account, "organization_id", None)
    same = PublicMarketPurchase._base_manager.filter(order__resource_idx=int(resource_idx),
                                                     order__game_account__server_id=ga.server_id)
    if org_id:
        same = same.filter(order__game_account__account__organization_id=org_id)
    else:
        same = same.filter(order__game_account=ga)
    taken: dict[int, int] = {}
    for p in same.filter(status="traveling", bought_at__gte=now - timedelta(days=2)):
        # the ships load at the seller about halfway through the trip; after that the listing already dropped
        loaded_at = p.bought_at + ((p.arrival_at - p.bought_at) / 2 if p.arrival_at else timedelta(hours=1))
        if loaded_at > now:
            taken[p.seller_city_id] = taken.get(p.seller_city_id, 0) + p.amount
    set_aside = sorted(set(same.filter(status="refunded", updated_at__gte=now - REFUND_SET_ASIDE)
                           .values_list("seller_city_id", flat=True)))
    return {"taken": {str(k): v for k, v in taken.items()}, "set_aside": set_aside}


def order_amount(needed: int, target: int) -> int:
    """What the plan asked (it applies the minimum of 5.000 and the warehouse), never less than the level lacks,
    rounded up."""
    amount = max(_int(needed), _int(target))
    return int(math.ceil(amount / ROUND_TO) * ROUND_TO)


def _city(ga: GameAccount, city_id: int) -> dict | None:
    snap = AccountSnapshot._base_manager.filter(game_account=ga).first()
    for city in (snap.cities if snap and isinstance(snap.cities, list) else []):
        if isinstance(city, dict) and _int(city.get("id")) == int(city_id):
            return city
    return None


def _target_entry(city_id: int, city_name: str, need: int, purpose: str) -> dict:
    return {"city_id": int(city_id), "city_name": city_name[:128], "need": max(0, int(need)), "purpose": purpose[:120],
            "sent": 0}


def _purpose_text(targets: list[dict]) -> str:
    """'Esconderijo Lv 11 em Hera, Ártemis e Kali' -- grouped by what asked for it."""
    groups: dict[str, list[str]] = {}
    for t in targets:
        groups.setdefault(str(t.get("purpose") or "").strip(), []).append(str(t.get("city_name") or t.get("city_id")))
    parts = []
    for purpose, cities in groups.items():
        names = cities[0] if len(cities) == 1 else ", ".join(cities[:-1]) + " e " + cities[-1]
        parts.append(f"{purpose} em {names}" if purpose else f"obras em {names}")
    return "; ".join(parts)[:255]


def found_no_offer(order: PublicMarketOrder) -> bool:
    return order.status == "stopped" and not order.amount_bought and order.reason.startswith(NO_OFFER_REASON)


def retry_wait(order: PublicMarketOrder) -> timedelta:
    """How long an order that stopped holds the next one back."""
    return NO_OFFER_COOLDOWN if found_no_offer(order) and order.attempts > 1 else STOPPED_COOLDOWN


def seller_in_reach(ga: GameAccount, order: PublicMarketOrder) -> int | None:
    """N-408: a seller this order could buy from, seen by any reading of the same world after its last try.

    The market reaches ceil(level / 2) islands in a straight line, rounded down (checked against the distances the
    game shows). Never a registered account, a seller set aside, one above the highest price, or one that already
    brought a try of this order forward."""
    from apps.worldintel.models import WorldDumpCity

    from .models import PublicMarketOffer
    from .services import _find_branchoffice_info

    city = _city(ga, order.buyer_city_id)
    info = _find_branchoffice_info(city) if city else None
    if not info or not info.get("max_range") or order.finished_at is None:
        return None
    offers = PublicMarketOffer._base_manager.filter(
        kind="sell", resource_idx=order.resource_idx, amount__gt=0, is_internal=False,
        scan__game_account__server_id=ga.server_id, scan__scanned_at__gt=order.finished_at,
    ).exclude(city_id__in=[_int(c) for c in order.woken_by or []])
    if ga.public_market_max_price:
        offers = offers.filter(unit_price__lte=ga.public_market_max_price)
    offers = list(offers.values("city_id", "player_name"))
    if not offers:
        return None
    aside = set(offer_limits(ga, order.resource_idx)["set_aside"])
    allowed = {c for c in allowed_offers(ga, offers) if c not in aside}
    if not allowed:
        return None
    x, y = _int(city.get("x"), -1), _int(city.get("y"), -1)
    places = (WorldDumpCity._base_manager.filter(game_city_id__in=[str(c) for c in allowed],
                                                 dump__game_account__server_id=ga.server_id)
              .order_by("dump__captured_at").values_list("game_city_id", "island__x", "island__y"))
    where = {_int(c): (cx, cy) for c, cx, cy in places}      # the latest reading of each city stays
    for city_id, (cx, cy) in sorted(where.items()):
        if cx is not None and cy is not None and int(math.hypot(cx - x, cy - y)) <= info["max_range"]:
            return city_id
    return None


def _same_plan(order: PublicMarketOrder, source_job) -> bool:
    if order.source_job is None or source_job is None:
        return order.source_job_id is None and source_job is None
    return (order.source_job.root_job_id or order.source_job.pk) == (source_job.root_job_id or source_job.pk)


def create_order(ga: GameAccount, *, target_city_id: int, resource_idx: int, amount_needed: int, amount_target: int,
                 source_job=None, purpose: str = "") -> dict:
    """A construction plan asks to buy a resource for a city.

    One open order per account, resource and buyer city (the Branch Office the goods land in): a city that also lacks
    it joins the open order -- its need is added and the order grows when what it buys no longer covers every city --
    so several cities never become several minimum purchases. Another order only when another Branch Office buys.
    Returns {ok, created, joined, order_id, status} or {ok: False, error}."""
    from apps.jobs.services.workflows import create_job_with_workflow

    from .services import _city_name, buyer_market_gold_position, find_buyer_branchoffice
    from .surplus import describe, gold_gap, plan_sale

    if not ga.open_for_public_market:
        return {"ok": False, "error": "closed"}
    if resource_idx not in RESOURCE_LABELS or _int(target_city_id) <= 0 or _int(amount_needed) <= 0:
        return {"ok": False, "error": "invalid"}
    target_city_id, need = int(target_city_id), int(amount_needed)
    buyer_city_id, bo_pos = find_buyer_branchoffice(ga, preferred_city_id=target_city_id, target_city_id=target_city_id)
    if buyer_city_id is None or bo_pos < 0:
        return {"ok": False, "error": "no_branch_office"}
    target_city = _city(ga, target_city_id)
    target_name = _city_name(target_city, target_city_id)[:128]
    key = {"game_account": ga, "resource_idx": int(resource_idx), "buyer_city_id": int(buyer_city_id)}
    with transaction.atomic():
        active = (PublicMarketOrder._base_manager.select_for_update()
                  .filter(status__in=PublicMarketOrder.ACTIVE_STATUSES, **key).order_by("created_at").first())
        if active is not None:
            targets = [dict(t) for t in (active.targets or []) if isinstance(t, dict)]
            mine = next((t for t in targets if _int(t.get("city_id")) == target_city_id), None)
            if mine is None:
                targets.append(_target_entry(target_city_id, target_name, need, purpose))
            else:     # asked again: the need it has now (the stock may have moved), never less than what it was sent
                mine["need"] = max(need + _int(mine.get("sent")), _int(mine.get("need")))
                if purpose:
                    mine["purpose"] = purpose[:120]
            needs = sum(_int(t.get("need")) for t in targets)
            active.targets = targets
            active.amount_needed = needs
            active.amount_target = max(active.amount_target, order_amount(needs, needs))
            active.purpose = _purpose_text(targets)
            active.save(update_fields=["targets", "amount_needed", "amount_target", "purpose", "updated_at"])
            return {"ok": True, "created": False, "joined": mine is None, "order_id": str(active.pk),
                    "status": active.status, "amount_target": active.amount_target}
    # no order while every coin is inside the gold reserve: the job would only stop at once (IronBEER opened one every
    # plan check, each stopped with "ouro na reserva"); joining an open order above is still fine
    position = buyer_market_gold_position(ga)
    gap = gold_gap(ga, resource_idx=int(resource_idx), amount=need, position=position)
    if position["current"] - position["reserved"] - position["minimum"] <= 0:
        # N-356: the account may sell what it has too much of to pay for it; the plan asks again when the gold is in
        sale = plan_sale(ga, for_resource_idx=int(resource_idx), gold_needed=gap, source_job=source_job,
                         purpose=f"{RESOURCE_LABELS.get(int(resource_idx), '').lower()} para {target_name}"
                                 + (f" ({purpose})" if purpose else ""))
        detail = f"ouro {position['current']:,} dentro da Res. Ouro de {position['minimum']:,}".replace(",", ".")
        return {"ok": False, "error": "no_gold", "detail": detail + (f"; {describe(sale)}" if sale else ""),
                "surplus_sale_id": str(sale.pk) if sale else None}
    last = (PublicMarketOrder._base_manager.filter(finished_at__isnull=False, **key).select_related("source_job")
            .order_by("-finished_at").first())
    seller = None
    if last is not None and last.status in ("stopped", "failed") and last.finished_at + retry_wait(last) > timezone.now():
        seller = seller_in_reach(ga, last) if found_no_offer(last) else None
        if seller is None:
            return {"ok": False, "error": "cooldown", "detail": last.reason}
    # N-408: nobody was selling -- the plan's same order looks again, it is not one more order
    again = last if last is not None and found_no_offer(last) and _same_plan(last, source_job) else None
    buyer_city = _city(ga, int(buyer_city_id))
    amount = order_amount(need, amount_target)
    targets = [_target_entry(target_city_id, target_name, need, purpose)]
    with transaction.atomic():
        asked = {
            "source_job": source_job, "target_city_id": target_city_id, "target_city_name": target_name,
            "buyer_city_name": _city_name(buyer_city, buyer_city_id)[:128], "buyer_branchoffice_pos": int(bo_pos),
            "amount_needed": need, "amount_target": amount, "targets": targets, "purpose": _purpose_text(targets),
        }
        if again is not None:
            woken = [_int(c) for c in again.woken_by or []] + ([seller] if seller else [])
            reopened = PublicMarketOrder._base_manager.filter(pk=again.pk, status="stopped").update(
                status="open", reason="", finished_at=None, attempts=again.attempts + 1, woken_by=woken[-50:],
                updated_at=timezone.now(), **asked)
            if not reopened:      # another request got here first
                return {"ok": False, "error": "cooldown", "detail": again.reason}
            order = PublicMarketOrder._base_manager.select_related("game_account").get(pk=again.pk)
        else:
            order = PublicMarketOrder.objects.create(game_account=ga, resource_idx=int(resource_idx),
                                                     buyer_city_id=int(buyer_city_id),
                                                     woken_by=[seller] if seller else [], **asked)
        job = create_job_with_workflow(
            account=ga.account, game_account=ga, node=ga.account.node, action_code=BUY_ACTION_CODE,
            source_job=source_job,
            inputs={
                "public_order_id": str(order.pk),
                "resource_idx": order.resource_idx,
                "target_city_id": order.target_city_id, "target_city_name": order.target_city_name,
                "buyer_city_id": order.buyer_city_id, "buyer_city_name": order.buyer_city_name,
                "buyer_branchoffice_pos": order.buyer_branchoffice_pos,
                "amount_total": amount, "amount_needed": order.amount_needed,
            },
            status="queued", timeout_sec=7200, start_new_run=False, trigger_type="public_market_buy",
        )
        order.job = job
        order.save(update_fields=["job", "updated_at"])
    # N-356: free gold that does not cover the estimated cost -- the order buys what it can, the surplus pays the rest
    sale = plan_sale(ga, for_resource_idx=order.resource_idx, gold_needed=gap, order=order, source_job=source_job,
                     purpose=f"{RESOURCE_LABELS.get(order.resource_idx, '').lower()} para {target_name}"
                             + (f" ({purpose})" if purpose else "")) if gap > 0 else None
    return {"ok": True, "created": True, "joined": False, "order_id": str(order.pk), "status": order.status,
            "amount_target": amount, "surplus_sale_id": str(sale.pk) if sale else None}


def order_state(order: PublicMarketOrder) -> dict:
    """What the purchase job reads each run: the order may have grown or been cancelled since it started."""
    return {
        "order_id": str(order.pk), "status": order.status, "amount_target": order.amount_target,
        "amount_bought": order.amount_bought, "amount_delivered": order.amount_delivered,
        "buyer_city_id": order.buyer_city_id, "purpose": order.purpose,
        "targets": [t for t in (order.targets or []) if isinstance(t, dict)],
    }


def _set_snapshot_gold(ga: GameAccount, gold: int) -> None:
    snap = AccountSnapshot._base_manager.filter(game_account=ga).first()
    if snap is None:
        return
    base = dict(snap.base_snapshot or {})
    base["gold"] = int(gold)
    AccountSnapshot._base_manager.filter(pk=snap.pk).update(base_snapshot=base)


def record_purchase(order: PublicMarketOrder, data: dict) -> PublicMarketPurchase:
    """A trip bought: the order counts it and the snapshot gets the gold the game shows after it."""
    amount = max(0, _int(data.get("amount")))
    price = max(0, _int(data.get("unit_price")))
    total = amount * price
    before = data.get("gold_before")
    after = data.get("gold_after")
    charged = True
    if before is not None and after is not None:
        charged = _int(before) - _int(after) >= int(total * 0.9)
    eta = _int(data.get("arrival_seconds"))
    now = timezone.now()
    with transaction.atomic():
        purchase = PublicMarketPurchase.objects.create(
            order=order, seller_city_id=_int(data.get("seller_city_id")),
            seller_city_name=str(data.get("seller_city_name") or "")[:128],
            seller_player=str(data.get("seller_player") or "")[:128],
            amount=amount, unit_price=price, total_gold=total, ships=max(0, _int(data.get("ships"))),
            gold_before=_int(before) if before is not None else None,
            gold_after=_int(after) if after is not None else None,
            charged=charged, bought_at=now, arrival_at=now + timedelta(seconds=eta) if eta > 0 else None,
        )
        PublicMarketOrder.objects.filter(pk=order.pk).update(
            amount_bought=order.amount_bought + amount, gold_spent=order.gold_spent + total, updated_at=now,
        )
        if after is not None:
            _set_snapshot_gold(order.game_account, _int(after))
    order.refresh_from_db()
    return purchase


def update_purchase(purchase: PublicMarketPurchase, *, status: str, forwarded: bool = False, note: str = "",
                    forwarded_to: dict | None = None) -> None:
    """A trip arrived (or failed). forwarded_to = {city_id: amount} sent on from the buyer city to the cities it was for."""
    now = timezone.now()
    fields = ["status", "updated_at"]
    previous = purchase.status
    purchase.status = status if status in dict(PublicMarketPurchase.STATUS_CHOICES) else purchase.status
    with transaction.atomic():
        order = PublicMarketOrder._base_manager.select_for_update().get(pk=purchase.order_id)
        order_fields = ["updated_at"]
        if purchase.status == "refunded" and previous != "refunded":
            # N-360: the gold came back and nothing arrives -- the order buys this amount again, elsewhere
            order.amount_bought = max(0, order.amount_bought - purchase.amount)
            order.gold_spent = max(0, order.gold_spent - purchase.total_gold)
            order_fields += ["amount_bought", "gold_spent"]
            note = note or "o vendedor não entregou; ouro devolvido"
            purchase.delivered_at = now
            fields.append("delivered_at")
        if purchase.status == "delivered" and purchase.delivered_at is None:
            purchase.delivered_at = now
            fields.append("delivered_at")
            order.amount_delivered += purchase.amount
            order_fields.append("amount_delivered")
        if forwarded_to:
            sent = {str(k): _int(v) for k, v in forwarded_to.items() if _int(v) > 0}
            targets = [dict(t) for t in (order.targets or []) if isinstance(t, dict)]
            for t in targets:
                t["sent"] = _int(t.get("sent")) + sent.get(str(t.get("city_id")), 0)
            order.targets = targets
            order_fields.append("targets")
            forwarded = forwarded or bool(sent)
        order.save(update_fields=order_fields)
        if forwarded:
            purchase.forwarded = True
            fields.append("forwarded")
        if note:
            purchase.note = note[:255]
            fields.append("note")
        purchase.save(update_fields=fields)


def finish_order(order: PublicMarketOrder, *, status: str, reason: str = "") -> None:
    if status not in ("done", "stopped", "failed", "cancelled"):
        return
    order.status = status
    order.reason = reason[:255]
    order.finished_at = timezone.now()
    order.save(update_fields=["status", "reason", "finished_at", "updated_at"])


def uncharged_gold(ga: GameAccount) -> int:
    """Gold of trips on their way that the game has not taken yet (counted as reserved, like internal orders)."""
    total = (PublicMarketPurchase._base_manager.filter(order__game_account=ga, status="traveling", charged=False)
             .aggregate(total=Sum("total_gold"))["total"])
    return int(total or 0)


def searches(orders) -> list[dict]:
    """N-408: the purchases that found nobody selling, one per account, resource and Branch Office, with how many
    times it was tried (older plans opened one order per try). Newest try first."""
    groups: dict[tuple, dict] = {}
    for order in orders:
        last = order.finished_at or order.updated_at
        g = groups.setdefault((order.game_account_id, order.resource_idx, order.buyer_city_id), {
            "order": order, "tries": 0, "since": order.created_at, "last": last, "cities": [],
        })
        g["tries"] += order.attempts
        g["since"] = min(g["since"], order.created_at)
        if last > g["last"]:
            g["order"], g["last"] = order, last
        names = [t.get("city_name") for t in order.targets or [] if isinstance(t, dict)] or [order.target_city_name]
        g["cities"] += [name for name in names if name and name not in g["cities"]]
    now = timezone.now()
    for g in groups.values():
        g["next"] = g["last"] + retry_wait(g["order"])
        # the plan asks again on its next pass after the wait; long past it, nothing is looking any more
        g["looking"] = g["order"].status == "open" or g["next"] + STOPPED_COOLDOWN > now
        g["due"] = g["next"] <= now
        g["for_cities"] = g["cities"] if g["cities"] != [g["order"].buyer_city_name] else []
    return sorted(groups.values(), key=lambda g: g["last"], reverse=True)


# an order that found no offer, or is looking again right now
SEARCH = NO_OFFER | Q(status="open", amount_bought=0, attempts__gt=1)


def orders_for_plan(job) -> dict:
    """The general market orders of a construction plan (any job of its chain): {orders, searches}."""
    from apps.jobs.models import Job

    root = job.root_job_id or job.pk
    chain = Job.objects.filter(game_account_id=job.game_account_id).filter(pk=root) | \
        Job.objects.filter(game_account_id=job.game_account_id, root_job_id=root)
    orders = PublicMarketOrder.objects.filter(source_job__in=chain)
    return {"orders": list(orders.exclude(SEARCH).prefetch_related("purchases")[:30]),
            "searches": searches(orders.filter(SEARCH))}


def recent_orders(limit: int = 20) -> list[PublicMarketOrder]:
    return list(PublicMarketOrder.objects.select_related("game_account").prefetch_related("purchases")[:limit])
