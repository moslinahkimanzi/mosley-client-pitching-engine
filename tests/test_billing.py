import os
import tempfile
from pathlib import Path
import unittest
import json
import uuid
import hashlib
import hmac
from unittest.mock import patch
from datetime import datetime, timezone
from decimal import Decimal

from fastapi.testclient import TestClient
from backend.commercial import payment_quote, public_catalog
import backend.billing_routes as billing_routes

import backend.app as mcas


class BillingTest(unittest.TestCase):
    def setUp(self):
        self.original_db_path = mcas.DB_PATH
        self.test_db_dir = tempfile.TemporaryDirectory(prefix="mcas-billing-test-")
        mcas.DB_PATH = Path(self.test_db_dir.name) / "mcas-test.db"
        mcas.init_db()

    def tearDown(self):
        mcas.DB_PATH = self.original_db_path
        self.test_db_dir.cleanup()

    def _client(self):
        client = TestClient(mcas.app)
        csrf = client.get("/api/auth/csrf").json()["csrf_token"]
        email = "billing-test-" + uuid.uuid4().hex + "@example.test"
        response = client.post(
            "/api/auth/register",
            json={"email": email, "password": "UniqueStrongPassphrase!2026"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(response.status_code, 201, response.text)
        return client, client.get("/api/auth/csrf").json()["csrf_token"]

    def test_new_account_has_free_credits_and_catalogue(self):
        client, _ = self._client()
        response = client.get("/api/billing/status")
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["plan"], "free")
        self.assertEqual(data["monthly_credits"], 20)
        self.assertEqual(data["purchased_credits"], 0)
        self.assertIn("growth", data["plans"])
        self.assertIn("standard", data["credit_packs"])
        self.assertFalse(data["billing_enabled"])

    def test_checkout_is_disabled_without_public_provider_configuration(self):
        client, csrf = self._client()
        env = {
            "MCAS_PUBLIC_URL": "", "PAYSTACK_SECRET_KEY": "",
            "CYZORA_SECRET_KEY": "", "CYZORA_WEBHOOK_SECRET": "",
            "MCAS_BILLING_ENABLED": "true",
        }
        with patch.dict(os.environ, env):
            response = client.post(
                "/api/billing/checkout",
                json={"item_type": "subscription", "item_code": "starter",
                      "payment_method": "card", "gateway": "paystack"},
                headers={"X-CSRF-Token": csrf},
            )
        self.assertEqual(response.status_code, 503, response.text)

    def test_checkout_rejects_client_selected_amount_and_unknown_sku(self):
        client, csrf = self._client()
        response = client.post(
            "/api/billing/checkout",
            json={"item_type": "subscription", "item_code": "999999", "amount": 1},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(response.status_code, 422)

    def test_credit_debit_is_atomic_and_uses_monthly_before_purchased(self):
        client, _ = self._client()
        user_id = client.get("/api/auth/me").json()["id"]
        client.get("/api/billing/status")
        with mcas.db() as connection:
            connection.execute(
                "UPDATE billing_accounts SET monthly_credits=3,purchased_credits=10 WHERE user_id=?",
                (user_id,),
            )
        mcas.debit_credits(user_id, 5, "test_usage")
        with mcas.db() as connection:
            row = connection.execute("SELECT monthly_credits,purchased_credits FROM billing_accounts WHERE user_id=?",
                                     (user_id,)).fetchone()
        self.assertEqual((row["monthly_credits"], row["purchased_credits"]), (0, 8))
        with self.assertRaises(Exception):
            mcas.debit_credits(user_id, 20, "overdraw_test")
        with mcas.db() as connection:
            row = connection.execute("SELECT monthly_credits,purchased_credits FROM billing_accounts WHERE user_id=?",
                                     (user_id,)).fetchone()
        self.assertEqual((row["monthly_credits"], row["purchased_credits"]), (0, 8))

    def test_verified_credit_pack_order_grants_once(self):
        client, _ = self._client()
        user_id = client.get("/api/auth/me").json()["id"]
        order_id = uuid.uuid4().hex
        tx_ref = "MCAS-TEST-" + uuid.uuid4().hex
        with mcas.db() as connection:
            connection.execute(
                """INSERT INTO billing_orders(id,user_id,tx_ref,item_type,item_code,amount_kes,currency,status,created_at,updated_at)
                   VALUES(?,?,?,'credits','small',1500,'KES','pending',?,?)""",
                (order_id, user_id, tx_ref, mcas.now(), mcas.now()),
            )
        self.assertTrue(mcas.grant_verified_order(order_id, "test-provider-transaction-1"))
        self.assertFalse(mcas.grant_verified_order(order_id, "test-provider-transaction-1"))
        with mcas.db() as connection:
            account = connection.execute("SELECT purchased_credits FROM billing_accounts WHERE user_id=?",
                                         (user_id,)).fetchone()
        self.assertEqual(account["purchased_credits"], 100)

    def test_paid_subscription_grants_allowance_and_expiry_downgrades(self):
        client, _ = self._client()
        user_id = client.get("/api/auth/me").json()["id"]
        order_id = uuid.uuid4().hex
        tx_ref = "MCAS-PLAN-" + uuid.uuid4().hex
        with mcas.db() as connection:
            connection.execute(
                """INSERT INTO billing_orders(id,user_id,tx_ref,item_type,item_code,amount_kes,currency,status,created_at,updated_at)
                   VALUES(?,?,?,'subscription','starter',2500,'KES','pending',?,?)""",
                (order_id, user_id, tx_ref, mcas.now(), mcas.now()),
            )
        self.assertTrue(mcas.grant_verified_order(order_id, "test-plan-transaction"))
        with mcas.db() as connection:
            connection.execute("UPDATE billing_accounts SET period_end='2000-01-01T00:00:00+00:00' WHERE user_id=?", (user_id,))
        status = client.get("/api/billing/status").json()
        self.assertEqual(status["plan"], "free")
        self.assertEqual(status["monthly_credits"], 20)

    def test_paystack_webhook_amount_mismatch_does_not_grant_credits(self):
        client, _ = self._client()
        user_id = client.get("/api/auth/me").json()["id"]
        client.get("/api/billing/status")
        order_id, tx_ref = uuid.uuid4().hex, "MCAS-" + uuid.uuid4().hex
        with mcas.db() as connection:
            connection.execute(
                """INSERT INTO billing_orders
                   (id,user_id,tx_ref,item_type,item_code,amount_kes,currency,status,created_at,updated_at,
                    amount_usd_cents,provider_amount,provider_currency,payment_method)
                   VALUES(?,?,?,'credits','mini',0,'USD','pending',?,?,500,'5.00','USD','card')""",
                (order_id,user_id,tx_ref,mcas.now(),mcas.now()),
            )
        secret = "paystack-test-secret"
        event = {"event":"charge.success","data":{"reference":tx_ref}}
        raw = json.dumps(event,separators=(",",":")).encode()
        signature = hmac.new(secret.encode(),raw,hashlib.sha512).hexdigest()
        verified = {"id":987655,"status":"success","reference":tx_ref,"currency":"USD","amount":600}
        with patch.dict(os.environ,{"PAYSTACK_SECRET_KEY":secret}), patch.object(
            billing_routes,"verify_paystack_transaction",return_value=verified
        ):
            response = client.post("/api/billing/paystack/webhook",content=raw,
                headers={"Content-Type":"application/json","x-paystack-signature":signature})
        self.assertEqual(response.status_code,400,response.text)
        with mcas.db() as connection:
            account=connection.execute("SELECT purchased_credits FROM billing_accounts WHERE user_id=?",(user_id,)).fetchone()
            order=connection.execute("SELECT status FROM billing_orders WHERE id=?",(order_id,)).fetchone()
        self.assertEqual(account["purchased_credits"],0)
        self.assertEqual(order["status"],"pending")

    def test_paystack_webhook_rejects_invalid_signature(self):
        client, _ = self._client()
        with patch.dict(os.environ,{"PAYSTACK_SECRET_KEY":"correct-secret"}):
            response=client.post(
                "/api/billing/paystack/webhook",
                json={"event":"charge.success","data":{"reference":"MCAS-unknown"}},
                headers={"x-paystack-signature":"incorrect-signature"},
            )
        self.assertEqual(response.status_code,401,response.text)

    def test_paystack_webhook_verifies_transaction_and_grants_credits_once(self):
        client, _ = self._client()
        user_id = client.get("/api/auth/me").json()["id"]
        order_id, tx_ref = uuid.uuid4().hex, "MCAS-" + uuid.uuid4().hex
        with mcas.db() as connection:
            connection.execute(
                """INSERT INTO billing_orders
                   (id,user_id,tx_ref,item_type,item_code,amount_kes,currency,status,created_at,updated_at,
                    amount_usd_cents,provider_amount,provider_currency,payment_method)
                   VALUES(?,?,?,'credits','mini',0,'USD','pending',?,?,500,'5.00','USD','card')""",
                (order_id,user_id,tx_ref,mcas.now(),mcas.now()),
            )
        secret = "paystack-test-secret"
        event = {"event":"charge.success","data":{"reference":tx_ref}}
        raw = json.dumps(event,separators=(",",":")).encode()
        signature = hmac.new(secret.encode(),raw,hashlib.sha512).hexdigest()
        verified = {"id":987654,"status":"success","reference":tx_ref,"currency":"USD","amount":500}
        with patch.dict(os.environ,{"PAYSTACK_SECRET_KEY":secret}), patch.object(
            billing_routes,"verify_paystack_transaction",return_value=verified
        ) as provider:
            headers={"Content-Type":"application/json","x-paystack-signature":signature}
            first=client.post("/api/billing/paystack/webhook",content=raw,headers=headers)
            second=client.post("/api/billing/paystack/webhook",content=raw,headers=headers)
        self.assertEqual(first.status_code,200,first.text)
        self.assertEqual(first.json()["status"],"fulfilled")
        self.assertEqual(second.status_code,200,second.text)
        self.assertEqual(provider.call_count,1)
        with mcas.db() as connection:
            account=connection.execute("SELECT purchased_credits FROM billing_accounts WHERE user_id=?",(user_id,)).fetchone()
            order=connection.execute("SELECT status FROM billing_orders WHERE id=?",(order_id,)).fetchone()
        self.assertEqual(account["purchased_credits"],30)
        self.assertEqual(order["status"],"paid")

    def test_usd_card_quote_stays_usd(self):
        quote = payment_quote(1200, "card")
        self.assertEqual(quote["provider_amount"], "12.00")
        self.assertEqual(quote["provider_currency"], "USD")
        self.assertIsNone(quote["exchange_rate"])

    def test_mpesa_quote_converts_usd_using_decimal_rounding(self):
        quote = payment_quote(1200, "mpesa", Decimal("130.25"))
        self.assertEqual(quote["provider_currency"], "KES")
        self.assertEqual(quote["provider_amount"], "1563")
        self.assertEqual(quote["amount_kes"], 1563)
        self.assertEqual(quote["exchange_rate"], "130.25")

    def test_mpesa_quote_rejects_missing_rate(self):
        with self.assertRaises(ValueError):
            payment_quote(1200, "mpesa", None)

    def test_paystack_card_credit_checkout_uses_usd_without_fx_rate(self):
        client, csrf = self._client()
        env = {
            "MCAS_BILLING_ENABLED":"true","PAYSTACK_SECRET_KEY":"sk_test_checkout",
            "MCAS_PUBLIC_URL":"https://mcas.example.test","MCAS_CARD_ENABLED":"true",
            "MCAS_USD_KES_RATE":"","MCAS_USD_KES_RATE_DATE":"",
        }
        with patch.dict(os.environ,env), patch.object(
            billing_routes,"initialize_paystack_checkout",
            return_value={"checkout_url":"https://checkout.paystack.test/session","provider":"paystack","mode":"redirect"},
        ) as initializer:
            response=client.post("/api/billing/checkout",
                json={"item_type":"credits","item_code":"mini","payment_method":"card","gateway":"paystack"},
                headers={"X-CSRF-Token":csrf})
        self.assertEqual(response.status_code,200,response.text)
        data=response.json()
        self.assertEqual(data["gateway"],"paystack")
        self.assertEqual(data["provider_amount"],"5.00")
        self.assertEqual(data["provider_currency"],"USD")
        self.assertEqual(data["payment_method"],"card")
        initializer.assert_called_once()
        self.assertEqual(initializer.call_args.kwargs["amount"],"5.00")
        self.assertEqual(initializer.call_args.kwargs["currency"],"USD")
        with mcas.db() as connection:
            order=connection.execute(
                "SELECT status,amount_usd_cents,provider_amount,provider_currency,payment_method FROM billing_orders WHERE id=?",
                (data["order_id"],),
            ).fetchone()
        self.assertEqual(order["status"],"pending")
        self.assertEqual(order["amount_usd_cents"],500)
        self.assertEqual(order["provider_amount"],"5.00")
        self.assertEqual(order["provider_currency"],"USD")
        self.assertEqual(order["payment_method"],"card")

    def test_billing_status_exposes_paystack_card_without_fx_rate(self):
        client, _ = self._client()
        env = {
            "MCAS_BILLING_ENABLED":"true","PAYSTACK_SECRET_KEY":"sk_test_checkout",
            "MCAS_PUBLIC_URL":"https://mcas.example.test","MCAS_CARD_ENABLED":"true",
            "MCAS_USD_KES_RATE":"","MCAS_USD_KES_RATE_DATE":"",
        }
        with patch.dict(os.environ,env):
            response=client.get("/api/billing/status")
        self.assertEqual(response.status_code,200,response.text)
        data=response.json()
        self.assertTrue(data["payment_methods"]["card"]["available"])
        self.assertEqual(data["payment_methods"]["card"]["currency"],"USD")
        self.assertTrue(data["gateways"]["paystack"]["available"])
        self.assertFalse(data["payment_methods"]["mpesa"]["available"])

    def test_paystack_gateway_is_hidden_when_card_feature_flag_is_disabled(self):
        client, _ = self._client()
        env = {
            "MCAS_BILLING_ENABLED":"true",
            "PAYSTACK_SECRET_KEY":"sk_test_checkout",
            "MCAS_PUBLIC_URL":"https://mcas.example.test",
            "MCAS_CARD_ENABLED":"false",
            "CYZORA_SECRET_KEY":"",
            "CYZORA_WEBHOOK_SECRET":"",
            "MCAS_USD_KES_RATE":"",
            "MCAS_USD_KES_RATE_DATE":"",
        }
        with patch.dict(os.environ,env):
            response=client.get("/api/billing/status")
        self.assertEqual(response.status_code,200,response.text)
        data=response.json()
        self.assertFalse(data["gateways"]["paystack"]["available"])
        self.assertFalse(data["payment_methods"]["card"]["available"])
        self.assertFalse(data["billing_enabled"])

    def test_credit_history_reports_ledger_deltas_and_usage_totals(self):
        client, _ = self._client()
        user_id = client.get("/api/auth/me").json()["id"]
        client.get("/api/billing/status")
        mcas.debit_credits(user_id, 4, "prospect_research", "lead-ref")
        with mcas.db() as connection:
            connection.execute(
                "UPDATE billing_accounts SET purchased_credits=12 WHERE user_id=?",
                (user_id,),
            )
            connection.execute(
                """INSERT INTO billing_credit_ledger
                   (id,user_id,delta_monthly,delta_purchased,reason,reference,created_at)
                   VALUES(?,?,0,12,'credits:mini','order-ref',?)""",
                (uuid.uuid4().hex,user_id,mcas.now()),
            )
        response = client.get("/api/billing/credit-history")
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["monthly_balance"], 16)
        self.assertEqual(data["purchased_balance"], 12)
        self.assertEqual(data["total_balance"], 28)
        self.assertEqual(data["monthly_used_this_period"], 4)
        self.assertEqual(data["purchased_used_this_period"], 0)
        self.assertEqual(data["total_used_this_period"], 4)
        self.assertEqual(data["total"], 3)
        reasons = {item["reason"] for item in data["items"]}
        self.assertIn("prospect_research", reasons)
        self.assertIn("credits:mini", reasons)

    def test_credit_history_is_tenant_scoped_and_paginated(self):
        first_client, _ = self._client()
        second_client, _ = self._client()
        first_user = first_client.get("/api/auth/me").json()["id"]
        second_user = second_client.get("/api/auth/me").json()["id"]
        first_client.get("/api/billing/status")
        second_client.get("/api/billing/status")
        mcas.debit_credits(first_user, 1, "private_first_user_activity", "private-ref")
        mcas.debit_credits(second_user, 2, "private_second_user_activity", "other-ref")
        response = first_client.get("/api/billing/credit-history?limit=1&offset=0")
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["total"], 2)
        self.assertEqual(len(data["items"]), 1)
        self.assertTrue(data["has_more"])
        self.assertNotIn("private_second_user_activity", {item["reason"] for item in data["items"]})
        next_page = first_client.get("/api/billing/credit-history?limit=1&offset=1")
        self.assertEqual(next_page.status_code, 200, next_page.text)
        self.assertEqual(len(next_page.json()["items"]), 1)
        self.assertFalse(next_page.json()["has_more"])

    def test_cyzora_mpesa_checkout_remains_kes_and_uses_cyzora_gateway(self):
        client, csrf = self._client()
        env = {
            "MCAS_BILLING_ENABLED":"true",
            "CYZORA_SECRET_KEY":"cyzora-test-secret",
            "CYZORA_WEBHOOK_SECRET":"cyzora-webhook-secret",
            "MCAS_PUBLIC_URL":"https://mcas.example.test",
            "MCAS_USD_KES_RATE":"130.00",
            "MCAS_USD_KES_RATE_DATE":"2026-12-03",
        }
        with patch.dict(os.environ, env), patch.object(
            billing_routes, "initialize_cyzora_checkout",
            return_value={"checkout_url":"https://checkout.cyzora.test/session","provider":"cyzora","mode":"stk_push"},
        ) as initializer:
            response = client.post(
                "/api/billing/checkout",
                json={
                    "item_type":"subscription","item_code":"starter",
                    "payment_method":"mpesa","gateway":"cyzora",
                    "phone_number":"+254712345678",
                },
                headers={"X-CSRF-Token":csrf},
            )
        self.assertEqual(response.status_code,200,response.text)
        data=response.json()
        self.assertEqual(data["gateway"],"cyzora")
        self.assertEqual(data["payment_method"],"mpesa")
        self.assertEqual(data["provider_currency"],"KES")
        self.assertEqual(data["provider_amount"],"1560")
        initializer.assert_called_once()
        self.assertEqual(initializer.call_args.kwargs["currency"],"KES")
        self.assertEqual(initializer.call_args.kwargs["amount"],"1560")
        self.assertEqual(initializer.call_args.kwargs["phone_number"],"+254712345678")

    def test_paystack_card_webhook_grants_subscription_after_exact_verification(self):
        client, _ = self._client()
        user_id=client.get("/api/auth/me").json()["id"]
        order_id,tx_ref=uuid.uuid4().hex,"MCAS-"+uuid.uuid4().hex
        with mcas.db() as connection:
            connection.execute(
                """INSERT INTO billing_orders
                   (id,user_id,tx_ref,item_type,item_code,amount_kes,currency,status,created_at,updated_at,
                    amount_usd_cents,provider_amount,provider_currency,payment_method)
                   VALUES(?,?,?,'subscription','starter',0,'USD','pending',?,?,1200,'12.00','USD','card')""",
                (order_id,user_id,tx_ref,mcas.now(),mcas.now()),
            )
        secret="paystack-test-secret"
        event={"event":"charge.success","data":{"reference":tx_ref}}
        raw=json.dumps(event,separators=(",",":")).encode()
        signature=hmac.new(secret.encode(),raw,hashlib.sha512).hexdigest()
        verified={"id":246810,"status":"success","reference":tx_ref,"currency":"USD","amount":1200}
        with patch.dict(os.environ,{"PAYSTACK_SECRET_KEY":secret}), patch.object(
            billing_routes,"verify_paystack_transaction",return_value=verified
        ):
            response=client.post("/api/billing/paystack/webhook",content=raw,
                headers={"Content-Type":"application/json","x-paystack-signature":signature})
        self.assertEqual(response.status_code,200,response.text)
        with mcas.db() as connection:
            account=connection.execute("SELECT plan_code,monthly_credits FROM billing_accounts WHERE user_id=?",(user_id,)).fetchone()
            order=connection.execute("SELECT status,provider_transaction_id FROM billing_orders WHERE id=?",(order_id,)).fetchone()
        self.assertEqual(account["plan_code"],"starter")
        self.assertEqual(account["monthly_credits"],100)
        self.assertEqual(order["status"],"paid")
        self.assertEqual(order["provider_transaction_id"],"paystack:246810")

    def test_paystack_webhook_rejects_wrong_currency_without_credit_grant(self):
        client,_=self._client()
        user_id=client.get("/api/auth/me").json()["id"]
        client.get("/api/billing/status")
        order_id,tx_ref=uuid.uuid4().hex,"MCAS-"+uuid.uuid4().hex
        with mcas.db() as connection:
            connection.execute(
                """INSERT INTO billing_orders
                   (id,user_id,tx_ref,item_type,item_code,amount_kes,currency,status,created_at,updated_at,
                    amount_usd_cents,provider_amount,provider_currency,payment_method)
                   VALUES(?,?,?,'credits','mini',0,'USD','pending',?,?,500,'5.00','USD','card')""",
                (order_id,user_id,tx_ref,mcas.now(),mcas.now()),
            )
        secret="paystack-test-secret"
        event={"event":"charge.success","data":{"reference":tx_ref}}
        raw=json.dumps(event,separators=(",",":")).encode()
        signature=hmac.new(secret.encode(),raw,hashlib.sha512).hexdigest()
        verified={"id":135790,"status":"success","reference":tx_ref,"currency":"KES","amount":500}
        with patch.dict(os.environ,{"PAYSTACK_SECRET_KEY":secret}), patch.object(
            billing_routes,"verify_paystack_transaction",return_value=verified
        ):
            response=client.post("/api/billing/paystack/webhook",content=raw,
                headers={"Content-Type":"application/json","x-paystack-signature":signature})
        self.assertEqual(response.status_code,400)
        with mcas.db() as connection:
            account=connection.execute("SELECT purchased_credits FROM billing_accounts WHERE user_id=?",(user_id,)).fetchone()
            order=connection.execute("SELECT status FROM billing_orders WHERE id=?",(order_id,)).fetchone()
        self.assertEqual(account["purchased_credits"],0)
        self.assertEqual(order["status"],"pending")

    def test_paystack_webhook_ignores_unrecognized_event_after_valid_signature(self):
        client,_=self._client()
        secret="paystack-test-secret"
        event={"event":"charge.failed","data":{"reference":"MCAS-unknown"}}
        raw=json.dumps(event,separators=(",",":")).encode()
        signature=hmac.new(secret.encode(),raw,hashlib.sha512).hexdigest()
        with patch.dict(os.environ,{"PAYSTACK_SECRET_KEY":secret}):
            response=client.post("/api/billing/paystack/webhook",content=raw,
                headers={"Content-Type":"application/json","x-paystack-signature":signature})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()["status"],"ignored")

    def test_paystack_webhook_grants_credit_pack_using_verified_provider_id(self):
        client,_=self._client()
        user_id=client.get("/api/auth/me").json()["id"]
        client.get("/api/billing/status")
        order_id,tx_ref=uuid.uuid4().hex,"MCAS-"+uuid.uuid4().hex
        with mcas.db() as connection:
            connection.execute(
                """INSERT INTO billing_orders
                   (id,user_id,tx_ref,item_type,item_code,amount_kes,currency,status,created_at,updated_at,
                    amount_usd_cents,provider_amount,provider_currency,payment_method)
                   VALUES(?,?,?,'credits','mini',0,'USD','pending',?,?,500,'5.00','USD','card')""",
                (order_id,user_id,tx_ref,mcas.now(),mcas.now()),
            )
        secret="paystack-test-secret"
        event={"event":"charge.success","data":{"reference":tx_ref}}
        raw=json.dumps(event,separators=(",",":")).encode()
        signature=hmac.new(secret.encode(),raw,hashlib.sha512).hexdigest()
        verified={"id":"paystack_transaction_765432","status":"success","reference":tx_ref,"currency":"USD","amount":500}
        with patch.dict(os.environ,{"PAYSTACK_SECRET_KEY":secret}), patch.object(
            billing_routes,"verify_paystack_transaction",return_value=verified
        ):
            response=client.post("/api/billing/paystack/webhook",content=raw,
                headers={"Content-Type":"application/json","x-paystack-signature":signature})
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()["status"],"fulfilled")
        with mcas.db() as connection:
            account=connection.execute("SELECT purchased_credits FROM billing_accounts WHERE user_id=?",(user_id,)).fetchone()
        self.assertEqual(account["purchased_credits"],30)

    def test_public_credit_costs_match_metering_catalogue(self):
        costs = public_catalog()["credit_costs"]
        self.assertEqual(costs["research"], 5)
        self.assertEqual(costs["business_recheck"], 3)
        self.assertEqual(costs["audit_1_5_pages"], 3)
        self.assertEqual(costs["audit_6_10_pages"], 5)
        self.assertEqual(costs["audit_11_15_pages"], 7)
        self.assertEqual(costs["competitors_1_3"], 6)
        self.assertEqual(costs["competitors_4_5"], 8)
        self.assertEqual(costs["competitors_6_8"], 11)
        self.assertEqual(costs["ai_generation"], 1)

if __name__ == "__main__":
    unittest.main()
