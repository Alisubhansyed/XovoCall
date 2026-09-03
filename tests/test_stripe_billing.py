import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import stripe_billing


class StripeBillingTests(unittest.IsolatedAsyncioTestCase):
    async def test_checkout_contains_monthly_item_and_no_upfront_item(self):
        fake = SimpleNamespace(id="cs_test", url="https://checkout.stripe.test/cs_test")
        with patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_fake"}), patch(
            "stripe.checkout.Session.create", return_value=fake
        ) as create:
            result = await stripe_billing.create_phone_subscription_checkout(
                order_id="order-1",
                organization_id="org-1",
                phone_number="+15125550123",
                monthly_amount_minor=200,
                currency="usd",
                customer_email="owner@example.com",
                success_url="https://example.com/success",
                cancel_url="https://example.com/cancel",
            )

        self.assertEqual(result.id, "cs_test")
        request = create.call_args.kwargs
        self.assertEqual(request["mode"], "subscription")
        self.assertEqual(len(request["line_items"]), 1)
        price = request["line_items"][0]["price_data"]
        self.assertEqual(price["unit_amount"], 200)
        self.assertEqual(price["recurring"], {"interval": "month"})

    def test_webhook_uses_configured_signing_secret(self):
        with patch.dict(
            os.environ,
            {"STRIPE_SECRET_KEY": "sk_test_fake", "STRIPE_WEBHOOK_SECRET": "whsec_fake"},
        ), patch("stripe.Webhook.construct_event", return_value={"id": "evt_1"}) as construct:
            result = stripe_billing.verify_webhook(b"raw-body", "signature")
        self.assertEqual(result["id"], "evt_1")
        construct.assert_called_once_with(b"raw-body", "signature", "whsec_fake")


if __name__ == "__main__":
    unittest.main()
