import os
import time
import logging
from datetime import datetime, timezone
from supabase import create_client, Client

logger = logging.getLogger("db")

# ─── Columns added by supabase_migration_v2.sql ───────────────────────────────
# If the migration hasn't been run yet, these columns won't exist.
# We detect PGRST204 (schema cache miss) and retry with just base columns.
_ANALYTICS_COLUMNS = {
    "sentiment", "was_booked", "interrupt_count",
    "estimated_cost_usd", "call_date", "call_hour", "call_day_of_week",
}
_BASE_COLUMNS = {"phone_number", "duration_seconds", "transcript", "summary",
                 "recording_url", "caller_name", "organization_id"}

# ─── Retry helper ─────────────────────────────────────────────────────────────
_MAX_RETRIES = 3
_RETRY_DELAYS = [1.0, 2.0, 4.0]   # seconds — covers transient SSL 525 errors


def _is_retryable(err_str: str) -> bool:
    """True if the error is a transient network or SSL failure worth retrying."""
    transient = ("525", "ssl", "timeout", "connection", "network", "502", "503", "504")
    el = err_str.lower()
    return any(k in el for k in transient)


def _is_schema_error(err_str: str) -> bool:
    """True if Supabase returned PGRST204 — column not found in schema cache."""
    return "PGRST204" in err_str or "schema cache" in err_str.lower()


# ─── Client ───────────────────────────────────────────────────────────────────

def get_supabase(access_token: str | None = None) -> Client | None:
    url = os.environ.get("SUPABASE_URL", "")
    # User-scoped clients must use the low-privilege project key plus the
    # user's JWT so Postgres RLS remains authoritative. Only background jobs
    # without a user token may use the server secret/service-role key.
    if access_token:
        key = os.environ.get("SUPABASE_KEY", "")
    else:
        key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "") or os.environ.get("SUPABASE_KEY", "")
    if not url or not key:
        return None
    try:
        client = create_client(url, key)
        if access_token:
            client.postgrest.auth(access_token)
        return client
    except Exception as e:
        logger.error(f"Failed to init Supabase client: {e}")
        return None


def get_user_organization(access_token: str) -> str | None:
    """Return the authenticated user's workspace ID (one workspace per account)."""
    supabase = get_supabase(access_token)
    if not supabase:
        return None
    try:
        result = (
            supabase.table("organization_members")
            .select("organization_id")
            .limit(1)
            .execute()
        )
        rows = result.data or []
        return str(rows[0]["organization_id"]) if rows else None
    except Exception as exc:
        logger.error(f"Failed to resolve user workspace: {exc}")
        return None


def get_user_workspace_membership(access_token: str) -> tuple[str, str] | None:
    """Return the authenticated user's workspace ID and membership role."""
    supabase = get_supabase(access_token)
    if not supabase:
        return None
    try:
        result = (
            supabase.table("organization_members")
            .select("organization_id, role")
            .limit(1)
            .execute()
        )
        rows = result.data or []
        if not rows:
            return None
        return str(rows[0]["organization_id"]), str(rows[0].get("role") or "viewer")
    except Exception as exc:
        logger.error(f"Failed to resolve user workspace membership: {exc}")
        return None


def fetch_workspace_settings(
    access_token: str | None = None,
    organization_id: str | None = None,
) -> dict:
    """Load private settings through user RLS or service-role workspace lookup."""
    supabase = get_supabase(access_token)
    if not supabase:
        return {}
    try:
        query = supabase.table("workspace_settings").select("settings")
        if organization_id:
            query = query.eq("organization_id", organization_id)
        result = query.limit(1).execute()
        rows = result.data or []
        return dict(rows[0].get("settings") or {}) if rows else {}
    except Exception as exc:
        logger.error(f"Failed to load workspace settings: {exc}")
        return {}


def save_workspace_settings(access_token: str, settings: dict) -> bool:
    """Merge settings into the current user's private workspace document."""
    organization_id = get_user_organization(access_token)
    supabase = get_supabase(access_token)
    if not organization_id or not supabase:
        return False
    try:
        current = fetch_workspace_settings(access_token=access_token)
        current.update(settings)
        result = (
            supabase.table("workspace_settings")
            .update({"settings": current, "updated_at": datetime.now(timezone.utc).isoformat()})
            .eq("organization_id", organization_id)
            .execute()
        )
        return bool(result.data)
    except Exception as exc:
        logger.error(f"Failed to save workspace settings: {exc}")
        return False


def save_workspace_settings_for_organization(organization_id: str, settings: dict) -> bool:
    """Merge workspace settings from a verified server-side workflow."""
    supabase = get_supabase()
    if not supabase or not organization_id:
        return False
    try:
        current = fetch_workspace_settings(organization_id=organization_id)
        current.update(settings)
        result = (
            supabase.table("workspace_settings")
            .update({"settings": current, "updated_at": datetime.now(timezone.utc).isoformat()})
            .eq("organization_id", organization_id)
            .execute()
        )
        return bool(result.data)
    except Exception as exc:
        logger.error(f"Failed to save server-side workspace settings: {exc}")
        return False


def create_phone_subscription(data: dict) -> dict | None:
    supabase = get_supabase()
    if not supabase:
        return None
    try:
        result = supabase.table("phone_number_subscriptions").insert(data).execute()
        return dict(result.data[0]) if result.data else None
    except Exception as exc:
        logger.error(f"Failed to create phone subscription: {exc}")
        return None


def update_phone_subscription(order_id: str, data: dict, expected_status: str | None = None) -> dict | None:
    supabase = get_supabase()
    if not supabase:
        return None
    try:
        payload = {**data, "updated_at": datetime.now(timezone.utc).isoformat()}
        query = supabase.table("phone_number_subscriptions").update(payload).eq("id", order_id)
        if expected_status:
            query = query.eq("status", expected_status)
        result = query.execute()
        return dict(result.data[0]) if result.data else None
    except Exception as exc:
        logger.error(f"Failed to update phone subscription {order_id}: {exc}")
        return None


def get_phone_subscription(order_id: str) -> dict | None:
    supabase = get_supabase()
    if not supabase:
        return None
    try:
        result = (
            supabase.table("phone_number_subscriptions")
            .select("*")
            .eq("id", order_id)
            .limit(1)
            .execute()
        )
        return dict(result.data[0]) if result.data else None
    except Exception as exc:
        logger.error(f"Failed to load phone subscription {order_id}: {exc}")
        return None


def has_active_phone_checkout(organization_id: str) -> bool:
    supabase = get_supabase()
    if not supabase:
        return True
    try:
        result = (
            supabase.table("phone_number_subscriptions")
            .select("id")
            .eq("organization_id", organization_id)
            .in_(
                "status",
                [
                    "pending_checkout", "paid", "purchasing", "active",
                    "active_settings_error", "manual_review", "refund_required",
                ],
            )
            .limit(1)
            .execute()
        )
        return bool(result.data)
    except Exception as exc:
        logger.error(f"Failed to check active phone checkout: {exc}")
        return True
# ─── save_call_log ────────────────────────────────────────────────────────────

def save_call_log(
    phone: str,
    duration: int,
    transcript: str,
    summary: str = "",
    recording_url: str = "",
    caller_name: str = "",
    sentiment: str = "unknown",
    estimated_cost_usd: float | None = None,
    call_date: str | None = None,
    call_hour: int | None = None,
    call_day_of_week: str | None = None,
    was_booked: bool = False,
    interrupt_count: int = 0,
    organization_id: str | None = None,
) -> dict:
    """
    Insert a call log into Supabase.

    Strategy:
    1. Try with all columns (including analytics columns from migration_v2).
    2. If PGRST204 (column not in schema cache — migration not yet run),
       retry with only the base columns so the call is never silently lost.
    3. Retry up to 3× on transient SSL/network errors with exponential backoff.
    """
    url = os.environ.get("SUPABASE_URL", "")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "") or os.environ.get("SUPABASE_KEY", "")
    if not url or not key:
        logger.info(f"Supabase not configured. Local log → {phone} {duration}s")
        return {"success": False, "message": "Supabase not configured"}

    supabase = get_supabase()
    if not supabase:
        return {"success": False, "message": "Supabase client failed"}

    # Build full payload
    full_data: dict = {
        "phone_number":    phone,
        "duration_seconds": duration,
        "transcript":      transcript,
        "summary":         summary,
        "sentiment":       sentiment,
        "was_booked":      was_booked,
        "interrupt_count": interrupt_count,
    }
    resolved_organization_id = organization_id or os.environ.get("DEFAULT_ORGANIZATION_ID")
    if resolved_organization_id:
        full_data["organization_id"] = resolved_organization_id
    if recording_url:               full_data["recording_url"]      = recording_url
    if caller_name:                 full_data["caller_name"]         = caller_name
    if estimated_cost_usd is not None: full_data["estimated_cost_usd"] = estimated_cost_usd
    if call_date:                   full_data["call_date"]           = call_date
    if call_hour is not None:       full_data["call_hour"]           = call_hour
    if call_day_of_week:            full_data["call_day_of_week"]    = call_day_of_week

    # Base-only payload (fallback if migration not run)
    base_data: dict = {k: v for k, v in full_data.items() if k not in _ANALYTICS_COLUMNS}

    def _try_insert(data: dict, label: str) -> dict:
        for attempt in range(_MAX_RETRIES):
            try:
                res = supabase.table("call_logs").insert(data).execute()
                logger.info(f"Saved call log for {phone} ({label})")
                return {"success": True, "data": res.data}
            except Exception as e:
                err = str(e)
                if _is_schema_error(err):
                    # Column missing — propagate so caller can retry with base
                    raise RuntimeError("SCHEMA_ERROR:" + err)
                if _is_retryable(err) and attempt < _MAX_RETRIES - 1:
                    delay = _RETRY_DELAYS[attempt]
                    logger.warning(f"Transient error (attempt {attempt+1}), retrying in {delay}s: {err[:80]}")
                    time.sleep(delay)
                    continue
                logger.error(f"Failed to save call log ({label}): {e}")
                return {"success": False, "message": err}
        return {"success": False, "message": "Max retries exceeded"}

    # Attempt 1: full payload
    try:
        return _try_insert(full_data, "full")
    except RuntimeError as e:
        err = str(e)
        if "SCHEMA_ERROR" in err:
            # Migration not run yet — fall back to base columns only
            logger.warning(
                "Analytics columns missing (run supabase_migration_v2.sql). "
                "Falling back to base columns for this call log."
            )
            return _try_insert(base_data, "base-fallback")
        raise


# ─── fetch_call_logs ──────────────────────────────────────────────────────────

def fetch_call_logs(limit: int = 50, access_token: str | None = None) -> list:
    supabase = get_supabase(access_token)
    if not supabase:
        return []
    for attempt in range(_MAX_RETRIES):
        try:
            res = (
                supabase.table("call_logs")
                .select("*")
                .order("created_at", desc=True)
                .limit(limit)
                .execute()
            )
            return res.data
        except Exception as e:
            if _is_retryable(str(e)) and attempt < _MAX_RETRIES - 1:
                time.sleep(_RETRY_DELAYS[attempt])
                continue
            logger.error(f"Failed to fetch call logs: {e}")
            return []
    return []


# ─── fetch_bookings ───────────────────────────────────────────────────────────

def fetch_bookings(access_token: str | None = None) -> list:
    supabase = get_supabase(access_token)
    if not supabase:
        return []
    try:
        res = (
            supabase.table("call_logs")
            .select("id, phone_number, summary, created_at")
            .ilike("summary", "%Confirmed%")
            .order("created_at", desc=True)
            .limit(200)
            .execute()
        )
        return res.data
    except Exception as e:
        logger.error(f"Failed to fetch bookings: {e}")
        return []


# ─── fetch_stats ──────────────────────────────────────────────────────────────

def fetch_stats(access_token: str | None = None) -> dict:
    _empty = {"total_calls": 0, "total_bookings": 0, "avg_duration": 0, "booking_rate": 0}
    supabase = get_supabase(access_token)
    if not supabase:
        return _empty
    try:
        rows = (supabase.table("call_logs").select("duration_seconds, summary").execute()).data or []
        total = len(rows)
        bookings = sum(1 for r in rows if "Confirmed" in r.get("summary", ""))
        durations = [r["duration_seconds"] for r in rows if r.get("duration_seconds")]
        avg_dur = round(sum(durations) / len(durations)) if durations else 0
        rate = round((bookings / total) * 100) if total else 0
        return {"total_calls": total, "total_bookings": bookings, "avg_duration": avg_dur, "booking_rate": rate}
    except Exception as e:
        logger.error(f"Failed to fetch stats: {e}")
        return _empty
