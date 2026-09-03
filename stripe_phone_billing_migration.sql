-- Stripe-backed Telnyx phone-number subscriptions.
-- Run after supabase_auth_migration.sql.

CREATE TABLE IF NOT EXISTS phone_number_subscriptions (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    organization_id uuid NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    user_id uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    phone_number text NOT NULL,
    country_code text NOT NULL,
    phone_number_type text NOT NULL DEFAULT 'local',
    monthly_amount_minor integer NOT NULL CHECK (monthly_amount_minor > 0),
    currency text NOT NULL CHECK (currency ~ '^[a-z]{3}$'),
    status text NOT NULL DEFAULT 'pending_checkout',
    stripe_checkout_session_id text UNIQUE,
    stripe_customer_id text,
    stripe_subscription_id text UNIQUE,
    telnyx_order_id text,
    error_message text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS phone_number_subscriptions_org_idx
ON phone_number_subscriptions (organization_id, created_at DESC);

CREATE UNIQUE INDEX IF NOT EXISTS one_open_phone_subscription_per_org
ON phone_number_subscriptions (organization_id)
WHERE status IN ('pending_checkout', 'paid', 'purchasing', 'active', 'active_settings_error', 'manual_review', 'refund_required');

ALTER TABLE phone_number_subscriptions ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "members read phone subscriptions" ON phone_number_subscriptions;
CREATE POLICY "members read phone subscriptions" ON phone_number_subscriptions
FOR SELECT TO authenticated
USING (public.is_organization_member(organization_id));

-- Inserts and state transitions are server-only through the service-role key.
REVOKE INSERT, UPDATE, DELETE ON phone_number_subscriptions FROM anon, authenticated;
GRANT SELECT ON phone_number_subscriptions TO authenticated;
