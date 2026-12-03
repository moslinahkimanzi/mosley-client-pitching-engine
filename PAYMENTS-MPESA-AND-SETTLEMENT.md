# MCAS payments, M-Pesa and settlement

## Payment-provider responsibilities

MCAS uses two providers with separate payment-method responsibilities:

- Paystack: hosted card checkout charged in USD. The application creates the transaction server-side and does not grant credits or activate access based on the browser redirect.
- Cyzora: the existing Kenyan M-Pesa STK Push flow charged in KES. This route remains separate from card processing.

Paystack mobile-money checkout is not exposed in this release. The customer-facing M-Pesa option uses Cyzora.

## Currency and pricing

- Subscription plans and prepaid credit packs are priced in USD in the server-side catalogue.
- Paystack card checkout uses the USD catalogue price and does not require the M-Pesa FX rate.
- Cyzora M-Pesa checkout converts the USD catalogue price to KES using MCAS_USD_KES_RATE and MCAS_USD_KES_RATE_DATE.
- M-Pesa checkout uses the configured MCAS_USD_KES_RATE. The current implementation retains its existing fallback rate if the variable is unset; operators should set and maintain a current rate and matching MCAS_USD_KES_RATE_DATE in Render. A missing explicit rate does not block USD card checkout.
- The server calculates amounts from the catalogue. The browser sends only a product code and payment-method choice; it cannot set the amount.
- New orders retain the original USD catalogue amount, provider amount, provider currency, payment method and exchange-rate metadata separately.

## Required Render environment

Set secrets only in Render's environment or another server-side secret manager:

- MCAS_BILLING_ENABLED=true after merchant approval and end-to-end tests.
- MCAS_PUBLIC_URL=https://YOUR_PUBLIC_HOST.
- PAYSTACK_SECRET_KEY using the live secret key for live card processing.
- MCAS_CARD_ENABLED=true to allow Paystack card checkout.
- CYZORA_SECRET_KEY and CYZORA_WEBHOOK_SECRET for the existing M-Pesa STK Push integration.
- CYZORA_API_BASE_URL only when the configured Cyzora account needs a non-default API base URL.
- MCAS_USD_KES_RATE and MCAS_USD_KES_RATE_DATE for M-Pesa conversion.

Never put live secrets in GitHub, source code, browser JavaScript, logs, screenshots or support messages. Never log provider authorization headers.

## Webhooks and payment verification

Configure these HTTPS webhook URLs in the relevant provider dashboards:

- Paystack: https://YOUR_PUBLIC_HOST/api/billing/paystack/webhook
- Cyzora: https://YOUR_PUBLIC_HOST/api/billing/cyzora/webhook

The Paystack handler validates the raw request body using the x-paystack-signature HMAC-SHA512 signature calculated with the server-side PAYSTACK_SECRET_KEY. It then verifies the transaction directly with Paystack and compares its success status, reference, exact currency and exact amount against the pending MCAS order.

The Cyzora handler retains its existing CYZORA_WEBHOOK_SECRET signature validation and correlates the callback with the pending order. Do not change or delete the working Cyzora merchant configuration when enabling Paystack cards.

A return URL, checkout redirect or screenshot is not proof of payment. Duplicate webhook delivery must not issue credits twice. Unknown references, invalid signatures, unsuccessful transactions, amount mismatches and currency mismatches must not grant credits or paid access.

## Subscription and credit behaviour

- Credit packs are one-time purchases. Credits are added only after verified payment.
- A paid plan gives its configured 30-day access period and monthly credit allowance only after verified payment.
- Automatic recurring charges are not enabled in this release. A subscriber must initiate a new payment to renew.
- Monthly allowance is consumed before purchased credits.
- MCAS must not collect or store card numbers, CVVs, OTPs or M-Pesa PINs.

## Production acceptance checks

Before publicly enabling card payments:

1. Confirm the Paystack live account and card channel are approved for this merchant.
2. Confirm Render has MCAS_BILLING_ENABLED, MCAS_PUBLIC_URL, PAYSTACK_SECRET_KEY and MCAS_CARD_ENABLED set correctly. Do not paste the secret into GitHub or chat.
3. Confirm the Paystack dashboard webhook points to /api/billing/paystack/webhook on the live HTTPS host.
4. Complete a low-value card payment in the actual live environment.
5. Confirm Paystack reports a successful USD transaction and MCAS records the same reference, amount and currency.
6. Confirm exactly the expected number of credits is added to the purchaser's account once.
7. Confirm duplicate webhook delivery does not add credits again.
8. Test a failed or cancelled payment, invalid signature, unknown reference, amount mismatch and currency mismatch. None may issue credits.
9. Separately test Cyzora M-Pesa STK Push and confirm it still works and grants value only after verified confirmation.
10. Reconcile the provider transaction, fees, refunds and payout against the MCAS order and credit ledger.

USD customer pricing does not guarantee a USD bank settlement. Confirm settlement currency, payout timing, fees, refund handling and chargeback procedures in the provider account.
