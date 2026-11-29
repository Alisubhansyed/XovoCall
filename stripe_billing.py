"""Stripe Checkout helpers for recurring phone-number billing."""

from __future__ import annotations

import asyncio
import os
import time


class StripeConfigurationError(RuntimeError):
    pass


def _stripe():
    try:
        import stripe
    except ImportError as exc:
        raise StripeConfigurationError("The Stripe Python package is not installed") from exc
    secret_key = os.getenv("STRIPE_SECRET_KEY", "").strip()
    if not secret_key:
        raise StripeConfigurationError("Stripe billing is not configured")
    stripe.api_key = secret_key
    stripe.api_version = os.getenv("STRIPE_API_VERSION", "2024-06-20")
    return stripe


async def create_phone_subscription_checkout(
    *,
    order_id: str,
    organization_id: str,
    phone_number: str,
    monthly_amount_minor: int,
    currency: str,
    customer_email: str,
    success_url: str,
    cancel_url: str,
):
    stripe = _stripe()

    def create():
        return stripe.checkout.Session.create(
            mode="subscription",
            payment_method_types=["card"],
            client_reference_id=order_id,
            customer_email=customer_email or None,
            line_items=[
                {
                    "quantity": 1,
                    "price_data": {
                        "currency": currency,
                        "unit_amount": monthly_amount_minor,
                        "recurring": {"interval": "month"},
                        "product_data": {
                            "name": f"Phone number {phone_number}",
                            "description": "Monthly phone-number subscription",
                        },
                    },
                }
            ],
            metadata={
                "phone_order_id": order_id,
                "organization_id": organization_id,
                "phone_number": phone_number,
            },
            subscription_data={
                "metadata": {
                    "phone_order_id": order_id,
                    "organization_id": organization_id,
                    "phone_number": phone_number,
                }
            },
            success_url=success_url,
            cancel_url=cancel_url,
            expires_at=int(time.time()) + 35 * 60,
        )

    return await asyncio.to_thread(create)


def verify_webhook(payload: bytes, signature: str):
    stripe = _stripe()
    webhook_secret = os.getenv("STRIPE_WEBHOOK_SECRET", "").strip()
    if not webhook_secret:
        raise StripeConfigurationError("Stripe webhook verification is not configured")
    return stripe.Webhook.construct_event(payload, signature, webhook_secret)


async def cancel_and_refund_checkout(session_id: str, subscription_id: str) -> bool:
    """Cancel a failed phone subscription and refund its first invoice."""
    stripe = _stripe()

    def cancel_and_refund():
        session = stripe.checkout.Session.retrieve(
            session_id,
            expand=["subscription.latest_invoice.payment_intent"],
        )
        subscription = session.get("subscription")
        if isinstance(subscription, str):
            subscription = stripe.Subscription.retrieve(
                subscription, expand=["latest_invoice.payment_intent"]
            )
        invoice = subscription.get("latest_invoice") if subscription else None
        payment_intent = invoice.get("payment_intent") if invoice and not isinstance(invoice, str) else None
        payment_intent_id = payment_intent if isinstance(payment_intent, str) else (
            payment_intent.get("id") if payment_intent else None
        )
        if subscription_id:
            stripe.Subscription.retrieve(subscription_id).cancel()
        if payment_intent_id:
            stripe.Refund.create(
                payment_intent=payment_intent_id,
                reason="requested_by_customer",
                metadata={"reason": "phone_number_fulfillment_failed"},
            )
        return bool(payment_intent_id)

    try:
        return await asyncio.to_thread(cancel_and_refund)
    except Exception:
        return False


async def expire_checkout(session_id: str) -> bool:
    stripe = _stripe()
    try:
        session = await asyncio.to_thread(stripe.checkout.Session.retrieve, session_id)
        await asyncio.to_thread(session.expire)
        return True
    except Exception:
        return False
