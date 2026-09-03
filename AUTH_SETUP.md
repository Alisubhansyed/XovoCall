# Authentication setup

The dashboard uses Supabase email/password authentication. Users can create accounts from `/signup`. Every account automatically receives a private workspace and owns only that workspace; there is no platform-wide admin role in the self-service flow.

## 1. Run the database migration

Run these files in the Supabase SQL editor, in order:

1. `supabase_setup.sql`
2. `supabase_migration_v2.sql`
3. `supabase_auth_migration.sql`
4. `stripe_phone_billing_migration.sql`

Run the complete current version of `supabase_auth_migration.sql`. It installs the automatic workspace-provisioning trigger and backfills a private workspace for existing users who do not already have one. The commented bootstrap block is legacy-only.

## 2. Configure Supabase Auth

In **Authentication > Providers > Email**, enable email/password signups. Choose whether email confirmation is required. When confirmation is enabled, configure an SMTP provider for reliable production delivery.

In **Authentication > URL Configuration**:

- Set the site URL to your deployed HTTPS dashboard URL.
- Add `https://YOUR_DOMAIN/auth/callback` to Redirect URLs.
- For local development, also add `http://localhost:8000/auth/callback`.

New public accounts are automatically added as the sole owner of a new organization. RLS limits calls, bookings, contacts, transcripts, recordings, and workspace settings to that organization.

## 3. Add server-only environment variables

```env
SUPABASE_URL=https://YOUR_PROJECT.supabase.co
SUPABASE_KEY=YOUR_ANON_KEY
SUPABASE_SERVICE_ROLE_KEY=YOUR_SERVICE_ROLE_KEY
DEFAULT_ORGANIZATION_ID=YOUR_ORGANIZATION_UUID
DEMO_LINK_SECRET=A_LONG_RANDOM_SECRET
INTERNAL_API_TOKEN=ANOTHER_LONG_RANDOM_SECRET
AUTH_COOKIE_SECURE=false

# Server-side Telnyx number search and purchasing
TELNYX_API_KEY=YOUR_TELNYX_V2_API_KEY
# Paid orders remain blocked until this explicit switch is enabled
TELNYX_NUMBER_PURCHASES_ENABLED=false
# Optional: automatically assign purchased numbers to these Telnyx resources
TELNYX_CONNECTION_ID=YOUR_TELNYX_CONNECTION_ID
TELNYX_MESSAGING_PROFILE_ID=YOUR_MESSAGING_PROFILE_ID

# Stripe-hosted monthly phone-number subscriptions
STRIPE_SECRET_KEY=sk_test_OR_sk_live
STRIPE_WEBHOOK_SECRET=whsec_FROM_YOUR_WEBHOOK_ENDPOINT
STRIPE_API_VERSION=2024-06-20
PUBLIC_BASE_URL=https://YOUR_DOMAIN
```

Set `AUTH_COOKIE_SECURE=true` in production behind HTTPS. Never expose `SUPABASE_SERVICE_ROLE_KEY`, `DEMO_LINK_SECRET`, `INTERNAL_API_TOKEN`, or `TELNYX_API_KEY` to browser code or commit them to Git. Phone-number purchases use the platform Telnyx account and are restricted to workspace owners and admins. Set `TELNYX_NUMBER_PURCHASES_ENABLED=true` only after your application has the billing or account-approval controls you want for public signups.

In Stripe Workbench, create a webhook destination for `https://YOUR_DOMAIN/api/stripe/webhook` and subscribe it to `checkout.session.completed`, `checkout.session.async_payment_succeeded`, and `checkout.session.expired`. Copy that endpoint's `whsec_...` signing secret into `STRIPE_WEBHOOK_SECRET`. The Checkout subscription uses the monthly cost returned by Telnyx and does not charge the Telnyx upfront cost.

The agent needs `SUPABASE_SERVICE_ROLE_KEY` to load the correct workspace configuration and write organization-tagged call data. Browser dashboard reads use each signed-in user's access token and remain subject to organization policies. Supabase and LiveKit credentials are platform-managed; each user can privately configure their own AI-provider and Cal.com credentials.

## 4. Private workspaces and access

Each signup creates one organization, an `owner` membership, a profile, and a `workspace_settings` row. Here, `owner` means owner of that one workspace only. Authenticated users can change only their own agent settings and create demo links bound to their own organization.

## 5. Flow implemented

- `/login`: password sign-in with rate limiting and generic errors.
- `/signup`: email/password account creation with optional email confirmation.
- `/forgot-password`: enumeration-safe recovery request.
- `/auth/callback` and `/reset-password`: recovery-session exchange and password update.
- Secure HttpOnly access/refresh cookies with automatic token refresh.
- CSRF protection on every authenticated state-changing request.
- `/auth/logout`: global Supabase sign-out and cookie cleanup.
- Signed, expiring demo links instead of a permanently public demo endpoint.
- Private recording objects returned through five-minute signed URLs after RLS authorization.
- `/metrics` and `/internal/record-call`: machine access using `Authorization: Bearer $INTERNAL_API_TOKEN` or `X-Internal-Token`.

Restart `ui_server.py` after changing environment variables. Existing sessions may need to sign in again after role metadata changes so Supabase issues a fresh JWT.
