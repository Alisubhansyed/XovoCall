# Authentication setup

The dashboard uses Supabase email/password authentication. Users can create accounts from `/signup`. Every account automatically receives a private workspace and owns only that workspace; there is no platform-wide admin role in the self-service flow.

## 1. Run the database migration

Run these files in the Supabase SQL editor, in order:

1. `supabase_setup.sql`
2. `supabase_migration_v2.sql`
3. `supabase_auth_migration.sql`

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
```

Set `AUTH_COOKIE_SECURE=true` in production behind HTTPS. Never expose `SUPABASE_SERVICE_ROLE_KEY`, `DEMO_LINK_SECRET`, or `INTERNAL_API_TOKEN` to browser code or commit them to Git.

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
