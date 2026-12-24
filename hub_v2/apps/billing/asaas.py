"""Asaas API (N-124): the few calls the hub makes. The key lives only in the environment."""
from __future__ import annotations

import logging
from decimal import Decimal

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

PRODUCTION = "https://api.asaas.com/v3"
SANDBOX = "https://api-sandbox.asaas.com/v3"
TIMEOUT = 15


class AsaasError(Exception):
    """The Asaas refused or could not be reached; the message is safe to show (no key, no payload)."""


def configured() -> bool:
    return bool(settings.ASAAS_API_KEY)


def _base() -> str:
    return SANDBOX if settings.ASAAS_SANDBOX else PRODUCTION


def _call(method: str, path: str, body: dict | None = None) -> dict:
    if not configured():
        raise AsaasError("A cobrança ainda não está configurada.")
    headers = {"access_token": settings.ASAAS_API_KEY, "Content-Type": "application/json", "User-Agent": "IkaHub"}
    try:
        response = requests.request(method, f"{_base()}{path}", json=body, headers=headers, timeout=TIMEOUT)
    except requests.RequestException as exc:
        logger.warning("Asaas %s %s unreachable: %s", method, path, type(exc).__name__)
        raise AsaasError("O Asaas não respondeu. Tente de novo em instantes.") from exc
    if response.status_code >= 400:
        try:
            errors = [e.get("description", "") for e in response.json().get("errors", [])]
        except ValueError:
            errors = []
        logger.warning("Asaas %s %s refused (%s): %s", method, path, response.status_code, "; ".join(errors)[:300])
        raise AsaasError(errors[0] if errors else f"O Asaas recusou o pedido ({response.status_code}).")
    try:
        return response.json() if response.content else {}
    except ValueError:
        return {}


def create_payment_link(*, organization, limit: int, value: Decimal, success_url: str, addons: str = "") -> tuple[str, str]:
    """A recurring monthly link for this organization's plan. Returns (id, url)."""
    data = _call("POST", "/paymentLinks", {
        "name": f"IkaHub — até {limit} subcontas",
        "description": f"Assinatura mensal do IkaHub para {organization.name}: até {limit} subcontas ativas{addons}.",
        "billingType": "UNDEFINED",
        "chargeType": "RECURRENT",
        "subscriptionCycle": "MONTHLY",
        "value": float(value),
        "dueDateLimitDays": 3,
        "notificationEnabled": True,
        "externalReference": str(organization.pk),
        "callback": {"successUrl": success_url, "autoRedirect": True},
    })
    return str(data.get("id") or ""), str(data.get("url") or "")


def delete_payment_link(link_id: str) -> None:
    if link_id:
        _call("DELETE", f"/paymentLinks/{link_id}")


def subscription(subscription_id: str) -> dict:
    return _call("GET", f"/subscriptions/{subscription_id}")


def update_subscription_value(subscription_id: str, value: Decimal, description: str) -> None:
    _call("POST", f"/subscriptions/{subscription_id}", {
        "value": float(value), "description": description, "updatePendingPayments": True,
    })


def create_charge(*, customer_id: str, value: Decimal, description: str, reference: str) -> tuple[str, str]:
    """A one-off charge the customer pays on the Asaas page (card, boleto or Pix). Returns (id, invoice url)."""
    from datetime import date, timedelta

    data = _call("POST", "/payments", {
        "customer": customer_id, "billingType": "UNDEFINED", "value": float(value),
        "dueDate": (date.today() + timedelta(days=2)).isoformat(), "description": description,
        "externalReference": reference,
    })
    return str(data.get("id") or ""), str(data.get("invoiceUrl") or "")


def delete_charge(payment_id: str) -> None:
    if payment_id:
        _call("DELETE", f"/payments/{payment_id}")


def refund(payment_id: str, billing_type: str, description: str) -> str:
    """The whole value back to whoever paid. Card and Pix go straight back; for a boleto the Asaas answers with the page
    where the payer says the bank account ('' for the others)."""
    if billing_type == "BOLETO":
        return str(_call("POST", f"/payments/{payment_id}/bankSlip/refund", {}).get("requestUrl") or "")
    _call("POST", f"/payments/{payment_id}/refund", {"description": description})
    return ""


def cancel_subscription(subscription_id: str) -> None:
    _call("DELETE", f"/subscriptions/{subscription_id}")


def create_webhook(*, url: str, token: str, email: str) -> str:
    data = _call("POST", "/webhooks", {
        "name": "IkaHub", "url": url, "email": email, "enabled": True, "interrupted": False,
        "apiVersion": 3, "authToken": token, "sendType": "SEQUENTIALLY",
        "events": [
            "PAYMENT_CREDIT_CARD_CAPTURE_REFUSED", "PAYMENT_REPROVED_BY_RISK_ANALYSIS",
            "PAYMENT_CREATED", "PAYMENT_CONFIRMED", "PAYMENT_RECEIVED", "PAYMENT_OVERDUE", "PAYMENT_REFUNDED", "PAYMENT_REFUND_DENIED",
            "PAYMENT_DELETED", "PAYMENT_CHARGEBACK_REQUESTED", "SUBSCRIPTION_CREATED", "SUBSCRIPTION_UPDATED", "SUBSCRIPTION_INACTIVATED",
            "SUBSCRIPTION_DELETED",
        ],
    })
    return str(data.get("id") or "")
