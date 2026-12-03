from __future__ import annotations
import hashlib, hmac, json, logging, os, re, secrets, urllib.parse
from decimal import Decimal
from fastapi import HTTPException, Request
from backend.commercial import (
    PLANS as USD_PLANS, CREDIT_PACKS as USD_CREDIT_PACKS,
    payment_quote as usd_payment_quote, get_usd_kes_rate,
    billing_providers_ready, paystack_ready, cyzora_ready,
    initialize_paystack_checkout, verify_paystack_transaction,
    initialize_cyzora_checkout,
)

SECURITY_LOGGER = logging.getLogger("mcas.security")

def run_checkout(payload, user, db_fn, now_fn, audit_fn):
    catalog = USD_PLANS if payload.item_type == "subscription" else USD_CREDIT_PACKS
    product = catalog.get(payload.item_code)
    if not product:
        raise HTTPException(422, "Choose a valid paid subscription or credit pack.")
    if not billing_providers_ready():
        raise HTTPException(503, "MCAS billing is not enabled yet. Configure Paystack or Cyzora keys on the server.")
    public_url = os.getenv("MCAS_PUBLIC_URL", "").strip().rstrip("/")
    if not public_url.startswith("https://"):
        raise HTTPException(503, "Secure public HTTPS MCAS_PUBLIC_URL is required.")
    chosen = payload.gateway or ("paystack" if payload.payment_method == "card" else "cyzora")
    if chosen == "cyzora" and not cyzora_ready():
        raise HTTPException(503, "Cyzora M-Pesa gateway is not configured on the server.")
    if chosen == "paystack" and not paystack_ready():
        raise HTTPException(503, "Paystack gateway is not configured on the server.")
    if payload.payment_method == "card" and chosen != "paystack":
        raise HTTPException(422, "Card payments are processed via Paystack.")
    if payload.payment_method == "mpesa" and chosen != "cyzora":
        raise HTTPException(422, "M-Pesa STK Push payments are processed via Cyzora.")
    if payload.payment_method == "card" and os.getenv("MCAS_CARD_ENABLED", "true").strip().lower() not in {"1", "true", "yes"}:
        raise HTTPException(503, "Paystack card checkout is currently disabled.")
    if payload.payment_method == "mpesa":
        if not payload.phone_number or not re.fullmatch(r"\+?\d{9,15}", payload.phone_number.strip()):
            raise HTTPException(422, "Enter a valid Kenyan M-Pesa phone number (e.g. +254712345678).")
    try:
        # Card transactions stay in USD and do not use the M-Pesa FX conversion.
        rate = get_usd_kes_rate() if payload.payment_method == "mpesa" else None
        quote = usd_payment_quote(int(product["amount_usd_cents"]), payload.payment_method, rate)
    except ValueError as exc:
        raise HTTPException(503 if payload.payment_method == "mpesa" else 422, str(exc))
    tx_ref = "MCAS-" + secrets.token_hex(18)
    order_id, stamp = secrets.token_urlsafe(18), now_fn()
    with db_fn() as c:
        c.execute(
            """INSERT INTO billing_orders
            (id,user_id,tx_ref,item_type,item_code,amount_kes,currency,status,created_at,updated_at,
             amount_usd_cents,provider_amount,provider_currency,payment_method,exchange_rate,phone_number)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (order_id, user["id"], tx_ref, payload.item_type, payload.item_code,
             int(quote["amount_kes"]), quote["provider_currency"], "pending", stamp, stamp,
             int(quote["base_amount_usd_cents"]), str(quote["provider_amount"]),
             quote["provider_currency"], payload.payment_method, quote["exchange_rate"],
             payload.phone_number.strip() if payload.phone_number else None),
        )
    try:
        if chosen == "cyzora":
            res = initialize_cyzora_checkout(
                tx_ref=tx_ref, amount=str(quote["provider_amount"]),
                currency=quote["provider_currency"], phone_number=payload.phone_number.strip(), order_id=order_id,
            )
        else:
            res = initialize_paystack_checkout(
                tx_ref=tx_ref, amount=str(quote["provider_amount"]), currency=quote["provider_currency"],
                payment_method=payload.payment_method, email=user["email"], customer_id=user["id"],
                item_type=payload.item_type, item_code=payload.item_code,
                phone_number=payload.phone_number.strip() if payload.phone_number else None,
                order_id=order_id, redirect_url=public_url + "/?payment_return=" + urllib.parse.quote(order_id),
            )
    except Exception as exc:
        with db_fn() as c:
            c.execute("UPDATE billing_orders SET status='failed',updated_at=? WHERE id=? AND status='pending'", (now_fn(), order_id))
        raise HTTPException(502, str(exc) or "Payment checkout could not be initialized.")
    with db_fn() as c:
        c.execute("UPDATE billing_orders SET checkout_url=?,updated_at=? WHERE id=?", (res.get("checkout_url"), now_fn(), order_id))
        audit_fn(c, user["id"], "billing.checkout_created", {"order_id": order_id, "gateway": chosen, "item_type": payload.item_type, "item_code": payload.item_code})
    return {
        "order_id": order_id, "tx_ref": tx_ref, "gateway": chosen, "mode": res.get("mode", "redirect"),
        "checkout_url": res.get("checkout_url"), "amount_usd": quote["base_amount_usd"],
        "provider_amount": quote["provider_amount"], "provider_currency": quote["provider_currency"],
        "payment_method": payload.payment_method, "exchange_rate": quote["exchange_rate"],
        "message": res.get("message") or "Checkout created. Access activates after verified payment confirmation.",
    }

async def handle_paystack_webhook(request: Request, db_fn, now_fn, grant_fn):
    secret = os.getenv("PAYSTACK_SECRET_KEY", "").strip()
    if not secret:
        raise HTTPException(503, "Paystack webhook secret is not configured.")
    raw_body = await request.body()
    sig = request.headers.get("x-paystack-signature", "").strip()
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha512).hexdigest()
    if not sig or not hmac.compare_digest(sig.lower(), expected.lower()):
        raise HTTPException(401, "Invalid Paystack webhook signature.")
    try:
        payload = json.loads(raw_body)
    except Exception:
        raise HTTPException(400, "Invalid webhook payload.")
    if not isinstance(payload, dict) or payload.get("event") != "charge.success":
        return {"status": "ignored"}
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    ref = str(data.get("reference") or "").strip()
    if not ref or len(ref) > 120:
        return {"status": "ignored"}
    event_key = ("paystack:" + ref)[:200]
    with db_fn() as c:
        if c.execute("SELECT 1 FROM billing_webhook_events WHERE event_key=?", (event_key,)).fetchone():
            return {"status": "duplicate"}
        order = c.execute("SELECT * FROM billing_orders WHERE tx_ref=?", (ref,)).fetchone()
    if not order:
        return {"status": "ignored"}
    if order["status"] == "paid":
        return {"status": "duplicate"}
    try:
        verified = verify_paystack_transaction(ref)
        exp_cur = str(order["provider_currency"] or order["currency"] or "KES").upper()
        exp_sub = int((Decimal(str(order["provider_amount"])) * Decimal(100)).quantize(Decimal("1")))
        if (str(verified.get("status", "")).lower() != "success"
                or str(verified.get("reference", "")) != order["tx_ref"]
                or str(verified.get("currency", "")).upper() != exp_cur
                or int(verified.get("amount") or 0) != exp_sub):
            raise ValueError("Paystack verification mismatch.")
        grant_fn(order["id"], "paystack:" + str(verified.get("id") or ref))
    except Exception:
        SECURITY_LOGGER.exception("Paystack webhook verification failed")
        raise HTTPException(400, "Payment could not be verified.")
    with db_fn() as c:
        c.execute("INSERT OR IGNORE INTO billing_webhook_events(event_key,received_at,outcome) VALUES(?,?,?)", (event_key, now_fn(), "fulfilled"))
    return {"status": "fulfilled"}

async def handle_cyzora_webhook(request: Request, db_fn, now_fn, grant_fn):
    secret = os.getenv("CYZORA_WEBHOOK_SECRET", "").strip()
    if not secret:
        raise HTTPException(503, "Cyzora webhook secret is not configured.")
    raw_body = await request.body()
    sig = (request.headers.get("x-cyzora-signature") or request.headers.get("x-webhook-signature") or "").strip()
    if sig.startswith("sha256="):
        sig = sig[7:]
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    if not sig or not hmac.compare_digest(sig.lower(), expected.lower()):
        raise HTTPException(401, "Invalid Cyzora webhook signature.")
    try:
        payload = json.loads(raw_body)
    except Exception:
        raise HTTPException(400, "Invalid webhook payload.")
    if not isinstance(payload, dict):
        return {"status": "ignored"}
    ev = str(payload.get("event") or payload.get("type") or "").lower()
    if ev not in {"charge.succeeded", "charge.success", "payment.succeeded"}:
        return {"status": "ignored"}
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    tx_ref = str(data.get("account_ref") or data.get("reference") or "").strip()
    if not tx_ref or len(tx_ref) > 120:
        return {"status": "ignored"}
    event_key = ("cyzora:" + tx_ref)[:200]
    with db_fn() as c:
        if c.execute("SELECT 1 FROM billing_webhook_events WHERE event_key=?", (event_key,)).fetchone():
            return {"status": "duplicate"}
        order = c.execute("SELECT * FROM billing_orders WHERE tx_ref=?", (tx_ref,)).fetchone()
    if not order:
        return {"status": "ignored"}
    if order["status"] == "paid":
        return {"status": "duplicate"}
    try:
        exp_cents = int((Decimal(str(order["provider_amount"])) * Decimal(100)).quantize(Decimal("1")))
        if str(data.get("currency") or "KES").upper() != "KES" or int(data.get("amount") or 0) != exp_cents:
            raise ValueError("Cyzora amount/currency mismatch.")
        grant_fn(order["id"], "cyzora:" + str(data.get("mpesa_receipt") or data.get("id") or tx_ref))
    except Exception:
        SECURITY_LOGGER.exception("Cyzora webhook verification failed")
        raise HTTPException(400, "Cyzora payment could not be verified.")
    with db_fn() as c:
        c.execute("INSERT OR IGNORE INTO billing_webhook_events(event_key,received_at,outcome) VALUES(?,?,?)", (event_key, now_fn(), "fulfilled"))
    return {"status": "fulfilled"}
