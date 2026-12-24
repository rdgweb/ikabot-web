"""N-231: the Asaas notices read as charges. The Asaas may repeat a notice, tell the same payment twice (confirmed, then
received when the card settles, a month later) or deliver them out of order: what counts is the charge, once."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from .models import BillingAccount, BillingEvent

PAID = ("PAYMENT_CONFIRMED", "PAYMENT_RECEIVED")
UNDONE = ("PAYMENT_REFUNDED", "PAYMENT_DELETED", "PAYMENT_CHARGEBACK_REQUESTED")
ENDED = ("SUBSCRIPTION_DELETED", "SUBSCRIPTION_INACTIVATED")

STATES = {"paid": "Paga", "undone": "Devolvida", "deleted": "Cancelada", "overdue": "Vencida", "refused": "Recusada", "open": "Em aberto"}


def told(organization_id, events, object_id, *, before=None) -> bool:
    """Was one of these events already told about this payment or subscription?"""
    if not object_id:
        return False
    rows = BillingEvent.objects.filter(organization_id=organization_id, event__in=events)
    if before is not None:
        rows = rows.exclude(pk=before.pk)
    return any(data.get("id") == object_id for data in rows.values_list("data", flat=True))


def late(record: BillingEvent, obj: dict) -> str:
    """Why this payment notice changes nothing by now ('' when it does)."""
    if obj.get("object") != "payment":
        return ""
    org, payment = record.organization_id, obj.get("id")
    if record.event in PAID:
        if told(org, UNDONE, payment, before=record):
            return "already-undone"
        if told(org, PAID, payment, before=record):
            return "already-paid"
    if record.event in ("PAYMENT_OVERDUE", "PAYMENT_CREATED") and told(org, PAID + UNDONE, payment, before=record):
        return "already-settled"
    return ""


def _state(events: set) -> str:
    if events & {"PAYMENT_REFUNDED", "PAYMENT_CHARGEBACK_REQUESTED"}:
        return "undone"
    if events & set(PAID):
        return "paid"
    if "PAYMENT_DELETED" in events:
        return "deleted"
    if events & {"PAYMENT_CREDIT_CARD_CAPTURE_REFUSED", "PAYMENT_REPROVED_BY_RISK_ANALYSIS"}:
        return "refused"
    return "overdue" if "PAYMENT_OVERDUE" in events else "open"


METHODS = {"CREDIT_CARD": "Cartão", "PIX": "Pix", "BOLETO": "Boleto"}


def charges(organization=None, limit: int | None = 12) -> list[dict]:
    """The organization's charges (every organization's without one), newest first: value, due date and how each one ended."""
    found: dict[str, dict] = {}
    events = BillingEvent.objects.filter(event__startswith="PAYMENT_", organization__isnull=False).select_related("organization")
    if organization is not None:
        events = events.filter(organization=organization)
    for row in events.order_by("received_at"):
        payment = row.data.get("id")
        if not payment:
            continue
        item = found.setdefault(payment, {"id": payment, "events": set(), "value": None, "due": None, "monthly": False, "at": row.received_at,
                                            "organization": row.organization, "what": "", "type": "", "pay_url": ""})
        item["events"].add(row.event)
        item["monthly"] = item["monthly"] or bool(row.data.get("subscription"))
        if row.event in PAID and "paid_at" not in item:
            item["paid_at"] = row.received_at
        if row.event == "PAYMENT_REFUNDED":
            item["back_at"] = row.received_at
        item["what"] = row.data.get("what") or item["what"]
        item["type"] = row.data.get("billingType") or item["type"]
        item["pay_url"] = row.data.get("invoiceUrl") or item["pay_url"]
        try:
            item["value"] = Decimal(str(row.data["value"]))
        except (KeyError, InvalidOperation):
            pass
        try:
            item["due"] = date.fromisoformat(str(row.data.get("dueDate"))[:10])
        except ValueError:
            pass
    rows = sorted(found.values(), key=lambda item: item["at"], reverse=True)[:limit]
    for item in rows:
        item["state"] = _state(item["events"])
        item["label"] = STATES[item["state"]]
        item["kind"] = "Mensalidade" if item["monthly"] else "Diferença"
        item["method"] = METHODS.get(item["type"], "")
        item["number"] = item["id"].removeprefix("pay_")[-10:].upper()
        if item["state"] not in ("open", "overdue", "refused") or not item["pay_url"].startswith(("https://www.asaas.com/", "https://sandbox.asaas.com/")):
            item["pay_url"] = ""
    return rows


def withdrawal(account: BillingAccount, now=None) -> dict | None:
    """N-231: in the first 7 days of the first contract the customer may give up and get everything back."""
    from django.utils import timezone

    from .plans import WITHDRAW_DAYS

    if account.refund_asked_at or not account.subscription_id:
        return None
    rows = [row for row in charges(account.organization, None) if row.get("paid_at")]
    if not rows or any(row["state"] != "paid" for row in rows):
        return None
    until = min(row["paid_at"] for row in rows) + timedelta(days=WITHDRAW_DAYS)
    if (now or timezone.now()) >= until:
        return None
    return {"until": until, "value": sum((row["value"] or 0 for row in rows), Decimal("0")), "rows": rows}


def compare(account: BillingAccount) -> dict:
    """What the hub believes against what the Asaas has, for the administrator. Reads only."""
    from . import asaas, plans
    from .services import monthly_value

    if not account.subscription_id:
        return {"ok": True, "rows": [], "text": "Sem assinatura no Asaas."}
    theirs = asaas.subscription(account.subscription_id)
    expected = monthly_value(account)
    value = Decimal(str(theirs.get("value") or 0)).quantize(Decimal("0.01"))
    live = theirs.get("status") == "ACTIVE" and not theirs.get("deleted")
    here = account.status == BillingAccount.ACTIVE
    rows = [
        {"name": "Situação", "here": account.get_status_display(), "there": "Ativa" if live else "Encerrada", "ok": live == here},
        {"name": "Próxima cobrança", "here": plans.brl(expected), "there": plans.brl(value), "ok": not (live and here) or value == expected},
    ]
    return {"ok": all(row["ok"] for row in rows), "rows": rows, "expected": expected, "fix": live and here and value != expected}
