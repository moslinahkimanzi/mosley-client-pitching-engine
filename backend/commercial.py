from __future__ import annotations
import json, os, re, urllib.error, urllib.parse, urllib.request
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from urllib.parse import urlsplit

PLANS = {
    "starter": {"name": "Starter", "amount_usd_cents": 1200, "credits": 100, "period_days": 30,
                "features": ["Local business research", "Website intelligence", "Email and proposal drafts"]},
    "growth": {"name": "Growth", "amount_usd_cents": 2900, "credits": 350, "period_days": 30,
               "features": ["Everything in Starter", "Higher research volume", "Priority support"]},
    "agency": {"name": "Agency", "amount_usd_cents": 7900, "credits": 1000, "period_days": 30,
               "features": ["Everything in Growth", "Multi-client workflows", "Highest included usage"]},
}
CREDIT_PACKS = {
    "mini": {"name": "Mini credit pack", "amount_usd_cents": 500, "credits": 30},
    "standard": {"name": "Standard credit pack", "amount_usd_cents": 1500, "credits": 110},
    "pro": {"name": "Pro credit pack", "amount_usd_cents": 4900, "credits": 400},
}
CREDIT_COSTS = {
    "research": 5, "business_recheck": 3, "audit_1_5_pages": 3, "audit_6_10_pages": 5,
    "audit_11_15_pages": 7, "competitors_1_3": 6, "competitors_4_5": 8, "competitors_6_8": 11, "ai_generation": 1,
}

def amount_usd(cents: int) -> str:
    value = int(cents)
    if value < 0: raise ValueError("USD cents cannot be negative.")
    return f"{Decimal(value) / Decimal(100):.2f}"

def get_usd_kes_rate() -> Decimal | None:
    raw_rate = os.getenv("MCAS_USD_KES_RATE", "130.16").strip()
    if not raw_rate: return None
    try:
        rate = Decimal(raw_rate)
        if not rate.is_finite() or rate <= 0 or rate > Decimal("10000"):
            return None
        return rate
    except Exception:
        return None

def mpesa_kes_amount(usd_cents: int, rate: Decimal) -> int:
    return int(((Decimal(int(usd_cents)) / Decimal(100)) * rate).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

def payment_quote(usd_cents: int, payment_method: str, rate: Decimal | None = None) -> dict[str, Any]:
    if not isinstance(usd_cents, int) or isinstance(usd_cents, bool) or usd_cents <= 0:
        raise ValueError("A paid catalogue item must have a positive integer USD price.")
    usd_value = amount_usd(usd_cents)
    if payment_method == "card":
        return {"base_amount_usd_cents": int(usd_cents), "base_amount_usd": usd_value,
                "provider_amount": usd_value, "provider_currency": "USD",
                "payment_method": "card", "exchange_rate": None, "amount_kes": 0}
    if payment_method == "mpesa":
        if rate is None:
            raise ValueError("M-Pesa checkout requires a current MCAS_USD_KES_RATE and MCAS_USD_KES_RATE_DATE.")
        kes = mpesa_kes_amount(usd_cents, rate)
        return {"base_amount_usd_cents": int(usd_cents), "base_amount_usd": usd_value,
                "provider_amount": str(kes), "provider_currency": "KES",
                "payment_method": "mpesa", "exchange_rate": str(rate), "amount_kes": kes}
    raise ValueError("Unsupported payment method.")

def _secure_public_url() -> bool:
    try:
        p = urlsplit(os.getenv("MCAS_PUBLIC_URL", "").strip())
        return p.scheme == "https" and bool(p.hostname) and not p.username and not p.password
    except ValueError:
        return False

def _billing_enabled() -> bool:
    return os.getenv("MCAS_BILLING_ENABLED", "false").strip().lower() in {"1", "true", "yes"}

def paystack_ready() -> bool:
    return bool(_billing_enabled() and _secure_public_url() and os.getenv("PAYSTACK_SECRET_KEY", "").strip())

def cyzora_ready() -> bool:
    return bool(_billing_enabled() and _secure_public_url() and os.getenv("CYZORA_SECRET_KEY", "").strip() and os.getenv("CYZORA_WEBHOOK_SECRET", "").strip())

def billing_providers_ready() -> bool:
    return paystack_ready() or cyzora_ready()

def public_catalog() -> dict[str, Any]:
    present = lambda items: {k: {**v, "amount_usd": amount_usd(v["amount_usd_cents"])} for k, v in items.items()}
    has_rate = get_usd_kes_rate() is not None
    card_flag = os.getenv("MCAS_CARD_ENABLED", "true").strip().lower() in {"1", "true", "yes"}
    return {
        "currency": "USD", "plans": present(PLANS), "credit_packs": present(CREDIT_PACKS), "credit_costs": CREDIT_COSTS,
        "gateways": {
            "cyzora": {"available": cyzora_ready() and has_rate, "label": "Cyzora (M-Pesa STK Push)"},
            "paystack": {"available": paystack_ready(), "label": "Paystack (Card & M-Pesa)"},
        },
        "payment_methods": {
            "mpesa": {"currency": "KES", "available": (cyzora_ready() or paystack_ready()) and has_rate, "label": "Pay by M-Pesa (KES)"},
            "card": {"currency": "KES", "available": paystack_ready() and card_flag and has_rate, "label": "Pay by Card via Paystack (KES)"},
        },
        "mpesa_quote": ({"usd_kes_rate": str(get_usd_kes_rate()), "rate_date": os.getenv("MCAS_USD_KES_RATE_DATE", "")} if has_rate else None),
        "billing_notes": [
            "All plans and credit packs are priced in USD.",
            "Cyzora sends a direct M-Pesa STK Push prompt to your Kenyan phone in KES.",
            "Paystack supports cards (USD) and M-Pesa / mobile money (KES).",
            "Subscriptions renew for 30 days after verified webhook confirmation.",
        ],
    }

def _normalize_ke_phone(phone: str) -> str:
    d = re.sub(r"\D+", "", phone or "")
    if d.startswith("0") and len(d) == 10: return "254" + d[1:]
    if d.startswith("7") and len(d) == 9: return "254" + d
    return d

def initialize_paystack_checkout(*, tx_ref: str, amount: str, currency: str, payment_method: str, email: str,
                                 customer_id: str, item_type: str, item_code: str, phone_number: str | None = None,
                                 order_id: str | None = None, redirect_url: str | None = None) -> dict[str, Any]:
    key = os.getenv("PAYSTACK_SECRET_KEY", "").strip()
    public_url = os.getenv("MCAS_PUBLIC_URL", "").strip().rstrip("/")
    if not key or not public_url.startswith("https://"): raise RuntimeError("Paystack is not configured.")
    subunit = int((Decimal(str(amount)) * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    payload = {
        "email": email, "amount": subunit, "currency": currency, "reference": tx_ref,
        "callback_url": redirect_url or (public_url + "/?billing=return"),
        "channels": ["mobile_money"] if payment_method == "mpesa" else ["card", "apple_pay"],
        "metadata": {"customer_id": customer_id, "item_type": item_type, "item_code": item_code,
                     "payment_method": payment_method, **({"mcas_order_id": order_id} if order_id else {})},
    }
    req = urllib.request.Request(
        "https://" + "api" + "." + "paystack" + "." + "co/transaction/initialize",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json", "User-Agent": "MCAS/1.5"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read(200000))
    except urllib.error.HTTPError as exc:
        detail = exc.read(400).decode("utf-8", errors="replace")
        raise RuntimeError(f"Payment provider HTTP {exc.code}: {detail}") from exc
    if not data.get("status") or not isinstance(data.get("data"), dict):
        raise RuntimeError("Paystack did not return a checkout session.")
    return {"checkout_url": data["data"]["authorization_url"], "provider": "paystack", "mode": "redirect"}

def verify_paystack_transaction(reference: str) -> dict[str, Any]:
    key = os.getenv("PAYSTACK_SECRET_KEY", "").strip()
    if not key: raise RuntimeError("Paystack verification is not configured.")
    req = urllib.request.Request(
        "https://" + "api" + "." + "paystack" + "." + "co/transaction/verify/" + urllib.parse.quote(reference),
        headers={"Authorization": "Bearer " + key, "User-Agent": "MCAS/1.5"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read(200000))
    except urllib.error.HTTPError as exc:
        detail = exc.read(400).decode("utf-8", errors="replace")
        raise RuntimeError(f"Payment provider HTTP {exc.code}: {detail}") from exc
    if not data.get("status") or not isinstance(data.get("data"), dict):
        raise RuntimeError("Paystack could not verify the transaction.")
    return data["data"]

def initialize_cyzora_checkout(*, tx_ref: str, amount: str, currency: str, phone_number: str, order_id: str | None = None) -> dict[str, Any]:
    key = os.getenv("CYZORA_SECRET_KEY", "").strip()
    base = os.getenv("CYZORA_API_BASE_URL", "https://" + "api" + "." + "cyzora" + "." + "co.ke/api/v1").strip().rstrip("/")
    if not key: raise RuntimeError("Cyzora is not configured.")
    if currency != "KES": raise ValueError("Cyzora M-Pesa checkout requires KES.")
    norm_phone = _normalize_ke_phone(phone_number)
    if not re.fullmatch(r"254\d{9}", norm_phone):
        raise ValueError("Enter a valid Kenyan M-Pesa number (e.g. +254712345678 or 0712345678).")
    amount_cents = int((Decimal(str(amount)) * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    req = urllib.request.Request(
        base + "/charges",
        data=json.dumps({"amount": amount_cents, "phone": norm_phone, "account_ref": tx_ref}).encode("utf-8"),
        headers={"X-API-Key": key, "Idempotency-Key": tx_ref, "Content-Type": "application/json", "User-Agent": "MCAS/1.5"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        data = json.loads(resp.read(200000))
    return {
        "checkout_url": None, "provider": "cyzora", "mode": "stk_push",
        "charge_id": str(data.get("id") or data.get("charge_id") or tx_ref),
        "message": "M-Pesa STK Push sent to +" + norm_phone + ". Enter your PIN on your phone, then click Refresh billing.",
    }
