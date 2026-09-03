import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import auth
import ui_server


INVENTORY = [{
    "phone_number": "+15125550123", "monthly_cost": "2.00", "upfront_cost": "1.00",
    "currency": "USD", "features": ["voice"], "regions": ["Austin"], "quickship": True,
}]


class TelnyxNumberTests(unittest.TestCase):
    def setUp(self):
        ui_server._telnyx_search_quotes.clear()

    @staticmethod
    async def _authenticated(access_token, refresh_token):
        if not access_token:
            return None
        user = SimpleNamespace(id="user-1", email="owner@example.com", app_metadata={})
        return auth.AuthContext(user, access_token, refresh_token)

    def _client(self):
        client = TestClient(ui_server.app)
        client.cookies.set(auth.ACCESS_COOKIE, "access")
        client.cookies.set(auth.REFRESH_COOKIE, "refresh")
        client.cookies.set(auth.CSRF_COOKIE, "csrf")
        return client

    def test_search_then_checkout_uses_only_monthly_telnyx_price(self):
        pending = {"id": "billing-order-1"}
        session = SimpleNamespace(id="cs_test_1", url="https://checkout.stripe.test/session")
        with patch("auth.authenticate_tokens", new=self._authenticated), patch(
            "db.get_user_workspace_membership", return_value=("organization-1", "owner")
        ), patch("db.has_active_phone_checkout", return_value=False), patch(
            "db.create_phone_subscription", return_value=pending
        ) as create_order, patch(
            "db.update_phone_subscription", return_value={"id": "billing-order-1"}
        ), patch.dict(
            os.environ,
            {"TELNYX_API_KEY": "telnyx-key", "TELNYX_NUMBER_PURCHASES_ENABLED": "true"},
        ), patch(
            "telnyx_numbers.search_available_numbers", new=AsyncMock(return_value=INVENTORY)
        ), patch(
            "stripe_billing.create_phone_subscription_checkout", new=AsyncMock(return_value=session)
        ) as checkout:
            client = self._client()
            self.assertEqual(client.get("/api/telnyx/numbers?country_code=US").status_code, 200)
            self.assertEqual(client.post(
                "/api/stripe/phone-checkout", json={"phone_number": "+15125550123"}
            ).status_code, 403)
            response = client.post(
                "/api/stripe/phone-checkout",
                headers={"X-CSRF-Token": "csrf"},
                json={"phone_number": "+15125550123"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["checkout_url"], session.url)
        self.assertEqual(checkout.await_args.kwargs["monthly_amount_minor"], 200)
        self.assertEqual(checkout.await_args.kwargs["currency"], "usd")
        created = create_order.call_args.args[0]
        self.assertEqual(created["monthly_amount_minor"], 200)
        self.assertNotIn("upfront_cost", created)

    def test_checkout_rejects_number_without_recent_search(self):
        with patch("auth.authenticate_tokens", new=self._authenticated), patch(
            "db.get_user_workspace_membership", return_value=("organization-1", "owner")
        ), patch.dict(
            os.environ,
            {"TELNYX_API_KEY": "telnyx-key", "TELNYX_NUMBER_PURCHASES_ENABLED": "true"},
        ):
            response = self._client().post(
                "/api/stripe/phone-checkout",
                headers={"X-CSRF-Token": "csrf"},
                json={"phone_number": "+15125550999"},
            )
        self.assertEqual(response.status_code, 409)

    def test_paid_orders_are_disabled_by_default(self):
        with patch("auth.authenticate_tokens", new=self._authenticated), patch.dict(
            os.environ,
            {"TELNYX_API_KEY": "telnyx-key", "TELNYX_NUMBER_PURCHASES_ENABLED": "false"},
        ):
            response = self._client().post(
                "/api/stripe/phone-checkout",
                headers={"X-CSRF-Token": "csrf"},
                json={"phone_number": "+15125550123"},
            )
        self.assertEqual(response.status_code, 503)

    def test_signed_paid_webhook_fulfills_telnyx_order_once(self):
        stripe_session = {
            "id": "cs_test_1", "payment_status": "paid", "subscription": "sub_1",
            "customer": "cus_1", "metadata": {"phone_order_id": "billing-order-1"},
        }
        event = {"type": "checkout.session.completed", "data": {"object": stripe_session}}
        billing_order = {
            "id": "billing-order-1", "organization_id": "organization-1",
            "phone_number": "+15125550123", "country_code": "US",
            "phone_number_type": "local", "stripe_checkout_session_id": "cs_test_1",
            "status": "pending_checkout",
        }
        telnyx_order = {"id": "telnyx-order-1", "phone_number": "+15125550123", "status": "success"}
        with patch("stripe_billing.verify_webhook", return_value=event), patch(
            "db.get_phone_subscription", return_value=billing_order
        ), patch("db.update_phone_subscription", return_value=billing_order) as update, patch(
            "db.save_workspace_settings_for_organization", return_value=True
        ) as save, patch.dict(os.environ, {"TELNYX_API_KEY": "telnyx-key"}), patch(
            "telnyx_numbers.search_available_numbers", new=AsyncMock(return_value=INVENTORY)
        ), patch(
            "telnyx_numbers.create_number_order", new=AsyncMock(return_value=telnyx_order)
        ) as purchase:
            response = TestClient(ui_server.app).post(
                "/api/stripe/webhook", content=b"signed-body", headers={"Stripe-Signature": "sig"}
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "active")
        purchase.assert_awaited_once()
        self.assertEqual(save.call_args.args[1]["telnyx_outbound_number"], "+15125550123")
        self.assertEqual(update.call_args_list[0].kwargs["expected_status"], "pending_checkout")

    def test_unsigned_webhook_is_rejected(self):
        with patch("stripe_billing.verify_webhook", side_effect=ValueError("bad signature")):
            response = TestClient(ui_server.app).post("/api/stripe/webhook", content=b"bad")
        self.assertEqual(response.status_code, 400)

    def test_paid_checkout_is_cancelled_and_refunded_if_number_is_gone(self):
        session = {
            "id": "cs_test_1", "payment_status": "paid", "subscription": "sub_1",
            "customer": "cus_1", "metadata": {"phone_order_id": "billing-order-1"},
        }
        order = {
            "id": "billing-order-1", "organization_id": "organization-1",
            "phone_number": "+15125550123", "country_code": "US",
            "phone_number_type": "local", "stripe_checkout_session_id": "cs_test_1",
            "status": "pending_checkout",
        }
        event = {"type": "checkout.session.completed", "data": {"object": session}}
        with patch("stripe_billing.verify_webhook", return_value=event), patch(
            "db.get_phone_subscription", return_value=order
        ), patch("db.update_phone_subscription", return_value=order) as update, patch.dict(
            os.environ, {"TELNYX_API_KEY": "telnyx-key"}
        ), patch(
            "telnyx_numbers.search_available_numbers", new=AsyncMock(return_value=[])
        ), patch(
            "stripe_billing.cancel_and_refund_checkout", new=AsyncMock(return_value=True)
        ) as refund, patch(
            "telnyx_numbers.create_number_order", new=AsyncMock()
        ) as purchase:
            response = TestClient(ui_server.app).post(
                "/api/stripe/webhook", content=b"signed-body", headers={"Stripe-Signature": "sig"}
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "refunded")
        refund.assert_awaited_once_with("cs_test_1", "sub_1")
        purchase.assert_not_awaited()
        self.assertEqual(update.call_args_list[-1].args[1]["status"], "refunded")


if __name__ == "__main__":
    unittest.main()
