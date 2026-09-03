import json
import html as html_lib
import logging
import os
import re
import time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from dotenv import load_dotenv

load_dotenv()

import auth
import telnyx_numbers
import stripe_billing

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("ui-server")

app = FastAPI(title="RapidX AI Dashboard")
app.add_middleware(auth.AuthenticationMiddleware)

CONFIG_FILE = "config.json"
SECRET_CONFIG_KEYS = {
    "livekit_api_key", "livekit_api_secret", "openai_api_key",
    "sarvam_api_key", "cal_api_key", "supabase_key",
}

# Workspace owners may customize their agent and bring their own AI/calendar
# credentials. Supabase, LiveKit, SIP, and storage remain platform-managed.
WORKSPACE_CONFIG_KEYS = {
    "first_line", "agent_instructions", "stt_min_endpointing_delay",
    "llm_model", "llm_provider", "tts_voice", "tts_language",
    "tts_provider", "stt_provider", "stt_language", "lang_preset",
    "max_turns", "openai_api_key", "sarvam_api_key", "cal_api_key",
    "cal_event_type_id", "elevenlabs_voice_id", "telnyx_outbound_number",
    "telnyx_number_order_id", "telnyx_number_order_status",
}

TELNYX_SEARCH_TTL_SECONDS = 10 * 60
_telnyx_search_quotes: dict[tuple[str, str], dict] = {}

def read_config(access_token: str | None = None, organization_id: str | None = None):
    config = {}
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, "r") as f:
            config = json.load(f)

    def get_val(key, env_key, default=""):
        return config.get(key) if config.get(key) else os.getenv(env_key, default)

    resolved = {
        "first_line": get_val("first_line", "FIRST_LINE", "Namaste! This is Aryan from RapidX AI — we help businesses automate with AI. Hmm, may I ask what kind of business you run?"),
        "agent_instructions": get_val("agent_instructions", "AGENT_INSTRUCTIONS", ""),
        "stt_min_endpointing_delay": float(get_val("stt_min_endpointing_delay", "STT_MIN_ENDPOINTING_DELAY", 0.6)),
        "llm_model": get_val("llm_model", "LLM_MODEL", "gpt-4o-mini"),
        "tts_voice": get_val("tts_voice", "TTS_VOICE", "kavya"),
        "tts_language": get_val("tts_language", "TTS_LANGUAGE", "hi-IN"),
        "livekit_url": get_val("livekit_url", "LIVEKIT_URL", ""),
        "sip_trunk_id": get_val("sip_trunk_id", "SIP_TRUNK_ID", ""),
        "livekit_api_key": get_val("livekit_api_key", "LIVEKIT_API_KEY", ""),
        "livekit_api_secret": get_val("livekit_api_secret", "LIVEKIT_API_SECRET", ""),
        "openai_api_key": get_val("openai_api_key", "OPENAI_API_KEY", ""),
        "sarvam_api_key": get_val("sarvam_api_key", "SARVAM_API_KEY", ""),
        "cal_api_key": get_val("cal_api_key", "CAL_API_KEY", ""),
        "cal_event_type_id": get_val("cal_event_type_id", "CAL_EVENT_TYPE_ID", ""),
        "supabase_url": get_val("supabase_url", "SUPABASE_URL", ""),
        "supabase_key": get_val("supabase_key", "SUPABASE_KEY", ""),
        **config
    }

    # Keep the Supabase URL and JWT from the same project. Environment values
    # are deployed as a pair and take precedence over stale dashboard settings.
    env_supabase_url = os.getenv("SUPABASE_URL", "")
    env_supabase_key = os.getenv("SUPABASE_KEY", "")
    if env_supabase_url and env_supabase_key:
        resolved["supabase_url"] = env_supabase_url
        resolved["supabase_key"] = env_supabase_key

    if access_token or organization_id:
        import db
        workspace = db.fetch_workspace_settings(
            access_token=access_token,
            organization_id=organization_id,
        )
        resolved.update({key: value for key, value in workspace.items() if key in WORKSPACE_CONFIG_KEYS})

    return resolved

def write_config(data, access_token: str) -> bool:
    import db
    workspace_data = {key: value for key, value in data.items() if key in WORKSPACE_CONFIG_KEYS}
    return db.save_workspace_settings(access_token, workspace_data)

# ── API Endpoints ──────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
@app.get("/landing", response_class=HTMLResponse)
async def get_landing_page():
    return HTMLResponse(content=LANDING_PAGE_HTML, headers={"Cache-Control": "public, max-age=300"})


@app.get("/login", response_class=HTMLResponse)
async def get_login(request: Request):
    return auth.login_page(request.query_params.get("next", "/dashboard"))


@app.get("/signup", response_class=HTMLResponse)
async def get_signup():
    return auth.signup_page()


@app.get("/forgot-password", response_class=HTMLResponse)
async def get_forgot_password():
    return auth.forgot_page()


@app.get("/auth/callback", response_class=HTMLResponse)
async def get_auth_callback():
    return auth.callback_page()


@app.post("/auth/login")
async def post_login(request: Request):
    data = await request.json()
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    if not email or not password:
        return JSONResponse({"error": "Email and password are required"}, status_code=400)
    if not auth.allow_login_attempt(request, email):
        return JSONResponse({"error": "Too many attempts. Try again later."}, status_code=429)
    try:
        result = await auth.sign_in(email, password)
        if not result.session or not result.user:
            raise ValueError("No session returned")
        response = JSONResponse({"status": "ok"})
        auth.set_session_cookies(response, result.session)
        return response
    except Exception:
        return JSONResponse({"error": "Invalid email or password"}, status_code=401)


@app.post("/auth/signup")
async def post_signup(request: Request):
    data = await request.json()
    full_name = (data.get("full_name") or "").strip()
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    if not full_name or not email:
        return JSONResponse({"error": "Full name and email are required"}, status_code=400)
    if len(password) < 12:
        return JSONResponse({"error": "Password must be at least 12 characters"}, status_code=400)
    if not auth.allow_login_attempt(request, f"signup:{email}"):
        return JSONResponse({"error": "Too many attempts. Try again later."}, status_code=429)
    try:
        base_url = str(request.base_url).rstrip("/")
        result = await auth.sign_up(email, password, f"{base_url}/auth/callback", full_name)
        if result.session and result.user:
            response = JSONResponse({"status": "ok"})
            auth.set_session_cookies(response, result.session)
            return response
        return JSONResponse({"status": "confirmation_required"}, status_code=202)
    except Exception:
        return JSONResponse(
            {"error": "Unable to create account. Check the email or try again later."},
            status_code=400,
        )


@app.post("/auth/forgot")
async def post_forgot_password(request: Request):
    data = await request.json()
    email = (data.get("email") or "").strip().lower()
    if email and auth.allow_login_attempt(request, f"recovery:{email}"):
        base_url = str(request.base_url).rstrip("/")
        try:
            await auth.send_recovery_email(email, f"{base_url}/auth/callback")
        except Exception:
            pass
    return {"status": "ok"}


@app.post("/auth/session")
async def post_auth_session(request: Request):
    data = await request.json()
    try:
        result = await auth.establish_session(
            data.get("access_token", ""), data.get("refresh_token", "")
        )
        if not result.session:
            raise ValueError("Invalid session")
        response = JSONResponse({"status": "ok"})
        auth.set_session_cookies(response, result.session)
        return response
    except Exception:
        return JSONResponse({"error": "Invalid or expired session"}, status_code=401)


@app.get("/reset-password", response_class=HTMLResponse)
async def get_reset_password():
    return auth.reset_page()


@app.post("/auth/reset-password")
async def post_reset_password(request: Request):
    data = await request.json()
    password = data.get("password") or ""
    if len(password) < 12:
        return JSONResponse({"error": "Password must be at least 12 characters"}, status_code=400)
    context = request.state.auth
    try:
        await auth.update_password(context.access_token, context.refresh_token, password)
        return {"status": "ok"}
    except Exception:
        return JSONResponse({"error": "Unable to update password"}, status_code=400)


@app.post("/auth/logout")
async def post_logout(request: Request):
    context = request.state.auth
    await auth.revoke_session(context.access_token, context.refresh_token)
    response = JSONResponse({"status": "ok"})
    auth.clear_session_cookies(response)
    return response


@app.get("/api/config")
async def api_get_config(request: Request):
    config = read_config(access_token=request.state.access_token)
    safe = {key: value for key, value in config.items() if key not in SECRET_CONFIG_KEYS}
    safe["configured_secrets"] = {key: bool(config.get(key)) for key in SECRET_CONFIG_KEYS}
    return safe

@app.post("/api/config")
async def api_post_config(request: Request):
    data = await request.json()
    for key in SECRET_CONFIG_KEYS:
        if not data.get(key):
            data.pop(key, None)
    if not write_config(data, request.state.access_token):
        raise HTTPException(status_code=503, detail="Private workspace is not provisioned")
    logger.info(f"Workspace configuration updated for user {request.state.user.id}.")
    return {"status": "success"}


def _telnyx_workspace(request: Request, *, require_owner: bool = False) -> tuple[str, str]:
    """Resolve Telnyx server credentials and the current workspace."""
    api_key = os.getenv("TELNYX_API_KEY", "").strip()
    if not api_key:
        raise HTTPException(status_code=503, detail="Phone number purchasing is not configured")

    import db

    membership = db.get_user_workspace_membership(request.state.access_token)
    if not membership:
        raise HTTPException(status_code=403, detail="Workspace membership could not be verified")
    organization_id, role = membership
    if require_owner and role not in {"owner", "admin"}:
        raise HTTPException(status_code=403, detail="Only a workspace owner can purchase phone numbers")
    return organization_id, api_key


@app.get("/api/telnyx/numbers")
async def api_search_telnyx_numbers(request: Request):
    organization_id, api_key = _telnyx_workspace(request)
    country_code = request.query_params.get("country_code", "US").strip().upper()
    area_code = request.query_params.get("area_code", "").strip()
    locality = request.query_params.get("locality", "").strip()
    phone_number_type = request.query_params.get("phone_number_type", "local").strip()

    if not re.fullmatch(r"[A-Z]{2}", country_code):
        raise HTTPException(status_code=400, detail="Country must be a two-letter ISO code")
    if area_code and not re.fullmatch(r"[0-9]{1,8}", area_code):
        raise HTTPException(status_code=400, detail="Area code must contain digits only")
    if len(locality) > 80 or (locality and not re.fullmatch(r"[\w .,'-]+", locality, re.UNICODE)):
        raise HTTPException(status_code=400, detail="Enter a valid city or locality")
    if phone_number_type not in {"local", "toll-free", "mobile", "national", "shared-cost"}:
        raise HTTPException(status_code=400, detail="Unsupported phone number type")

    try:
        numbers = await telnyx_numbers.search_available_numbers(
            api_key,
            country_code=country_code,
            area_code=area_code,
            locality=locality,
            phone_number_type=phone_number_type,
        )
    except telnyx_numbers.TelnyxAPIError as exc:
        logger.warning("Telnyx number search failed for workspace %s: %s", organization_id, exc)
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    now = time.monotonic()
    for key, quote in list(_telnyx_search_quotes.items()):
        if quote["expires_at"] <= now:
            _telnyx_search_quotes.pop(key, None)
    for number in numbers:
        _telnyx_search_quotes[(organization_id, number["phone_number"])] = {
            "expires_at": now + TELNYX_SEARCH_TTL_SECONDS,
            "country_code": country_code,
            "phone_number_type": phone_number_type,
            "cost": {
                "monthly_cost": number["monthly_cost"],
                "upfront_cost": number["upfront_cost"],
                "currency": number["currency"],
            },
        }
    return {"numbers": numbers, "quote_expires_in": TELNYX_SEARCH_TTL_SECONDS}


@app.post("/api/stripe/phone-checkout")
async def api_create_phone_checkout(request: Request):
    if os.getenv("TELNYX_NUMBER_PURCHASES_ENABLED", "false").lower() not in {"1", "true", "yes"}:
        raise HTTPException(status_code=503, detail="Phone number purchasing is currently disabled")
    organization_id, _ = _telnyx_workspace(request, require_owner=True)
    body = await request.json()
    phone_number = str(body.get("phone_number", "")).strip()
    if not re.fullmatch(r"\+[1-9][0-9]{7,14}", phone_number):
        raise HTTPException(status_code=400, detail="Invalid E.164 phone number")

    quote_key = (organization_id, phone_number)
    quote = _telnyx_search_quotes.get(quote_key)
    if not quote or quote["expires_at"] <= time.monotonic():
        _telnyx_search_quotes.pop(quote_key, None)
        raise HTTPException(status_code=409, detail="This search result expired. Search again before purchasing")
    try:
        monthly_amount_minor = int(
            (Decimal(quote["cost"]["monthly_cost"]) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Telnyx did not return a valid monthly price") from exc
    currency = str(quote["cost"]["currency"]).strip().lower()
    if monthly_amount_minor <= 0 or not re.fullmatch(r"[a-z]{3}", currency):
        raise HTTPException(status_code=422, detail="This number cannot be billed as a monthly subscription")

    import db

    if db.has_active_phone_checkout(organization_id):
        raise HTTPException(status_code=409, detail="This workspace already has an active phone subscription or checkout")
    pending = db.create_phone_subscription(
        {
            "organization_id": organization_id,
            "user_id": str(request.state.user.id),
            "phone_number": phone_number,
            "country_code": quote["country_code"],
            "phone_number_type": quote["phone_number_type"],
            "monthly_amount_minor": monthly_amount_minor,
            "currency": currency,
            "status": "pending_checkout",
        }
    )
    if not pending:
        raise HTTPException(status_code=503, detail="Billing database is not ready. Run the Stripe billing migration")

    base_url = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/") or str(request.base_url).rstrip("/")
    try:
        session = await stripe_billing.create_phone_subscription_checkout(
            order_id=pending["id"],
            organization_id=organization_id,
            phone_number=phone_number,
            monthly_amount_minor=monthly_amount_minor,
            currency=currency,
            customer_email=str(getattr(request.state.user, "email", "") or ""),
            success_url=f"{base_url}/dashboard?phone_checkout=success",
            cancel_url=f"{base_url}/dashboard?phone_checkout=cancelled",
        )
    except Exception as exc:
        logger.error("Stripe Checkout creation failed: %s", exc)
        db.update_phone_subscription(pending["id"], {"status": "checkout_failed", "error_message": str(exc)[:300]})
        raise HTTPException(status_code=502, detail="Unable to start Stripe Checkout") from exc

    updated = db.update_phone_subscription(
        pending["id"], {"stripe_checkout_session_id": session.id}, expected_status="pending_checkout"
    )
    if not updated:
        await stripe_billing.expire_checkout(session.id)
        raise HTTPException(status_code=503, detail="Unable to persist the Stripe Checkout session")
    _telnyx_search_quotes.pop(quote_key, None)
    return {"checkout_url": session.url}


@app.post("/api/stripe/webhook")
async def api_stripe_webhook(request: Request):
    payload = await request.body()
    signature = request.headers.get("Stripe-Signature", "")
    try:
        event = stripe_billing.verify_webhook(payload, signature)
    except Exception as exc:
        logger.warning("Rejected Stripe webhook: %s", exc)
        return JSONResponse({"error": "invalid_signature"}, status_code=400)

    if event["type"] == "checkout.session.expired":
        expired_session = event["data"]["object"]
        expired_order_id = str((expired_session.get("metadata") or {}).get("phone_order_id", ""))
        if expired_order_id:
            import db
            db.update_phone_subscription(
                expired_order_id, {"status": "checkout_expired"}, expected_status="pending_checkout"
            )
        return {"received": True}
    if event["type"] not in {"checkout.session.completed", "checkout.session.async_payment_succeeded"}:
        return {"received": True}
    session = event["data"]["object"]
    if session.get("payment_status") == "unpaid":
        return {"received": True}
    metadata = session.get("metadata") or {}
    order_id = str(metadata.get("phone_order_id", ""))
    if not order_id:
        return JSONResponse({"error": "missing_order_reference"}, status_code=400)

    import db

    order = db.get_phone_subscription(order_id)
    if not order:
        return JSONResponse({"error": "unknown_order"}, status_code=404)
    if order.get("stripe_checkout_session_id") != session.get("id"):
        return JSONResponse({"error": "checkout_mismatch"}, status_code=409)
    if order.get("status") == "active":
        return {"received": True, "status": "already_fulfilled"}

    subscription_id = str(session.get("subscription") or "")
    claimed = db.update_phone_subscription(
        order_id,
        {
            "status": "purchasing",
            "stripe_customer_id": str(session.get("customer") or ""),
            "stripe_subscription_id": subscription_id,
        },
        expected_status="pending_checkout",
    )
    if not claimed:
        return {"received": True, "status": "already_processing"}

    api_key = os.getenv("TELNYX_API_KEY", "").strip()
    try:
        available = await telnyx_numbers.search_available_numbers(
            api_key,
            country_code=order["country_code"],
            phone_number_type=order.get("phone_number_type") or "local",
            phone_number=order["phone_number"],
            limit=1,
        )
        if not any(item["phone_number"] == order["phone_number"] for item in available):
            raise telnyx_numbers.TelnyxAPIError("The selected number is no longer available", status_code=409)
        telnyx_order = await telnyx_numbers.create_number_order(
            api_key,
            phone_number=order["phone_number"],
            connection_id=os.getenv("TELNYX_CONNECTION_ID", "").strip(),
            customer_reference=f"workspace:{order['organization_id']}",
        )
    except telnyx_numbers.TelnyxAPIError as exc:
        if exc.uncertain:
            db.update_phone_subscription(
                order_id, {"status": "manual_review", "error_message": str(exc)[:300]}
            )
            logger.error("Telnyx result for paid phone order %s is uncertain: %s", order_id, exc)
            return {"received": True, "status": "manual_review"}
        refunded = await stripe_billing.cancel_and_refund_checkout(session["id"], subscription_id)
        status = "refunded" if refunded else "refund_required"
        db.update_phone_subscription(order_id, {"status": status, "error_message": str(exc)[:300]})
        logger.error("Paid phone order %s could not be fulfilled: %s", order_id, exc)
        return {"received": True, "status": status}
    except Exception as exc:
        refunded = await stripe_billing.cancel_and_refund_checkout(session["id"], subscription_id)
        status = "refunded" if refunded else "refund_required"
        db.update_phone_subscription(order_id, {"status": status, "error_message": str(exc)[:300]})
        logger.exception("Unexpected phone fulfillment failure for %s", order_id)
        return {"received": True, "status": status}

    saved = db.save_workspace_settings_for_organization(
        order["organization_id"],
        {
            "telnyx_outbound_number": telnyx_order["phone_number"],
            "telnyx_number_order_id": telnyx_order["id"],
            "telnyx_number_order_status": telnyx_order["status"],
            "stripe_phone_subscription_id": subscription_id,
        },
    )
    db.update_phone_subscription(
        order_id,
        {
            "status": "active" if saved else "active_settings_error",
            "telnyx_order_id": telnyx_order["id"],
        },
    )
    return {"received": True, "status": "active" if saved else "active_settings_error"}

@app.get("/api/logs")
async def api_get_logs(request: Request):
    import db
    try:
        logs = db.fetch_call_logs(limit=50, access_token=request.state.access_token)
        return logs
    except Exception as e:
        logger.error(f"Error fetching logs: {e}")
        return []

@app.get("/api/logs/{log_id}/transcript")
async def api_get_transcript(log_id: str, request: Request):
    import db
    try:
        from supabase import create_client
        supabase = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_KEY"])
        supabase.postgrest.auth(request.state.access_token)
        res = supabase.table("call_logs").select("*").eq("id", log_id).single().execute()
        data = res.data
        text = f"Call Log — {data.get('created_at', '')}\n"
        text += f"Phone: {data.get('phone_number', 'Unknown')}\n"
        text += f"Duration: {data.get('duration_seconds', 0)}s\n"
        text += f"Summary: {data.get('summary', '')}\n\n"
        text += "--- TRANSCRIPT ---\n"
        text += data.get("transcript", "No transcript available.")
        return PlainTextResponse(content=text, media_type="text/plain",
                                 headers={"Content-Disposition": f"attachment; filename=transcript_{log_id}.txt"})
    except Exception as e:
        return PlainTextResponse(content=f"Error: {e}", status_code=500)


@app.get("/api/logs/{log_id}/recording")
async def api_get_recording(log_id: str, request: Request):
    """Authorize access through call-log RLS, then issue a short-lived storage URL."""
    import db
    from urllib.parse import unquote, urlparse

    user_client = db.get_supabase(request.state.access_token)
    service_client = db.get_supabase()
    if not user_client or not service_client or not os.getenv("SUPABASE_SERVICE_ROLE_KEY"):
        raise HTTPException(status_code=503, detail="Private recordings require SUPABASE_SERVICE_ROLE_KEY")
    try:
        result = user_client.table("call_logs").select("recording_url").eq("id", log_id).single().execute()
        stored_value = (result.data or {}).get("recording_url", "")
        if not stored_value:
            raise HTTPException(status_code=404, detail="Recording not found")
        if "/call-recordings/" in stored_value:
            stored_value = unquote(urlparse(stored_value).path.split("/call-recordings/", 1)[1])
        signed = service_client.storage.from_("call-recordings").create_signed_url(stored_value.lstrip("/"), 300)
        signed_url = signed.get("signedURL") or signed.get("signedUrl")
        if not signed_url:
            raise RuntimeError("Storage did not return a signed URL")
        return RedirectResponse(signed_url, status_code=303, headers={"Cache-Control": "no-store"})
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(f"Recording access failed: {exc}")
        raise HTTPException(status_code=404, detail="Recording not found")

@app.get("/api/bookings")
async def api_get_bookings(request: Request):
    import db
    try:
        return db.fetch_bookings(access_token=request.state.access_token)
    except Exception as e:
        logger.error(f"Error fetching bookings: {e}")
        return []

@app.get("/api/stats")
async def api_get_stats(request: Request):
    import db
    try:
        return db.fetch_stats(access_token=request.state.access_token)
    except Exception as e:
        logger.error(f"Error fetching stats: {e}")
        return {"total_calls": 0, "total_bookings": 0, "avg_duration": 0, "booking_rate": 0}

@app.get("/api/contacts")
async def api_get_contacts(request: Request):
    """CRM endpoint — groups call_logs by phone number, deduplicates into contacts."""
    try:
        from supabase import create_client
        supabase = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_KEY"])
        supabase.postgrest.auth(request.state.access_token)
        res = supabase.table("call_logs") \
            .select("phone_number, caller_name, summary, created_at") \
            .order("created_at", desc=True) \
            .limit(500) \
            .execute()
        rows = res.data or []

        # Deduplicate by phone number
        contacts: dict = {}
        for r in rows:
            phone = r.get("phone_number") or "unknown"
            if phone not in contacts:
                contacts[phone] = {
                    "phone_number": phone,
                    "caller_name": r.get("caller_name") or "",
                    "total_calls": 0,
                    "last_seen": r.get("created_at"),
                    "is_booked": False,
                }
            c = contacts[phone]
            c["total_calls"] += 1
            # Use the most recent non-empty name
            if not c["caller_name"] and r.get("caller_name"):
                c["caller_name"] = r["caller_name"]
            # Mark booked if any call had a confirmed booking
            if r.get("summary") and "Confirmed" in r.get("summary", ""):
                c["is_booked"] = True

        return sorted(contacts.values(), key=lambda x: x["last_seen"] or "", reverse=True)
    except Exception as e:
        logger.error(f"Error fetching contacts: {e}")
        return []


_LANDING_PAGE_HTML_V1 = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta name="description" content="RapidX AI helps teams deploy intelligent multilingual voice agents that answer, qualify, and book customers around the clock.">
  <title>RapidX AI — Voice agents built for real business</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
  <style>
    :root{color-scheme:dark;--bg:#070707;--surface:#101010;--surface-2:#151515;--line:#292929;--line-strong:#3a3a3a;--text:#f5f5f5;--muted:#999;--orange:#ff6b1a;--orange-hi:#ff8342;--orange-soft:#ffb184;--green:#43d17d}
    *{box-sizing:border-box;margin:0;padding:0}html{scroll-behavior:smooth;background:var(--bg)}body{font-family:'Inter',system-ui,sans-serif;background:var(--bg);color:var(--text);line-height:1.5;-webkit-font-smoothing:antialiased;overflow-x:hidden}a{color:inherit;text-decoration:none}button,a{ -webkit-tap-highlight-color:transparent}.container{width:min(1160px,calc(100% - 40px));margin:0 auto}.icon{width:18px;height:18px;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round;flex:0 0 auto}
    .site-bg{position:fixed;inset:0;z-index:-2;background-image:linear-gradient(rgba(255,255,255,.017) 1px,transparent 1px),linear-gradient(90deg,rgba(255,255,255,.017) 1px,transparent 1px);background-size:32px 32px}.glow{position:fixed;z-index:-1;width:720px;height:720px;top:-430px;left:50%;transform:translateX(-50%);border-radius:50%;background:radial-gradient(circle,rgba(255,107,26,.16),transparent 68%);pointer-events:none}
    .nav-shell{position:fixed;top:0;left:0;right:0;z-index:50;padding:14px 0}.nav{height:62px;padding:0 14px 0 18px;display:flex;align-items:center;justify-content:space-between;border:1px solid rgba(255,255,255,.09);border-radius:12px;background:rgba(10,10,10,.78);backdrop-filter:blur(20px);box-shadow:0 16px 50px rgba(0,0,0,.25)}.brand{display:flex;align-items:center;gap:11px;font-weight:700;letter-spacing:-.025em}.brand-mark{width:34px;height:34px;display:grid;place-items:center;border-radius:9px;background:linear-gradient(145deg,var(--orange-hi),#ed4f08);color:#180b03;font-size:12px;font-weight:800;box-shadow:0 8px 24px rgba(255,107,26,.22),inset 0 1px rgba(255,255,255,.22)}.nav-links{display:flex;align-items:center;gap:30px;color:#a4a4a4;font-size:13px;font-weight:500}.nav-links a{transition:color .18s}.nav-links a:hover{color:#fff}.nav-actions{display:flex;align-items:center;gap:8px}
    .btn{min-height:42px;padding:0 17px;border:1px solid transparent;border-radius:8px;display:inline-flex;align-items:center;justify-content:center;gap:8px;font-size:13px;font-weight:650;transition:transform .18s,background .18s,border-color .18s,color .18s,box-shadow .18s}.btn:hover{transform:translateY(-1px)}.btn-primary{background:var(--orange);color:#180b03;box-shadow:0 10px 25px rgba(255,107,26,.16)}.btn-primary:hover{background:var(--orange-hi);box-shadow:0 13px 32px rgba(255,107,26,.24)}.btn-secondary{background:#151515;border-color:#303030;color:#ddd}.btn-secondary:hover{background:#1b1b1b;border-color:#4a4a4a;color:#fff}.btn-quiet{color:#bbb}.btn-quiet:hover{color:#fff}
    .hero{min-height:860px;padding:190px 0 90px;text-align:center;position:relative}.eyebrow{display:inline-flex;align-items:center;gap:9px;padding:7px 11px;border:1px solid rgba(255,107,26,.25);border-radius:99px;background:rgba(255,107,26,.07);color:var(--orange-soft);font-size:11px;font-weight:700;letter-spacing:.1em;text-transform:uppercase}.eyebrow-dot{width:6px;height:6px;border-radius:50%;background:var(--orange);box-shadow:0 0 12px var(--orange)}.hero h1{max-width:920px;margin:26px auto 0;font-size:clamp(48px,7.2vw,88px);line-height:.99;letter-spacing:-.07em;font-weight:650}.hero h1 span{background:linear-gradient(95deg,var(--orange-hi),var(--orange-soft));-webkit-background-clip:text;background-clip:text;color:transparent}.hero-copy{max-width:660px;margin:26px auto 0;color:#a1a1a1;font-size:17px;line-height:1.75}.hero-actions{display:flex;justify-content:center;gap:10px;margin-top:32px}.hero-actions .btn{min-height:50px;padding:0 22px;font-size:14px}.microcopy{display:flex;justify-content:center;gap:20px;margin-top:18px;color:#707070;font-size:11px}.microcopy span{display:flex;align-items:center;gap:6px}.microcopy .icon{width:13px;height:13px;color:#888}
    .product-wrap{position:relative;width:min(1040px,100%);margin:76px auto 0;padding:1px;border-radius:16px;background:linear-gradient(135deg,rgba(255,107,26,.6),rgba(255,255,255,.06) 35%,rgba(255,255,255,.03));box-shadow:0 45px 110px rgba(0,0,0,.58),0 0 80px rgba(255,107,26,.055)}.product{height:440px;display:grid;grid-template-columns:190px 1fr;overflow:hidden;border-radius:15px;background:#0a0a0a}.mini-side{padding:20px 14px;border-right:1px solid #232323;background:#0c0c0c}.mini-brand{display:flex;align-items:center;gap:8px;padding:0 5px 18px;border-bottom:1px solid #222;font-size:11px;font-weight:700}.mini-brand .brand-mark{width:26px;height:26px;border-radius:7px;font-size:9px}.mini-nav{padding-top:14px}.mini-link{height:34px;padding:0 9px;margin:3px 0;display:flex;align-items:center;gap:9px;border-radius:7px;color:#777;font-size:10px}.mini-link.active{color:#fff;background:rgba(255,107,26,.11);border:1px solid rgba(255,107,26,.16)}.mini-link .icon{width:13px;height:13px}.mini-link.active .icon{color:var(--orange)}.mini-main{padding:24px;background-image:radial-gradient(circle at 90% 0,rgba(255,107,26,.055),transparent 30%)}.mini-top{display:flex;align-items:center;justify-content:space-between;margin-bottom:22px}.mini-title strong{display:block;font-size:15px}.mini-title span{font-size:9px;color:#777}.live-pill{display:flex;align-items:center;gap:6px;padding:6px 9px;border:1px solid #292929;border-radius:7px;color:#aaa;font-size:9px}.live-pill i{width:5px;height:5px;border-radius:50%;background:var(--green);box-shadow:0 0 8px var(--green)}.metric-row{display:grid;grid-template-columns:repeat(4,1fr);gap:9px}.metric{padding:14px;border:1px solid #272727;border-radius:8px;background:#111}.metric label{display:block;color:#777;font-size:8px;text-transform:uppercase;letter-spacing:.08em}.metric b{display:block;margin-top:8px;font-size:20px;letter-spacing:-.04em}.metric small{color:#666;font-size:8px}.chart-card{margin-top:10px;padding:15px;border:1px solid #272727;border-radius:8px;background:#101010}.chart-head{display:flex;justify-content:space-between;align-items:center}.chart-head span{font-size:9px;font-weight:600}.chart-head small{color:#666;font-size:8px}.chart{width:100%;height:105px;margin-top:12px;overflow:visible}.chart-grid{stroke:#242424;stroke-width:1}.chart-line{fill:none;stroke:var(--orange);stroke-width:2}.chart-area{fill:url(#areaFill)}.chart-dot{fill:var(--orange);stroke:#111;stroke-width:3}.call-row{display:grid;grid-template-columns:1.1fr .8fr .6fr .8fr;align-items:center;margin-top:10px;padding:11px 13px;border:1px solid #242424;border-radius:7px;color:#8a8a8a;font-size:8px}.call-row strong{color:#ddd;font-weight:600}.status{display:inline-flex;width:max-content;padding:3px 7px;border-radius:99px;background:rgba(67,209,125,.1);color:#5ee28f}
    .trusted{padding:72px 0;border-top:1px solid #1d1d1d;border-bottom:1px solid #1d1d1d;text-align:center}.trusted p{color:#646464;font-size:10px;font-weight:700;letter-spacing:.12em;text-transform:uppercase}.logo-row{display:flex;align-items:center;justify-content:center;flex-wrap:wrap;gap:clamp(28px,6vw,72px);margin-top:28px;color:#858585}.logo-word{display:flex;align-items:center;gap:9px;font-size:15px;font-weight:650;letter-spacing:-.02em}.logo-word .icon{width:19px;height:19px}
    .section{padding:124px 0}.section-head{max-width:650px;margin-bottom:52px}.kicker{color:var(--orange);font-size:11px;font-weight:700;letter-spacing:.12em;text-transform:uppercase}.section h2{margin-top:13px;font-size:clamp(35px,5vw,54px);line-height:1.08;letter-spacing:-.055em;font-weight:620}.section-head p{margin-top:18px;color:var(--muted);font-size:15px;line-height:1.75}.feature-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:12px}.feature{position:relative;min-height:260px;padding:27px;border:1px solid var(--line);border-radius:11px;background:rgba(16,16,16,.8);overflow:hidden;transition:transform .2s,border-color .2s,background .2s}.feature:hover{transform:translateY(-4px);border-color:#444;background:#131313}.feature-icon{width:42px;height:42px;display:grid;place-items:center;border:1px solid rgba(255,107,26,.2);border-radius:9px;background:rgba(255,107,26,.075);color:var(--orange)}.feature-icon .icon{width:20px;height:20px}.feature h3{margin-top:30px;font-size:17px;letter-spacing:-.025em}.feature p{margin-top:10px;color:#888;font-size:13px;line-height:1.7}.feature-num{position:absolute;right:20px;top:18px;color:#292929;font-size:46px;font-weight:700;letter-spacing:-.07em}
    .workflow{border-top:1px solid #1d1d1d;border-bottom:1px solid #1d1d1d;background:rgba(10,10,10,.72)}.steps{display:grid;grid-template-columns:repeat(3,1fr);border:1px solid var(--line);border-radius:11px;overflow:hidden}.step{padding:28px;min-height:220px;background:#101010}.step+.step{border-left:1px solid var(--line)}.step-top{display:flex;align-items:center;justify-content:space-between}.step-index{color:var(--orange);font-family:monospace;font-size:11px}.step .icon{color:#676767}.step h3{margin-top:42px;font-size:18px}.step p{margin-top:10px;color:#838383;font-size:13px;line-height:1.7}
    .split{display:grid;grid-template-columns:.9fr 1.1fr;gap:70px;align-items:center}.voice-panel{position:relative;min-height:440px;display:grid;place-items:center;border:1px solid var(--line);border-radius:13px;background:radial-gradient(circle at center,rgba(255,107,26,.09),transparent 45%),#0e0e0e;overflow:hidden}.voice-panel:before,.voice-panel:after{content:"";position:absolute;border:1px solid rgba(255,107,26,.13);border-radius:50%}.voice-panel:before{width:285px;height:285px}.voice-panel:after{width:360px;height:360px}.voice-core{position:relative;z-index:2;width:150px;height:150px;display:grid;place-items:center;border-radius:50%;background:linear-gradient(145deg,#ff7d38,#e64b06);box-shadow:0 0 0 12px rgba(255,107,26,.08),0 0 70px rgba(255,107,26,.22)}.voice-core .icon{width:44px;height:44px;color:#1a0b03}.wave{position:absolute;z-index:3;bottom:36px;display:flex;gap:5px;align-items:center;height:34px}.wave i{display:block;width:3px;border-radius:9px;background:var(--orange);animation:wave 1.1s ease-in-out infinite}.wave i:nth-child(1),.wave i:nth-child(7){height:8px}.wave i:nth-child(2),.wave i:nth-child(6){height:16px;animation-delay:.1s}.wave i:nth-child(3),.wave i:nth-child(5){height:26px;animation-delay:.2s}.wave i:nth-child(4){height:34px;animation-delay:.3s}@keyframes wave{50%{transform:scaleY(.45);opacity:.55}}.check-list{margin-top:30px;display:grid;gap:15px}.check{display:flex;align-items:flex-start;gap:11px;color:#aaa;font-size:13px}.check .icon{width:17px;height:17px;margin-top:1px;color:var(--orange)}
    .cta{padding:45px 0 110px}.cta-box{position:relative;overflow:hidden;padding:76px 30px;text-align:center;border:1px solid rgba(255,107,26,.25);border-radius:14px;background:linear-gradient(145deg,rgba(255,107,26,.105),rgba(16,16,16,.96) 45%)}.cta-box:before{content:"";position:absolute;inset:-250px auto auto 50%;width:500px;height:500px;transform:translateX(-50%);border-radius:50%;background:radial-gradient(circle,rgba(255,107,26,.17),transparent 68%)}.cta-box>*{position:relative}.cta-box h2{max-width:710px;margin:0 auto;font-size:clamp(34px,5vw,56px);line-height:1.06;letter-spacing:-.055em}.cta-box p{max-width:540px;margin:18px auto 0;color:#999;font-size:15px}.cta-box .hero-actions{margin-top:28px}
    footer{padding:32px 0;border-top:1px solid #202020}.footer-row{display:flex;align-items:center;justify-content:space-between;color:#666;font-size:11px}.footer-links{display:flex;gap:22px}.footer-links a:hover{color:#aaa}
    .reveal{opacity:0;transform:translateY(18px);transition:opacity .65s ease,transform .65s ease}.reveal.visible{opacity:1;transform:none}
    @media(max-width:900px){.nav-links{display:none}.product{grid-template-columns:150px 1fr}.metric-row{grid-template-columns:1fr 1fr}.product{height:500px}.feature-grid{grid-template-columns:1fr 1fr}.feature:last-child{grid-column:1/-1}.split{grid-template-columns:1fr;gap:45px}.steps{grid-template-columns:1fr}.step+.step{border-left:0;border-top:1px solid var(--line)}}
    @media(max-width:620px){.container{width:min(100% - 24px,1160px)}.nav-shell{padding:8px 0}.nav{height:56px;padding:0 8px 0 12px}.nav-actions .btn-quiet{display:none}.brand-mark{width:31px;height:31px}.hero{padding-top:150px;min-height:auto}.hero h1{font-size:48px}.hero-copy{font-size:15px}.hero-actions{flex-direction:column}.hero-actions .btn{width:100%}.microcopy{gap:10px;flex-wrap:wrap}.product-wrap{margin-top:55px}.product{height:430px;display:block}.mini-side{display:none}.mini-main{padding:17px}.metric-row{grid-template-columns:1fr 1fr}.chart-card{padding:12px}.call-row{grid-template-columns:1fr .7fr .7fr}.call-row span:nth-child(3){display:none}.trusted{margin-top:70px;padding:54px 0}.section{padding:90px 0}.feature-grid{grid-template-columns:1fr}.feature:last-child{grid-column:auto}.feature{min-height:230px}.section-head{margin-bottom:34px}.voice-panel{min-height:360px}.voice-panel:after{width:310px;height:310px}.footer-row{align-items:flex-start;gap:20px;flex-direction:column}.cta-box{padding:58px 20px}}
    @media(prefers-reduced-motion:reduce){html{scroll-behavior:auto}.reveal{opacity:1;transform:none;transition:none}.wave i{animation:none}}
  </style>
</head>
<body>
  <div class="site-bg"></div><div class="glow"></div>
  <header class="nav-shell"><div class="container"><nav class="nav" aria-label="Primary navigation">
    <a class="brand" href="/"><span class="brand-mark">RX</span><span>RapidX AI</span></a>
    <div class="nav-links"><a href="#platform">Platform</a><a href="#capabilities">Capabilities</a><a href="#how-it-works">How it works</a></div>
    <div class="nav-actions"><a class="btn btn-quiet" href="/login">Sign in</a><a class="btn btn-primary" href="/signup">Start building <svg class="icon" viewBox="0 0 24 24"><path d="M5 12h14M13 6l6 6-6 6"/></svg></a></div>
  </nav></div></header>

  <main>
    <section class="hero"><div class="container">
      <div class="eyebrow"><span class="eyebrow-dot"></span>AI voice infrastructure for modern teams</div>
      <h1>Every call answered.<br><span>Every opportunity captured.</span></h1>
      <p class="hero-copy">Deploy intelligent, multilingual voice agents that answer questions, qualify leads, and book appointments—naturally, reliably, and around the clock.</p>
      <div class="hero-actions"><a class="btn btn-primary" href="/signup">Build your first agent <svg class="icon" viewBox="0 0 24 24"><path d="M5 12h14M13 6l6 6-6 6"/></svg></a><a class="btn btn-secondary" href="#platform"><svg class="icon" viewBox="0 0 24 24"><path d="M8 5v14l11-7z"/></svg>See the platform</a></div>
      <div class="microcopy"><span><svg class="icon" viewBox="0 0 24 24"><path d="m5 12 4 4L19 6"/></svg>No credit card</span><span><svg class="icon" viewBox="0 0 24 24"><path d="m5 12 4 4L19 6"/></svg>Launch in minutes</span><span><svg class="icon" viewBox="0 0 24 24"><path d="m5 12 4 4L19 6"/></svg>Built for multilingual teams</span></div>

      <div class="product-wrap reveal" id="platform"><div class="product">
        <aside class="mini-side"><div class="mini-brand"><span class="brand-mark">RX</span>RapidX AI</div><div class="mini-nav">
          <div class="mini-link active"><svg class="icon" viewBox="0 0 24 24"><rect x="3" y="3" width="7" height="9" rx="1"/><rect x="14" y="3" width="7" height="5" rx="1"/><rect x="14" y="12" width="7" height="9" rx="1"/><rect x="3" y="16" width="7" height="5" rx="1"/></svg>Overview</div>
          <div class="mini-link"><svg class="icon" viewBox="0 0 24 24"><rect x="4" y="7" width="16" height="12" rx="3"/><path d="M12 3v4M8 12h.01M16 12h.01"/></svg>Agent</div>
          <div class="mini-link"><svg class="icon" viewBox="0 0 24 24"><path d="M22 16.9v3a2 2 0 0 1-2.2 2 19.8 19.8 0 0 1-8.6-3.1 19.5 19.5 0 0 1-6-6A19.8 19.8 0 0 1 2.1 4.2 2 2 0 0 1 4.1 2h3a2 2 0 0 1 2 1.7"/></svg>Call logs</div>
          <div class="mini-link"><svg class="icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18"/></svg>Languages</div>
        </div></aside>
        <div class="mini-main"><div class="mini-top"><div class="mini-title"><strong>Agent overview</strong><span>Monitor every customer conversation</span></div><div class="live-pill"><i></i>Agent online</div></div>
          <div class="metric-row"><div class="metric"><label>Total calls</label><b>1,284</b><small>+18% this month</small></div><div class="metric"><label>Bookings</label><b>347</b><small>Qualified outcomes</small></div><div class="metric"><label>Avg. duration</label><b>2:46</b><small>Minutes per call</small></div><div class="metric"><label>Conversion</label><b>27%</b><small>+4.2% vs last month</small></div></div>
          <div class="chart-card"><div class="chart-head"><span>Conversation volume</span><small>Last 30 days</small></div><svg class="chart" viewBox="0 0 700 120" preserveAspectRatio="none"><defs><linearGradient id="areaFill" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#ff6b1a" stop-opacity=".25"/><stop offset="1" stop-color="#ff6b1a" stop-opacity="0"/></linearGradient></defs><path class="chart-grid" d="M0 20H700M0 60H700M0 100H700"/><path class="chart-area" d="M0 97 C70 91 80 72 145 76 S220 53 280 61 S370 34 425 45 S510 22 560 31 S645 14 700 17 V120H0Z"/><path class="chart-line" d="M0 97 C70 91 80 72 145 76 S220 53 280 61 S370 34 425 45 S510 22 560 31 S645 14 700 17"/><circle class="chart-dot" cx="700" cy="17" r="5"/></svg></div>
          <div class="call-row"><strong>+91 98••• 4210</strong><span>2m 18s</span><span>Hindi</span><span class="status">Booked</span></div>
        </div>
      </div></div>
    </div></section>

    <section class="trusted"><div class="container"><p>Built on reliable infrastructure your team can trust</p><div class="logo-row"><span class="logo-word"><svg class="icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M8 12h8M12 8v8"/></svg>OpenAI</span><span class="logo-word"><svg class="icon" viewBox="0 0 24 24"><path d="M4 17V7l4 3V7l4 3V4l8 6v7H4z"/></svg>LiveKit</span><span class="logo-word"><svg class="icon" viewBox="0 0 24 24"><path d="M5 19V9l7-5 7 5v10M9 19v-6h6v6"/></svg>Supabase</span><span class="logo-word"><svg class="icon" viewBox="0 0 24 24"><path d="M4 6h16v12H4zM8 10h8M8 14h5"/></svg>Cal.com</span></div></div></section>

    <section class="section" id="capabilities"><div class="container"><div class="section-head reveal"><div class="kicker">One focused workspace</div><h2>Everything your voice operation needs.</h2><p>From the first hello to the booked meeting, RapidX AI gives your team one place to build, operate, and improve customer conversations.</p></div><div class="feature-grid">
      <article class="feature reveal"><span class="feature-num">01</span><div class="feature-icon"><svg class="icon" viewBox="0 0 24 24"><rect x="9" y="3" width="6" height="12" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3M8 21h8"/></svg></div><h3>Natural voice agents</h3><p>Low-latency conversations with interruption handling, thoughtful pacing, and voices customers actually enjoy speaking with.</p></article>
      <article class="feature reveal"><span class="feature-num">02</span><div class="feature-icon"><svg class="icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/></svg></div><h3>Multilingual by design</h3><p>Serve customers across Hindi, English, Tamil, Telugu, and more with automatic language detection and local voices.</p></article>
      <article class="feature reveal"><span class="feature-num">03</span><div class="feature-icon"><svg class="icon" viewBox="0 0 24 24"><rect x="3" y="5" width="18" height="16" rx="2"/><path d="M16 3v4M8 3v4M3 10h18M8 15l2 2 4-4"/></svg></div><h3>Appointments that convert</h3><p>Check real-time availability, book qualified callers directly into your calendar, and capture every outcome automatically.</p></article>
      <article class="feature reveal"><span class="feature-num">04</span><div class="feature-icon"><svg class="icon" viewBox="0 0 24 24"><path d="M4 19V9M10 19V5M16 19v-7M22 19V3"/></svg></div><h3>Live performance insights</h3><p>Track volume, duration, booking rate, summaries, transcripts, and recordings without stitching together separate tools.</p></article>
      <article class="feature reveal"><span class="feature-num">05</span><div class="feature-icon"><svg class="icon" viewBox="0 0 24 24"><path d="M20 13c0 5-3.5 8-8 8s-8-3-8-8V5l8-3 8 3v8z"/><path d="m8 12 3 3 5-6"/></svg></div><h3>Secure customer data</h3><p>Workspace-isolated settings, protected credentials, authenticated access, and controlled links keep your operation private.</p></article>
      <article class="feature reveal"><span class="feature-num">06</span><div class="feature-icon"><svg class="icon" viewBox="0 0 24 24"><path d="M8 4h8M9 2h6v4H9zM6 7h12v14H6zM9 11h6M9 15h4"/></svg></div><h3>Built-in CRM context</h3><p>Remember every caller, understand their history, and give your team the context to follow up with confidence.</p></article>
    </div></div></section>

    <section class="section workflow" id="how-it-works"><div class="container"><div class="section-head reveal"><div class="kicker">From idea to live calls</div><h2>Launch in three clear steps.</h2></div><div class="steps reveal">
      <article class="step"><div class="step-top"><span class="step-index">STEP 01</span><svg class="icon" viewBox="0 0 24 24"><path d="M4 20h4l11-11-4-4L4 16v4zM13 7l4 4"/></svg></div><h3>Shape the conversation</h3><p>Define your agent's role, opening line, business knowledge, and the outcomes it should drive.</p></article>
      <article class="step"><div class="step-top"><span class="step-index">STEP 02</span><svg class="icon" viewBox="0 0 24 24"><path d="M4 10v4M8 6v12M12 3v18M16 7v10M20 10v4"/></svg></div><h3>Choose voice and language</h3><p>Select the model, voice personality, and language preset that best fits your customers.</p></article>
      <article class="step"><div class="step-top"><span class="step-index">STEP 03</span><svg class="icon" viewBox="0 0 24 24"><path d="M5 12h14M13 6l6 6-6 6"/></svg></div><h3>Connect and go live</h3><p>Test in the browser, connect telephony, then monitor every conversation from your dashboard.</p></article>
    </div></div></section>

    <section class="section"><div class="container"><div class="split"><div class="reveal"><div class="kicker">Conversations without borders</div><h2>Speak your customer's language.</h2><p class="hero-copy" style="margin:20px 0 0;font-size:15px">RapidX AI adapts to multilingual conversations so your business can feel local at every scale.</p><div class="check-list"><div class="check"><svg class="icon" viewBox="0 0 24 24"><path d="m5 12 4 4L19 6"/></svg><span>Automatic language detection from the first response</span></div><div class="check"><svg class="icon" viewBox="0 0 24 24"><path d="m5 12 4 4L19 6"/></svg><span>Natural Indian language voices and Hinglish support</span></div><div class="check"><svg class="icon" viewBox="0 0 24 24"><path d="m5 12 4 4L19 6"/></svg><span>Consistent business logic across every language</span></div></div></div><div class="voice-panel reveal"><div class="voice-core"><svg class="icon" viewBox="0 0 24 24"><rect x="9" y="3" width="6" height="12" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3M8 21h8"/></svg></div><div class="wave"><i></i><i></i><i></i><i></i><i></i><i></i><i></i></div></div></div></div></section>

    <section class="cta"><div class="container"><div class="cta-box reveal"><h2>Your next customer is already calling.</h2><p>Give every conversation the speed, consistency, and attention it deserves with RapidX AI.</p><div class="hero-actions"><a class="btn btn-primary" href="/signup">Create your voice agent <svg class="icon" viewBox="0 0 24 24"><path d="M5 12h14M13 6l6 6-6 6"/></svg></a><a class="btn btn-secondary" href="/login">Sign in to dashboard</a></div></div></div></section>
  </main>
  <footer><div class="container"><div class="footer-row"><a class="brand" href="/"><span class="brand-mark">RX</span><span>RapidX AI</span></a><span>Intelligent conversations, measurable outcomes.</span><div class="footer-links"><a href="/login">Sign in</a><a href="/signup">Get started</a></div></div></div></footer>
  <script>
    const observer=new IntersectionObserver(entries=>entries.forEach(entry=>{if(entry.isIntersecting){entry.target.classList.add('visible');observer.unobserve(entry.target)}}),{threshold:.12});
    document.querySelectorAll('.reveal').forEach(element=>observer.observe(element));
  </script>
</body>
</html>"""


LANDING_PAGE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta name="description" content="RapidX AI is the operating layer for multilingual voice agents that answer, qualify, and book customers in real time.">
  <title>RapidX AI — Realtime voice agents for business</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet">
  <style>
    :root{color-scheme:dark;--black:#050505;--ink:#0a0a0a;--panel:#101010;--panel-2:#151515;--line:#292929;--line-hi:#414141;--white:#f4f2ed;--muted:#969696;--dim:#626262;--orange:#ff6b1a;--orange-hi:#ff8648;--orange-pale:#ffc09c;--green:#57dc88;--mono:'JetBrains Mono',monospace}
    *{box-sizing:border-box;margin:0;padding:0}html{scroll-behavior:smooth;background:var(--black)}body{font-family:'Inter',sans-serif;background:var(--black);color:var(--white);-webkit-font-smoothing:antialiased;overflow-x:hidden}a{color:inherit;text-decoration:none}button{font:inherit;color:inherit}.wrap{width:min(1440px,calc(100% - 48px));margin:auto}.icon{width:18px;height:18px;fill:none;stroke:currentColor;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round;flex:0 0 auto}.mono{font-family:var(--mono)}
    .grid-bg{position:fixed;inset:0;z-index:-2;background-image:linear-gradient(rgba(255,255,255,.022) 1px,transparent 1px),linear-gradient(90deg,rgba(255,255,255,.022) 1px,transparent 1px);background-size:40px 40px;mask-image:linear-gradient(to bottom,#000 0,transparent 80%)}.ambient{position:absolute;z-index:-1;top:-380px;right:-240px;width:900px;height:900px;border-radius:50%;background:radial-gradient(circle,rgba(255,107,26,.12),transparent 68%);pointer-events:none}
    header{height:78px;border-bottom:1px solid var(--line);background:rgba(5,5,5,.88);backdrop-filter:blur(18px);position:sticky;top:0;z-index:50}.nav{height:100%;display:grid;grid-template-columns:260px 1fr auto;align-items:center}.brand{height:100%;display:flex;align-items:center;gap:11px;border-right:1px solid var(--line);font-size:16px;font-weight:700;letter-spacing:-.03em}.mark{width:36px;height:36px;display:grid;place-items:center;border-radius:3px;background:var(--orange);color:#1c0b02;font-family:var(--mono);font-size:12px;font-weight:700}.nav-links{display:flex;align-items:center;height:100%;padding-left:30px;gap:30px;color:#a1a1a1;font-family:var(--mono);font-size:11px;text-transform:uppercase;letter-spacing:.045em}.nav-links a:hover{color:var(--orange)}.nav-actions{display:flex;gap:8px}.button{min-height:42px;padding:0 16px;border:1px solid var(--line-hi);display:inline-flex;align-items:center;justify-content:center;gap:9px;background:#121212;font-family:var(--mono);font-size:11px;font-weight:600;text-transform:uppercase;letter-spacing:.035em;cursor:pointer;transition:background .16s,border-color .16s,color .16s,transform .16s}.button:hover{transform:translateY(-1px);background:#181818;border-color:#666}.button.primary{border-color:var(--orange);background:var(--orange);color:#1a0901}.button.primary:hover{background:var(--orange-hi)}.button.ghost{background:transparent;border-color:transparent;color:#aaa}.button .icon{width:15px;height:15px}
    .hero{position:relative;min-height:790px;border-bottom:1px solid var(--line)}.hero-grid{display:grid;grid-template-columns:minmax(0,1.18fr) minmax(460px,.82fr);min-height:712px}.hero-copy{padding:82px 64px 68px 0;border-right:1px solid var(--line);display:flex;flex-direction:column;justify-content:space-between}.mode{width:max-content;display:grid;grid-template-columns:1fr 1fr;border:1px solid var(--line);font-family:var(--mono);font-size:10px;text-transform:uppercase}.mode span{padding:8px 13px;color:#686868}.mode .active{background:var(--orange);color:#1a0901}.hero h1{max-width:820px;margin-top:34px;font-size:clamp(58px,7.4vw,112px);font-weight:600;line-height:.91;letter-spacing:-.075em}.hero h1 em{display:block;color:var(--orange);font-style:normal}.hero-lede{max-width:730px;margin-top:34px;color:#aaa;font-size:17px;line-height:1.68}.hero-actions{display:flex;gap:9px;margin-top:32px}.hero-actions .button{min-height:48px;padding:0 20px}.hero-meta{display:grid;grid-template-columns:repeat(3,1fr);margin-top:54px;border-top:1px solid var(--line)}.hero-meta div{padding:17px 16px 0 0}.hero-meta div+div{padding-left:18px;border-left:1px solid var(--line)}.hero-meta label{display:block;color:var(--dim);font-family:var(--mono);font-size:9px;text-transform:uppercase;letter-spacing:.07em}.hero-meta strong{display:block;margin-top:7px;font-family:var(--mono);font-size:12px;font-weight:500}
    .hero-machine{position:relative;display:flex;flex-direction:column;background:#090909;overflow:hidden}.terminal-head{height:45px;display:flex;align-items:center;justify-content:space-between;padding:0 15px;border-bottom:1px solid var(--line);color:#727272;font-family:var(--mono);font-size:9px;text-transform:uppercase}.terminal-head span:first-child{display:flex;align-items:center;gap:8px}.terminal-head i{width:6px;height:6px;border-radius:50%;background:var(--green);box-shadow:0 0 10px var(--green)}.pipeline{padding:34px 26px;flex:1}.signal{height:70px;display:flex;align-items:center;gap:4px;padding:0 14px;border:1px solid var(--line);background:#0d0d0d}.signal i{width:3px;height:var(--h);background:var(--orange);opacity:var(--o,.9);animation:pulsebar 1.4s ease-in-out infinite;animation-delay:var(--d,0s)}@keyframes pulsebar{50%{height:8px;opacity:.4}}.pipeline-label{display:flex;justify-content:space-between;margin:13px 0 22px;color:#666;font-family:var(--mono);font-size:9px}.nodes{position:relative;display:grid;gap:9px}.nodes:before{content:"";position:absolute;left:19px;top:20px;bottom:20px;width:1px;background:var(--line)}.node{position:relative;display:grid;grid-template-columns:38px 1fr auto;align-items:center;gap:12px;min-height:66px;padding:10px 13px 10px 0;border:1px solid var(--line);background:#0d0d0d}.node-index{position:relative;z-index:2;height:100%;display:grid;place-items:center;background:#0d0d0d;color:var(--orange);font-family:var(--mono);font-size:9px}.node strong{display:block;font-family:var(--mono);font-size:10px;font-weight:500}.node small{display:block;margin-top:4px;color:#666;font-size:9px}.node-state{padding:4px 6px;border:1px solid #303030;color:#777;font-family:var(--mono);font-size:8px;text-transform:uppercase}.node-state.live{color:var(--orange);border-color:rgba(255,107,26,.38);background:rgba(255,107,26,.06)}.terminal-foot{display:grid;grid-template-columns:1fr 1fr;border-top:1px solid var(--line)}.terminal-stat{padding:16px}.terminal-stat+.terminal-stat{border-left:1px solid var(--line)}.terminal-stat label{display:block;color:#606060;font-family:var(--mono);font-size:8px;text-transform:uppercase}.terminal-stat b{display:block;margin-top:6px;font-family:var(--mono);font-size:18px;font-weight:500}.channel-strip{height:78px;display:grid;grid-template-columns:240px repeat(4,1fr);align-items:center;border-top:1px solid var(--line)}.channel-label{height:100%;display:flex;align-items:center;border-right:1px solid var(--line);font-family:var(--mono);font-size:10px;color:#777;text-transform:uppercase}.channel{height:100%;display:flex;align-items:center;justify-content:center;gap:9px;border-right:1px solid var(--line);color:#888;font-family:var(--mono);font-size:10px;text-transform:uppercase}.channel.active{color:var(--orange)}
    .proof{border-bottom:1px solid var(--line)}.proof-row{height:120px;display:grid;grid-template-columns:260px 1fr;align-items:center}.proof-title{height:100%;display:flex;align-items:center;border-right:1px solid var(--line);color:#6c6c6c;font-family:var(--mono);font-size:9px;line-height:1.6;text-transform:uppercase}.stack{display:flex;justify-content:space-around;align-items:center;padding-left:28px;color:#898989}.stack span{display:flex;align-items:center;gap:9px;font-size:13px;font-weight:600}.stack .icon{width:18px}
    .story{border-bottom:1px solid var(--line)}.story-grid{display:grid;grid-template-columns:260px 1fr}.rail{padding:72px 28px 72px 0;border-right:1px solid var(--line);font-family:var(--mono);font-size:10px;color:var(--orange);text-transform:uppercase;letter-spacing:.06em}.story-main{padding:70px 0 86px 64px}.story-head{display:grid;grid-template-columns:minmax(0,740px) 1fr;gap:54px;align-items:end}.story h2{font-size:clamp(42px,5.2vw,76px);font-weight:600;line-height:.98;letter-spacing:-.065em}.story-head p{max-width:410px;color:#929292;font-size:14px;line-height:1.72}.latency{margin-top:56px;border:1px solid var(--line)}.latency-head{display:grid;grid-template-columns:1fr auto;padding:14px 16px;border-bottom:1px solid var(--line);font-family:var(--mono);font-size:9px;text-transform:uppercase}.latency-head span:last-child{color:var(--orange)}.budget{position:relative;height:210px;padding:28px 20px}.budget-line{position:absolute;left:20px;right:20px;top:104px;height:1px;background:#303030}.budget-line:after{content:"CONVERSATION FLOW";position:absolute;right:0;top:-18px;color:#565656;font-family:var(--mono);font-size:8px}.hops{position:relative;z-index:2;height:100%;display:grid;grid-template-columns:repeat(5,1fr);align-items:center}.hop{display:grid;place-items:center;text-align:center}.hop-dot{width:44px;height:44px;display:grid;place-items:center;border:1px solid #3a3a3a;background:#0d0d0d;color:#777}.hop.active .hop-dot{border-color:var(--orange);color:var(--orange);box-shadow:0 0 24px rgba(255,107,26,.09)}.hop .icon{width:16px}.hop strong{margin-top:12px;font-family:var(--mono);font-size:9px;font-weight:500;text-transform:uppercase}.hop small{margin-top:5px;color:#5d5d5d;font-family:var(--mono);font-size:8px}.latency-foot{display:grid;grid-template-columns:repeat(3,1fr);border-top:1px solid var(--line)}.latency-foot div{padding:16px}.latency-foot div+div{border-left:1px solid var(--line)}.latency-foot label{display:block;color:#5d5d5d;font-family:var(--mono);font-size:8px;text-transform:uppercase}.latency-foot b{display:block;margin-top:6px;font-family:var(--mono);font-size:13px;font-weight:500}
    .composer{display:grid;grid-template-columns:340px 1fr;margin-top:55px;border:1px solid var(--line);min-height:470px}.use-cases{border-right:1px solid var(--line)}.panel-title{height:46px;display:flex;align-items:center;padding:0 15px;border-bottom:1px solid var(--line);color:#6d6d6d;font-family:var(--mono);font-size:9px;text-transform:uppercase}.case{width:100%;height:61px;padding:0 15px;border:0;border-bottom:1px solid #222;background:transparent;display:flex;align-items:center;justify-content:space-between;text-align:left;color:#777;font-family:var(--mono);font-size:10px;cursor:pointer}.case:hover{color:#bbb;background:#0d0d0d}.case.active{color:#171009;background:var(--orange)}.case .icon{width:14px}.composition{display:grid;grid-template-rows:auto 1fr auto}.blocks{padding:24px;display:grid;grid-template-columns:repeat(3,1fr);gap:9px;align-content:start}.block{min-height:86px;padding:13px;border:1px solid #303030;background:#0c0c0c;transition:border-color .2s,opacity .2s}.block.on{border-color:rgba(255,107,26,.5);background:rgba(255,107,26,.055)}.block small{color:#595959;font-family:var(--mono);font-size:8px;text-transform:uppercase}.block strong{display:block;margin-top:13px;font-family:var(--mono);font-size:10px;font-weight:500}.block.on strong{color:var(--orange-pale)}.result{display:grid;grid-template-columns:repeat(3,1fr);border-top:1px solid var(--line)}.result div{padding:15px}.result div+div{border-left:1px solid var(--line)}.result label{display:block;color:#5f5f5f;font-family:var(--mono);font-size:8px;text-transform:uppercase}.result b{display:block;margin-top:6px;font-family:var(--mono);font-size:13px;font-weight:500}
    .control{display:grid;grid-template-columns:1.15fr .85fr;margin-top:54px;border:1px solid var(--line);min-height:480px}.dash{padding:22px;border-right:1px solid var(--line);background:#0b0b0b}.dash-top{display:flex;justify-content:space-between;align-items:center;margin-bottom:20px}.dash-top strong{font-size:13px}.online{display:flex;align-items:center;gap:7px;color:#777;font-family:var(--mono);font-size:8px;text-transform:uppercase}.online i{width:5px;height:5px;border-radius:50%;background:var(--green)}.metrics{display:grid;grid-template-columns:repeat(4,1fr);gap:7px}.metric{padding:13px;border:1px solid #272727;background:#101010}.metric label{display:block;color:#626262;font-family:var(--mono);font-size:7px;text-transform:uppercase}.metric b{display:block;margin-top:10px;font-family:var(--mono);font-size:18px;font-weight:500}.calls{margin-top:8px;border:1px solid #272727}.call-head,.call{display:grid;grid-template-columns:1.2fr .8fr .7fr .7fr;padding:11px 12px;font-family:var(--mono);font-size:8px}.call-head{color:#5e5e5e;text-transform:uppercase;background:#141414}.call{border-top:1px solid #222;color:#8d8d8d}.call strong{color:#d2d2d2;font-weight:500}.booked{color:var(--green)}.config{background:#0d0d0d}.config-body{padding:22px}.field{margin-bottom:18px}.field label{display:block;margin-bottom:7px;color:#686868;font-family:var(--mono);font-size:8px;text-transform:uppercase}.input{min-height:42px;padding:11px;border:1px solid #303030;background:#090909;color:#a9a9a9;font-family:var(--mono);font-size:9px;line-height:1.6}.input.multiline{height:126px}.config .button{width:100%;margin-top:2px}
    .language-grid{display:grid;grid-template-columns:repeat(5,1fr);margin-top:54px;border-top:1px solid var(--line);border-left:1px solid var(--line)}.language{min-height:160px;padding:18px;border-right:1px solid var(--line);border-bottom:1px solid var(--line);display:flex;flex-direction:column;justify-content:space-between;background:#0b0b0b;transition:background .18s,color .18s}.language:hover{background:var(--orange);color:#180a02}.language-code{color:#666;font-family:var(--mono);font-size:9px}.language:hover .language-code{color:#6e2a09}.language strong{font-size:14px;font-weight:600}.language small{display:block;margin-top:4px;color:#6f6f6f;font-size:10px}.language:hover small{color:#7b310e}.language.auto{background:rgba(255,107,26,.075)}.language.auto .language-code,.language.auto strong{color:var(--orange)}.language.auto:hover .language-code,.language.auto:hover strong{color:#180a02}
    .final{border-bottom:1px solid var(--line)}.final-grid{display:grid;grid-template-columns:260px 1fr}.final-rail{border-right:1px solid var(--line);padding:72px 28px 72px 0;color:var(--orange);font-family:var(--mono);font-size:10px;text-transform:uppercase}.final-main{padding:84px 0 95px 64px}.final h2{max-width:1000px;font-size:clamp(52px,7vw,100px);font-weight:600;line-height:.93;letter-spacing:-.075em}.final p{max-width:640px;margin-top:27px;color:#909090;font-size:16px;line-height:1.7}.final .hero-actions{margin-top:34px}
    footer{min-height:190px}.footer-grid{display:grid;grid-template-columns:260px 1fr;height:100%}.footer-brand{padding-top:34px;border-right:1px solid var(--line)}.footer-main{padding:34px 0 30px 64px;display:flex;justify-content:space-between;align-items:flex-start;color:#676767;font-family:var(--mono);font-size:9px;text-transform:uppercase}.footer-links{display:flex;gap:24px}.footer-links a:hover{color:var(--orange)}
    .reveal{opacity:0;transform:translateY(16px);transition:opacity .6s ease,transform .6s ease}.reveal.show{opacity:1;transform:none}
    @media(max-width:1050px){.nav{grid-template-columns:210px 1fr auto}.nav-links{gap:16px;padding-left:20px}.hero-grid{grid-template-columns:1fr}.hero-copy{border-right:0}.hero-machine{border-top:1px solid var(--line);min-height:600px}.channel-strip{grid-template-columns:210px repeat(4,1fr)}.story-grid,.final-grid,.footer-grid{grid-template-columns:210px 1fr}.story-main,.final-main,.footer-main{padding-left:38px}.story-head{grid-template-columns:1fr}.composer{grid-template-columns:280px 1fr}.language-grid{grid-template-columns:repeat(3,1fr)}}
    @media(max-width:760px){.wrap{width:calc(100% - 24px)}header{height:64px}.nav{grid-template-columns:1fr auto}.brand{border-right:0}.nav-links,.nav-actions .ghost{display:none}.mark{width:32px;height:32px}.nav-actions .button{min-height:38px;padding:0 11px}.hero{min-height:0}.hero-grid{min-height:0}.hero-copy{padding:64px 0 48px}.hero h1{font-size:58px}.hero-lede{font-size:15px}.hero-actions{flex-direction:column}.hero-actions .button{width:100%}.hero-meta{grid-template-columns:1fr}.hero-meta div+div{padding-left:0;border-left:0}.hero-meta div{padding:14px 0;border-bottom:1px solid var(--line)}.hero-machine{min-height:590px}.pipeline{padding:24px 14px}.channel-strip{height:auto;grid-template-columns:1fr 1fr}.channel-label{display:none}.channel{height:56px;border-bottom:1px solid var(--line)}.proof-row{height:auto;grid-template-columns:1fr}.proof-title{padding:24px 0;border-right:0;border-bottom:1px solid var(--line)}.stack{padding:28px 0;display:grid;grid-template-columns:1fr 1fr;gap:25px}.story-grid,.final-grid,.footer-grid{display:block}.rail,.final-rail{padding:48px 0 16px;border-right:0}.story-main,.final-main{padding:20px 0 65px}.story-head{gap:18px}.story h2{font-size:48px}.latency{margin-top:34px;overflow-x:auto}.budget{min-width:650px}.latency-foot{min-width:650px}.composer{grid-template-columns:1fr;margin-top:34px}.use-cases{border-right:0;border-bottom:1px solid var(--line)}.case:not(.active){display:none}.blocks{grid-template-columns:1fr 1fr;padding:14px}.result{grid-template-columns:1fr}.result div+div{border-left:0;border-top:1px solid var(--line)}.control{grid-template-columns:1fr;margin-top:34px}.dash{border-right:0;border-bottom:1px solid var(--line);padding:14px;overflow:auto}.metrics,.calls{min-width:570px}.language-grid{grid-template-columns:1fr 1fr;margin-top:34px}.language{min-height:130px}.final h2{font-size:58px}.final .hero-actions{flex-direction:column}.final .button{width:100%}.footer-brand{padding:28px 0;border-right:0}.footer-main{padding:0 0 30px;gap:25px;flex-direction:column}.footer-links{flex-wrap:wrap}}
    @media(max-width:430px){.hero h1,.final h2{font-size:48px}.mode{width:100%}.mode span{text-align:center}.language-grid{grid-template-columns:1fr}.stack{grid-template-columns:1fr}.blocks{grid-template-columns:1fr}}
    @media(prefers-reduced-motion:reduce){html{scroll-behavior:auto}.reveal{opacity:1;transform:none;transition:none}.signal i{animation:none}}
  </style>
</head>
<body>
  <div class="grid-bg"></div><div class="ambient"></div>
  <header><div class="wrap nav"><a class="brand" href="/"><span class="mark">RX</span><span>RapidX AI</span></a><nav class="nav-links" aria-label="Main navigation"><a href="#speed">Performance</a><a href="#compose">Platform</a><a href="#control">Control</a><a href="#languages">Languages</a></nav><div class="nav-actions"><a class="button ghost" href="/login">Log in</a><a class="button primary" href="/signup">Get started <svg class="icon" viewBox="0 0 24 24"><path d="M5 12h14M13 6l6 6-6 6"/></svg></a></div></div></header>

  <main>
    <section class="hero"><div class="wrap"><div class="hero-grid"><div class="hero-copy"><div><div class="mode"><span class="active">Human</span><span>Machine</span></div><h1>Infrastructure for <em>conversations that convert.</em></h1><p class="hero-lede">One operating layer for multilingual voice agents. Answer every call, qualify every lead, and turn customer intent into booked outcomes—in real time.</p><div class="hero-actions"><a class="button primary" href="/signup">Build your agent <svg class="icon" viewBox="0 0 24 24"><path d="M5 12h14M13 6l6 6-6 6"/></svg></a><a class="button" href="#compose">Explore the stack</a></div></div><div class="hero-meta"><div><label>Conversation</label><strong>Streaming, low-latency</strong></div><div><label>Coverage</label><strong>10+ language modes</strong></div><div><label>Outcome</label><strong>Calls → qualified bookings</strong></div></div></div>
      <div class="hero-machine"><div class="terminal-head"><span><i></i>LIVE CONVERSATION PIPELINE</span><span>SESSION / 0X84A</span></div><div class="pipeline"><div class="signal" aria-label="Animated voice signal"><i style="--h:8px;--d:.1s"></i><i style="--h:18px;--d:.2s"></i><i style="--h:32px;--d:.3s"></i><i style="--h:46px;--d:.4s"></i><i style="--h:26px;--d:.5s"></i><i style="--h:54px;--d:.6s"></i><i style="--h:38px;--d:.7s"></i><i style="--h:20px;--d:.8s"></i><i style="--h:42px;--d:.9s"></i><i style="--h:24px;--d:1s"></i><i style="--h:12px;--d:1.1s"></i><i style="--h:34px;--d:1.2s"></i><i style="--h:50px;--d:1.3s"></i><i style="--h:22px;--d:1.4s"></i><i style="--h:10px;--d:1.5s"></i></div><div class="pipeline-label"><span>INPUT / CALLER</span><span>AUDIO STREAM</span></div><div class="nodes"><div class="node"><span class="node-index">01</span><div><strong>LISTEN</strong><small>Speech recognition + endpointing</small></div><span class="node-state live">streaming</span></div><div class="node"><span class="node-index">02</span><div><strong>REASON</strong><small>Business instructions + caller context</small></div><span class="node-state">active</span></div><div class="node"><span class="node-index">03</span><div><strong>ACT</strong><small>Calendar, CRM, qualification</small></div><span class="node-state">ready</span></div><div class="node"><span class="node-index">04</span><div><strong>SPEAK</strong><small>Natural multilingual voice</small></div><span class="node-state live">output</span></div></div></div><div class="terminal-foot"><div class="terminal-stat"><label>Agent state</label><b>ONLINE</b></div><div class="terminal-stat"><label>Current intent</label><b>BOOKING</b></div></div></div></div>
      <div class="channel-strip"><div class="channel-label">One agent / every touchpoint</div><div class="channel active"><svg class="icon" viewBox="0 0 24 24"><path d="M22 16.9v3a2 2 0 0 1-2.2 2 19.8 19.8 0 0 1-8.6-3.1 19.5 19.5 0 0 1-6-6A19.8 19.8 0 0 1 2.1 4.2 2 2 0 0 1 4.1 2h3"/></svg>Voice</div><div class="channel"><svg class="icon" viewBox="0 0 24 24"><path d="M21 15a4 4 0 0 1-4 4H8l-5 3V7a4 4 0 0 1 4-4h10a4 4 0 0 1 4 4z"/></svg>Web demo</div><div class="channel"><svg class="icon" viewBox="0 0 24 24"><rect x="3" y="5" width="18" height="16" rx="2"/><path d="M3 10h18"/></svg>Calendar</div><div class="channel"><svg class="icon" viewBox="0 0 24 24"><path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8"/></svg>CRM</div></div>
    </div></section>

    <section class="proof"><div class="wrap proof-row"><div class="proof-title">Powered by a production-ready<br>AI and realtime stack</div><div class="stack"><span><svg class="icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M8 12h8M12 8v8"/></svg>OpenAI</span><span><svg class="icon" viewBox="0 0 24 24"><path d="M4 17V7l4 3V7l4 3V4l8 6v7H4z"/></svg>LiveKit</span><span><svg class="icon" viewBox="0 0 24 24"><path d="M5 19V9l7-5 7 5v10M9 19v-6h6v6"/></svg>Supabase</span><span><svg class="icon" viewBox="0 0 24 24"><path d="M4 6h16v12H4zM8 10h8M8 14h5"/></svg>Cal.com</span></div></div></section>

    <section class="story" id="speed"><div class="wrap story-grid"><aside class="rail">01 — Performance</aside><div class="story-main"><div class="story-head reveal"><h2>A natural turn leaves no room for friction.</h2><p>Voice AI is a chain of time-sensitive decisions. RapidX keeps listening, reasoning, business actions, and speech inside one coordinated path so the conversation keeps moving.</p></div><div class="latency reveal"><div class="latency-head"><span>Realtime agent path / one coordinated workflow</span><span>Streaming end to end</span></div><div class="budget"><div class="budget-line"></div><div class="hops"><div class="hop active"><div class="hop-dot"><svg class="icon" viewBox="0 0 24 24"><path d="M4 10v4M8 6v12M12 3v18M16 7v10M20 10v4"/></svg></div><strong>Caller</strong><small>audio in</small></div><div class="hop"><div class="hop-dot"><svg class="icon" viewBox="0 0 24 24"><rect x="9" y="3" width="6" height="12" rx="3"/><path d="M5 11a7 7 0 0 0 14 0"/></svg></div><strong>Understand</strong><small>speech → text</small></div><div class="hop active"><div class="hop-dot"><svg class="icon" viewBox="0 0 24 24"><rect x="4" y="7" width="16" height="12" rx="3"/><path d="M12 3v4M8 12h.01M16 12h.01"/></svg></div><strong>Reason</strong><small>instructions</small></div><div class="hop"><div class="hop-dot"><svg class="icon" viewBox="0 0 24 24"><rect x="3" y="5" width="18" height="16" rx="2"/><path d="M3 10h18"/></svg></div><strong>Act</strong><small>book + record</small></div><div class="hop active"><div class="hop-dot"><svg class="icon" viewBox="0 0 24 24"><path d="M11 5 6 9H2v6h4l5 4V5zM15 9a4 4 0 0 1 0 6"/></svg></div><strong>Respond</strong><small>voice out</small></div></div></div><div class="latency-foot"><div><label>Endpointing</label><b>Configurable</b></div><div><label>Turn handling</label><b>Interruptible</b></div><div><label>Conversation state</label><b>Continuous</b></div></div></div></div></div></section>

    <section class="story" id="compose"><div class="wrap story-grid"><aside class="rail">02 — Composition</aside><div class="story-main"><div class="story-head reveal"><h2>One agent. Every business action.</h2><p>Compose a voice workflow from the capabilities your business needs. The same operating layer adapts from lead qualification to service and appointment booking.</p></div><div class="composer reveal"><div class="use-cases"><div class="panel-title">Choose a workflow</div><button class="case active" data-case="booking">Appointment booking <svg class="icon" viewBox="0 0 24 24"><path d="M5 12h14M13 6l6 6-6 6"/></svg></button><button class="case" data-case="qualification">Lead qualification <svg class="icon" viewBox="0 0 24 24"><path d="M5 12h14M13 6l6 6-6 6"/></svg></button><button class="case" data-case="support">Customer support <svg class="icon" viewBox="0 0 24 24"><path d="M5 12h14M13 6l6 6-6 6"/></svg></button><button class="case" data-case="followup">Customer follow-up <svg class="icon" viewBox="0 0 24 24"><path d="M5 12h14M13 6l6 6-6 6"/></svg></button></div><div class="composition"><div class="panel-title">Capabilities composed</div><div class="blocks" id="blocks"><div class="block on" data-block="voice"><small>01 / Input</small><strong>Realtime voice</strong></div><div class="block on" data-block="language"><small>02 / Locale</small><strong>Language detection</strong></div><div class="block on" data-block="prompt"><small>03 / Brain</small><strong>Business prompt</strong></div><div class="block on" data-block="calendar"><small>04 / Action</small><strong>Calendar tools</strong></div><div class="block on" data-block="crm"><small>05 / Memory</small><strong>CRM context</strong></div><div class="block on" data-block="summary"><small>06 / Output</small><strong>Summary + transcript</strong></div></div><div class="result"><div><label>Capabilities active</label><b id="active-count">6 / 6</b></div><div><label>Primary outcome</label><b id="outcome">BOOKING</b></div><div><label>Workspace</label><b>ONE CONTROL PLANE</b></div></div></div></div></div></div></section>

    <section class="story" id="control"><div class="wrap story-grid"><aside class="rail">03 — Control</aside><div class="story-main"><div class="story-head reveal"><h2>Operate every conversation from one view.</h2><p>Configure your agent, monitor live outcomes, inspect call history, and improve performance without moving between disconnected systems.</p></div><div class="control reveal"><div class="dash"><div class="dash-top"><strong>Conversation overview</strong><span class="online"><i></i>Agent online</span></div><div class="metrics"><div class="metric"><label>Total calls</label><b>1,284</b></div><div class="metric"><label>Bookings</label><b>347</b></div><div class="metric"><label>Avg. duration</label><b>2:46</b></div><div class="metric"><label>Conversion</label><b>27%</b></div></div><div class="calls"><div class="call-head"><span>Caller</span><span>Duration</span><span>Language</span><span>Outcome</span></div><div class="call"><strong>+91 98••• 4210</strong><span>2m 18s</span><span>Hindi</span><span class="booked">Booked</span></div><div class="call"><strong>+91 87••• 1054</strong><span>4m 02s</span><span>Hinglish</span><span>Complete</span></div><div class="call"><strong>+91 76••• 8842</strong><span>1m 47s</span><span>English</span><span class="booked">Booked</span></div><div class="call"><strong>+91 99••• 2371</strong><span>3m 11s</span><span>Gujarati</span><span>Complete</span></div></div></div><div class="config"><div class="panel-title">Agent configuration</div><div class="config-body"><div class="field"><label>Opening line</label><div class="input">Namaste! How can I help you today?</div></div><div class="field"><label>Agent instructions</label><div class="input multiline">You are a helpful business assistant. Understand the caller's goal, answer clearly, and offer to schedule a suitable appointment when relevant.</div></div><div class="field"><label>Language preset</label><div class="input">Multilingual / auto-detect</div></div><a class="button primary" href="/signup">Configure your agent</a></div></div></div></div></div></section>

    <section class="story" id="languages"><div class="wrap story-grid"><aside class="rail">04 — Language</aside><div class="story-main"><div class="story-head reveal"><h2>Local voice. Consistent business logic.</h2><p>Meet customers in the language they prefer while preserving the same qualification rules, tools, and outcomes across every call.</p></div><div class="language-grid reveal"><div class="language auto"><span class="language-code">AUTO / DETECT</span><div><strong>Multilingual</strong><small>Adapts from the first response</small></div></div><div class="language"><span class="language-code">HI-IN</span><div><strong>Hindi</strong><small>हिन्दी</small></div></div><div class="language"><span class="language-code">EN-IN</span><div><strong>English</strong><small>India</small></div></div><div class="language"><span class="language-code">TA-IN</span><div><strong>Tamil</strong><small>தமிழ்</small></div></div><div class="language"><span class="language-code">TE-IN</span><div><strong>Telugu</strong><small>తెలుగు</small></div></div><div class="language"><span class="language-code">GU-IN</span><div><strong>Gujarati</strong><small>ગુજરાતી</small></div></div><div class="language"><span class="language-code">BN-IN</span><div><strong>Bengali</strong><small>বাংলা</small></div></div><div class="language"><span class="language-code">MR-IN</span><div><strong>Marathi</strong><small>मराठी</small></div></div><div class="language"><span class="language-code">KN-IN</span><div><strong>Kannada</strong><small>ಕನ್ನಡ</small></div></div><div class="language"><span class="language-code">ML-IN</span><div><strong>Malayalam</strong><small>മലയാളം</small></div></div></div></div></div></section>

    <section class="final"><div class="wrap final-grid"><aside class="final-rail">05 — Build</aside><div class="final-main reveal"><h2>Your next customer is already calling.</h2><p>Give every conversation the speed, consistency, and attention it deserves. Configure your agent, test it in the browser, and start turning calls into measurable outcomes.</p><div class="hero-actions"><a class="button primary" href="/signup">Build your first agent <svg class="icon" viewBox="0 0 24 24"><path d="M5 12h14M13 6l6 6-6 6"/></svg></a><a class="button" href="/login">Open dashboard</a></div></div></div></section>
  </main>

  <footer><div class="wrap footer-grid"><div class="footer-brand"><a class="brand" href="/"><span class="mark">RX</span><span>RapidX AI</span></a></div><div class="footer-main"><span>Realtime voice agents for measurable business outcomes.</span><div class="footer-links"><a href="#speed">Performance</a><a href="#compose">Platform</a><a href="/login">Log in</a><a href="/signup">Get started</a></div><span>© 2026 RapidX AI</span></div></div></footer>
  <script>
    const revealObserver=new IntersectionObserver(entries=>entries.forEach(entry=>{if(entry.isIntersecting){entry.target.classList.add('show');revealObserver.unobserve(entry.target)}}),{threshold:.12});
    document.querySelectorAll('.reveal').forEach(element=>revealObserver.observe(element));
    const compositions={
      booking:{on:['voice','language','prompt','calendar','crm','summary'],outcome:'BOOKING'},
      qualification:{on:['voice','language','prompt','crm','summary'],outcome:'QUALIFIED LEAD'},
      support:{on:['voice','language','prompt','crm','summary'],outcome:'RESOLUTION'},
      followup:{on:['voice','language','prompt','calendar','crm','summary'],outcome:'FOLLOW-UP'}
    };
    document.querySelectorAll('.case').forEach(button=>button.addEventListener('click',()=>{
      document.querySelectorAll('.case').forEach(item=>item.classList.remove('active'));button.classList.add('active');
      const config=compositions[button.dataset.case];document.querySelectorAll('.block').forEach(block=>block.classList.toggle('on',config.on.includes(block.dataset.block)));
      document.getElementById('active-count').textContent=`${config.on.length} / 6`;document.getElementById('outcome').textContent=config.outcome;
    }));
  </script>
</body>
</html>"""


DEMO_PAGE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>AI Voice Demo — RapidX AI</title>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600;700&display=swap" rel="stylesheet">
  <style>
    *{box-sizing:border-box;margin:0;padding:0}
    :root{color-scheme:dark;--bg:#070707;--card:#111;--line:#2b2b2b;--text:#f5f5f5;--muted:#969696;--orange:#ff6b1a}
    body{font-family:'Inter',sans-serif;background-color:var(--bg);background-image:radial-gradient(circle at 50% 10%,rgba(255,107,26,.12),transparent 34%),linear-gradient(rgba(255,255,255,.018) 1px,transparent 1px),linear-gradient(90deg,rgba(255,255,255,.018) 1px,transparent 1px);background-size:auto,28px 28px,28px 28px;color:var(--text);display:flex;align-items:center;justify-content:center;min-height:100vh;flex-direction:column;gap:24px;padding:24px}
    .card{position:relative;overflow:hidden;background:rgba(17,17,17,.94);border:1px solid var(--line);border-radius:14px;padding:42px;max-width:440px;width:100%;text-align:center;box-shadow:0 28px 80px rgba(0,0,0,.5)}
    .card:before{content:"";position:absolute;inset:0 0 auto;height:2px;background:linear-gradient(90deg,transparent,var(--orange),transparent)}
    h1{font-size:22px;font-weight:700;margin-bottom:6px}
    .sub{color:var(--muted);font-size:13px;margin-bottom:28px}
    .avatar{width:80px;height:80px;border-radius:50%;background:linear-gradient(145deg,#ff7d38,#f4510b);box-shadow:0 12px 34px rgba(255,107,26,.22),inset 0 1px rgba(255,255,255,.2);display:flex;align-items:center;justify-content:center;font-size:36px;margin:0 auto 24px}
    .avatar svg{width:34px;height:34px;fill:none;stroke:#160a03;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
    .btn{width:100%;padding:14px;border-radius:9px;font-size:15px;font-weight:650;cursor:pointer;border:none;transition:transform .18s,background .18s,box-shadow .18s}
    .btn svg{width:17px;height:17px;margin-right:7px;fill:none;stroke:currentColor;stroke-width:1.9;stroke-linecap:round;stroke-linejoin:round;vertical-align:-3px}
    .btn-start{background:var(--orange);color:#160a03}
    .btn-start:hover{background:#ff7d38;transform:translateY(-1px);box-shadow:0 12px 28px rgba(255,107,26,.25)}
    .btn-end{background:#ef4444;color:#fff;display:none}
    .btn-end:hover{background:#dc2626}
    .btn-audio{background:#202020;border:1px solid #333;color:#fff;display:none;margin-top:10px}
    #status{font-size:13px;color:var(--muted);margin-top:16px;min-height:20px}
    .pulse{display:inline-block;width:8px;height:8px;border-radius:50%;background:#22c55e;margin-right:6px;animation:pulse 1.5s infinite}
    @keyframes pulse{0%,100%{box-shadow:0 0 4px #22c55e}50%{box-shadow:0 0 12px #22c55e}}
    .vol-bar{display:flex;gap:3px;align-items:flex-end;justify-content:center;height:32px;margin-top:12px;display:none}
    .vol-bar span{width:4px;background:var(--orange);border-radius:2px;transition:height 0.1s}
    @media(max-width:480px){.card{padding:34px 24px}}
  </style>
</head>
<body>
  <div class="card">
    <div class="avatar"><svg viewBox="0 0 24 24" aria-hidden="true"><rect x="9" y="3" width="6" height="12" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3M8 21h8"/></svg></div>
    <h1>Talk to Aryan</h1>
    <div class="sub">AI-powered multilingual consultant · RapidX AI</div>
    <button class="btn btn-start" id="startBtn" onclick="startCall()"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M22 16.9v3a2 2 0 0 1-2.2 2 19.8 19.8 0 0 1-8.6-3.1 19.5 19.5 0 0 1-6-6 19.8 19.8 0 0 1-3.1-8.6A2 2 0 0 1 4.1 2h3a2 2 0 0 1 2 1.7c.1 1 .4 1.9.7 2.8a2 2 0 0 1-.4 2.1L8.1 9.9a16 16 0 0 0 6 6l1.3-1.3a2 2 0 0 1 2.1-.4c.9.3 1.8.6 2.8.7A2 2 0 0 1 22 16.9z"/></svg>Start Demo Call</button>
    <button class="btn btn-end" id="endBtn" onclick="endCall()"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M10.7 13.3a16 16 0 0 0 3.4 2.6l1.3-1.3a2 2 0 0 1 2.1-.4c.9.3 1.8.6 2.8.7A2 2 0 0 1 22 16.9v3a2 2 0 0 1-2.2 2 19.8 19.8 0 0 1-8.6-3.1 19.5 19.5 0 0 1-6-6 19.8 19.8 0 0 1-3.1-8.6A2 2 0 0 1 4.1 2h3a2 2 0 0 1 2 1.7c.1.9.3 1.7.6 2.5M3 3l18 18"/></svg>End Call</button>
    <button class="btn btn-audio" id="audioBtn" onclick="enableAudio()"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M11 5 6 9H2v6h4l5 4V5zM15.5 8.5a5 5 0 0 1 0 7M18 6a8.5 8.5 0 0 1 0 12"/></svg>Enable Audio</button>
    <div id="status">Click to start a live voice demo</div>
    <div class="vol-bar" id="volBar">
      <span id="b1" style="height:8px"></span><span id="b2" style="height:14px"></span>
      <span id="b3" style="height:20px"></span><span id="b4" style="height:14px"></span>
      <span id="b5" style="height:8px"></span>
    </div>
  </div>
  <script src="https://cdn.jsdelivr.net/npm/livekit-client/dist/livekit-client.umd.min.js"></script>
  <script>
    let room;
    const remoteAudioElements = new Set();

    function trackDetails(publication, participant, track) {
      return {
        participant: participant?.identity || 'unknown',
        kind: track?.kind || publication?.kind || 'unknown',
        name: track?.name || publication?.trackName || 'unknown',
        sid: track?.sid || publication?.trackSid || 'unknown',
        subscribed: publication?.isSubscribed ?? Boolean(track),
        muted: publication?.isMuted ?? track?.isMuted ?? false,
      };
    }

    function setupRoomAudio(activeRoom) {
      activeRoom.on(LivekitClient.RoomEvent.ParticipantConnected, participant => {
        console.info('[CLIENT] Participant connected', {identity: participant.identity});
      });

      activeRoom.on(LivekitClient.RoomEvent.TrackPublished, (publication, participant) => {
        console.info('[CLIENT] Track published', trackDetails(publication, participant));
      });

      activeRoom.on(LivekitClient.RoomEvent.TrackSubscribed, (track, publication, participant) => {
        console.info('[CLIENT] Track subscribed', trackDetails(publication, participant, track));
        if (track.kind !== LivekitClient.Track.Kind.Audio) return;
        const audioElement = track.attach();
        audioElement.autoplay = true;
        audioElement.playsInline = true;
        remoteAudioElements.add(audioElement);
        document.body.appendChild(audioElement);
        const playback = audioElement.play();
        if (playback) {
          playback.then(() => {
            console.info('[CLIENT] Audio playback started', trackDetails(publication, participant, track));
          }).catch(error => {
            console.error('[CLIENT] Audio playback failed', error);
            document.getElementById('audioBtn').style.display = 'block';
          });
        }
      });

      activeRoom.on(LivekitClient.RoomEvent.TrackUnsubscribed, (track, publication, participant) => {
        console.info('[CLIENT] Track unsubscribed', trackDetails(publication, participant, track));
        track.detach().forEach(element => {
          remoteAudioElements.delete(element);
          element.remove();
        });
      });

      activeRoom.on(LivekitClient.RoomEvent.TrackMuted, (publication, participant) => {
        console.info('[CLIENT] Track muted', trackDetails(publication, participant));
      });

      activeRoom.on(LivekitClient.RoomEvent.TrackUnmuted, (publication, participant) => {
        console.info('[CLIENT] Track unmuted', trackDetails(publication, participant));
      });

      activeRoom.on(LivekitClient.RoomEvent.AudioPlaybackStatusChanged, () => {
        console.info('[CLIENT] Audio playback status', {canPlaybackAudio: activeRoom.canPlaybackAudio});
        document.getElementById('audioBtn').style.display =
          activeRoom.canPlaybackAudio ? 'none' : 'block';
      });
    }

    async function enableAudio() {
      if (!room) return;
      try {
        await room.startAudio();
        document.getElementById('audioBtn').style.display = 'none';
      } catch (e) {
        setStatus('Browser blocked audio playback. Allow sound for this site and try again.');
      }
    }

    async function startCall() {
      document.getElementById('status').textContent = 'Connecting...';
      document.getElementById('startBtn').disabled = true;
      try {
        const res = await fetch('/api/demo-token' + location.search).then(r => r.json());
        if (res.error) throw new Error(res.error);
        room = new LivekitClient.Room();
        setupRoomAudio(room);
        await room.connect(res.url, res.token, {autoSubscribe: true});
        await enableAudio();
        await room.localParticipant.setMicrophoneEnabled(true);
        document.getElementById('startBtn').style.display = 'none';
        document.getElementById('endBtn').style.display = 'block';
        document.getElementById('volBar').style.display = 'flex';
        setStatus('<span class="pulse"></span>Connected — speak now!');
        animateBars();
      } catch(e) {
        setStatus('Unable to connect — ' + e.message);
        document.getElementById('startBtn').disabled = false;
      }
    }
    async function endCall() {
      if (room) { await room.disconnect(); room = null; }
      remoteAudioElements.forEach(element => element.remove());
      remoteAudioElements.clear();
      document.getElementById('startBtn').style.display = 'block';
      document.getElementById('startBtn').disabled = false;
      document.getElementById('endBtn').style.display = 'none';
      document.getElementById('audioBtn').style.display = 'none';
      document.getElementById('volBar').style.display = 'none';
      setStatus('Call ended. Click to start again.');
    }
    function setStatus(html) { document.getElementById('status').innerHTML = html; }
    function animateBars() {
      if (!room) return;
      ['b1','b2','b3','b4','b5'].forEach(id => {
        document.getElementById(id).style.height = (4 + Math.random()*24) + 'px';
      });
      setTimeout(animateBars, 150);
    }
  </script>
</body>
</html>"""


# ── Outbound Calls ────────────────────────────────────────────────────────────

# ── Demo Link ─────────────────────────────────────────────────────────────────

@app.post("/api/demo-links")
async def api_create_demo_link(request: Request):
    import db
    organization_id = db.get_user_organization(request.state.access_token)
    if not organization_id:
        raise HTTPException(status_code=503, detail="Private workspace is not provisioned")
    token = auth.create_demo_share(
        str(request.state.user.id),
        organization_id=organization_id,
        expires_minutes=60,
    )
    base_url = str(request.base_url).rstrip("/")
    return {"url": f"{base_url}/demo?share={token}", "expires_in": 3600}

@app.get("/api/demo-token")
async def api_demo_token(request: Request):
    """Generate a LiveKit room + access token for browser-based demo call."""
    claims = auth.verify_demo_share(request.query_params.get("share", ""))
    if not claims or not claims.get("org"):
        return JSONResponse({"error": "Invalid or expired demo link"}, status_code=403)
    config = read_config(organization_id=claims["org"])
    try:
        from datetime import timedelta
        from livekit.api import AccessToken, VideoGrants
        import random
        room_name = f"demo-{random.randint(10000,99999)}"
        api_key    = config.get("livekit_api_key") or os.environ.get("LIVEKIT_API_KEY","")
        api_secret = config.get("livekit_api_secret") or os.environ.get("LIVEKIT_API_SECRET","")
        livekit_url = config.get("livekit_url") or os.environ.get("LIVEKIT_URL","")

        token = AccessToken(api_key, api_secret) \
            .with_identity("demo-user") \
            .with_name("Demo Caller") \
            .with_grants(VideoGrants(room_join=True, room=room_name)) \
            .with_ttl(timedelta(hours=1)) \
            .to_jwt()

        # Also dispatch the agent into the room
        import json as _json
        from livekit import api as lkapi
        lk = lkapi.LiveKitAPI(url=livekit_url, api_key=api_key, api_secret=api_secret)
        await lk.agent_dispatch.create_dispatch(
            lkapi.CreateAgentDispatchRequest(
                agent_name="outbound-caller",
                room=room_name,
                metadata=_json.dumps({
                    "phone_number": "demo",
                    "is_demo": True,
                    "organization_id": claims["org"],
                }),
            )
        )
        await lk.aclose()
        return {"token": token, "room": room_name, "url": livekit_url}
    except Exception as e:
        logger.error(f"Demo token error: {e}")
        return JSONResponse({"error": "Unable to start demo call"}, status_code=502)

@app.get("/demo", response_class=HTMLResponse)
async def get_demo_page(request: Request):
    """Browser-based demo call page using LiveKit JS SDK."""
    if not auth.verify_demo_share(request.query_params.get("share", "")):
        return HTMLResponse("<h1>Demo link is invalid or expired.</h1>", status_code=403)
    return HTMLResponse(content=DEMO_PAGE_HTML, headers={"Referrer-Policy": "no-referrer", "Cache-Control": "no-store"})


# ── Prometheus Metrics (#40) ──────────────────────────────────────────────────
try:
    from prometheus_client import Counter, Histogram, Gauge, generate_latest, CONTENT_TYPE_LATEST
    from fastapi.responses import Response as _Resp

    _voice_calls_total   = Counter("voice_calls_total",   "Total calls handled by the agent")
    _voice_calls_booked  = Counter("voice_calls_booked_total", "Calls that resulted in a booking")
    _voice_call_duration = Histogram("voice_call_duration_seconds", "Call duration in seconds",
                                      buckets=[10, 30, 60, 120, 300, 600, 1200])
    _voice_calls_active  = Gauge("voice_calls_active", "Currently active calls")

    @app.get("/metrics", include_in_schema=False)
    def metrics(request: Request):
        """Prometheus metrics scrape endpoint."""
        if not auth.validate_internal_token(request):
            return JSONResponse({"error": "invalid_internal_token"}, status_code=401)
        return _Resp(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.post("/internal/record-call", include_in_schema=False)
    async def record_call_metric(request: Request):
        """Called by agent.py at shutdown to update Prometheus counters."""
        if not auth.validate_internal_token(request):
            return JSONResponse({"error": "invalid_internal_token"}, status_code=401)
        data = await request.json()
        _voice_calls_total.inc()
        if data.get("booked"):
            _voice_calls_booked.inc()
        if data.get("duration"):
            _voice_call_duration.observe(data["duration"])
        return {"ok": True}

    logger.info("[METRICS] Prometheus metrics enabled at /metrics")

except ImportError:
    logger.warning("[METRICS] prometheus_client not installed — /metrics disabled")

# ── Main Dashboard HTML ────────────────────────────────────────────────────────


@app.get("/health")
def health_check():
    """Health check endpoint for Coolify monitoring (#22)."""
    return {
        "status": "ok",
        "timestamp": __import__("datetime").datetime.utcnow().isoformat(),
        "service": "rapidx-ai-voice-agent",
    }

@app.get("/dashboard", response_class=HTMLResponse)
async def get_dashboard(request: Request):
    raw_config = read_config(access_token=request.state.access_token)
    config = {
        key: html_lib.escape(str(value), quote=True) if isinstance(value, str) else value
        for key, value in raw_config.items()
    }
    for secret_key in SECRET_CONFIG_KEYS:
        config[secret_key] = ""
    user_email = html_lib.escape(str(getattr(request.state.user, "email", "Signed in")))

    def sel(key, val):
        return "selected" if raw_config.get(key) == val else ""

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>AI Voice Agent — Dashboard</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700&display=swap" rel="stylesheet">
  <style>
    *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
    :root {{
      color-scheme: dark;
      --bg: #070707;
      --sidebar: #0a0a0a;
      --card: #101010;
      --card-raised: #151515;
      --border: #272727;
      --border-strong: #3a3a3a;
      --accent: #ff6b1a;
      --accent-hover: #ff7d38;
      --accent-soft: #ffad7a;
      --accent-glow: rgba(255,107,26,0.14);
      --text: #f5f5f5;
      --muted: #999999;
      --green: #22c55e;
      --red: #ef4444;
      --yellow: #f59e0b;
      --sidebar-w: 252px;
    }}
    html {{ background: var(--bg); scroll-behavior: smooth; }}
    body {{ font-family: 'Inter', sans-serif; background: var(--bg); color: var(--text); display: flex; height: 100vh; overflow: hidden; -webkit-font-smoothing: antialiased; }}
    ::selection {{ background: rgba(255,107,26,.28); color: #fff; }}
    ::-webkit-scrollbar {{ width: 9px; height: 9px; }}
    ::-webkit-scrollbar-track {{ background: #090909; }}
    ::-webkit-scrollbar-thumb {{ background: #303030; border: 2px solid #090909; border-radius: 99px; }}
    ::-webkit-scrollbar-thumb:hover {{ background: #484848; }}

    /* ── Sidebar ── */
    #sidebar {{
      width: var(--sidebar-w); min-width: var(--sidebar-w);
      background: var(--sidebar); border-right: 1px solid #202020;
      display: flex; flex-direction: column; padding: 20px 10px 12px;
      position: relative; z-index: 10;
    }}
    .sidebar-brand {{
      padding: 2px 10px 20px;
      border-bottom: 1px solid #202020;
      display: flex; align-items: center; gap: 10px;
    }}
    .sidebar-brand .logo {{
      width: 36px; height: 36px; background: linear-gradient(145deg,#ff7d38,#f4510b);
      border-radius: 10px; display: flex; align-items: center; justify-content: center;
      box-shadow: 0 8px 26px rgba(255,107,26,.25), inset 0 1px rgba(255,255,255,.18);
      font-size: 16px;
    }}
    .sidebar-brand .brand-text {{ font-weight: 700; font-size: 14px; line-height: 1.25; letter-spacing: -.01em; }}
    .sidebar-brand .brand-sub {{ font-size: 10px; color: #717171; margin-top: 2px; }}
    .sidebar-nav {{ padding: 14px 0; flex: 1; overflow-y: auto; }}
    .nav-section {{ padding: 13px 10px 6px; font-size: 9px; font-weight: 700; color: #666; text-transform: uppercase; letter-spacing: 0.12em; }}
    .nav-item {{
      display: flex; align-items: center; gap: 10px;
      padding: 10px 11px; margin: 2px 0; cursor: pointer; font-size: 13px; font-weight: 500;
      color: #8b8b8b; border: 1px solid transparent; border-radius: 8px;
      transition: color .16s, background .16s, border-color .16s, transform .16s; user-select: none;
    }}
    .nav-item:hover {{ color: var(--text); background: #141414; transform: translateX(2px); }}
    .nav-item.active {{ color: #fff; border-color: rgba(255,107,26,.22); background: linear-gradient(90deg,rgba(255,107,26,.15),rgba(255,107,26,.055)); }}
    .nav-item.active .icon {{ color: var(--accent); filter: saturate(1.25); }}
    .nav-item .icon {{ width: 20px; height:20px; display:grid; place-items:center; opacity: .9; }}
    .ui-icon {{ width:16px; height:16px; flex:0 0 auto; fill:none; stroke:currentColor; stroke-width:1.8; stroke-linecap:round; stroke-linejoin:round; vertical-align:-3px; }}
    .nav-item .ui-icon {{ width:17px; height:17px; }}
    .sidebar-footer {{
      padding: 14px 10px 0;
      border-top: 1px solid #202020;
      font-size: 11px; color: var(--muted);
    }}
    .status-dot {{
      display: inline-block; width: 7px; height: 7px; border-radius: 50%;
      background: var(--green); margin-right: 6px; box-shadow: 0 0 6px var(--green);
    }}

    /* ── Main ── */
    #main {{ flex: 1; overflow-y: auto; background-color: var(--bg); background-image: radial-gradient(circle at 80% -10%,rgba(255,107,26,.055),transparent 27%), linear-gradient(rgba(255,255,255,.012) 1px,transparent 1px),linear-gradient(90deg,rgba(255,255,255,.012) 1px,transparent 1px); background-size: auto,28px 28px,28px 28px; }}
    .page {{ display: none; padding: 34px clamp(24px,3.2vw,52px) 52px; min-height: 100%; max-width: 1540px; margin: 0 auto; }}
    .page.active {{ display: block; animation: pageIn .24s ease-out; }}
    .page-header {{ margin-bottom: 28px; padding-bottom: 22px; border-bottom: 1px solid #202020; }}
    .page-title {{ font-size: 24px; font-weight: 680; letter-spacing: -.035em; }}
    .page-sub {{ font-size: 12.5px; color: var(--muted); margin-top: 7px; }}
    @keyframes pageIn {{ from {{ opacity:0; transform:translateY(5px) }} to {{ opacity:1; transform:none }} }}

    /* ── Cards ── */
    .card {{
      background: rgba(16,16,16,.92); border: 1px solid var(--border);
      border-radius: 10px; padding: 22px;
    }}
    .stat-grid {{ display: grid; grid-template-columns: repeat(4, minmax(0,1fr)); gap: 14px; margin-bottom: 22px; }}
    .stat-card {{ position:relative; overflow:hidden; background: rgba(16,16,16,.94); border: 1px solid var(--border); border-radius: 10px; padding: 20px; }}
    .stat-card::after {{ content:""; position:absolute; left:20px; right:20px; bottom:0; height:2px; background:linear-gradient(90deg,var(--accent),transparent); opacity:.45; }}
    .stat-label {{ font-size: 10px; color: var(--muted); font-weight: 700; text-transform: uppercase; letter-spacing: 0.1em; }}
    .stat-value {{ font-size: 29px; font-weight: 650; letter-spacing:-.045em; margin-top: 12px; color:#fff; }}
    .stat-sub {{ font-size: 12px; color: var(--muted); margin-top: 4px; }}

    /* ── Table ── */
    .table-wrap {{ background: #0d0d0d; border: 1px solid var(--border); border-radius: 9px; overflow: auto; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    thead th {{ padding: 12px 16px; text-align: left; font-size: 10px; font-weight: 700; color: #858585; text-transform: uppercase; letter-spacing: 0.09em; background: #151515; border-bottom: 1px solid var(--border); white-space:nowrap; }}
    tbody td {{ padding: 14px 16px; border-bottom: 1px solid #202020; vertical-align: middle; }}
    tbody tr:last-child td {{ border-bottom: none; }}
    tbody tr:hover {{ background: rgba(255,107,26,.035); }}
    .badge {{ display: inline-flex; align-items: center; gap: 4px; padding: 3px 10px; border-radius: 20px; font-size: 11px; font-weight: 600; }}
    .badge-green {{ background: rgba(34,197,94,0.12); color: var(--green); }}
    .badge-gray {{ background: rgba(255,255,255,0.07); color: var(--muted); }}
    .badge-yellow {{ background: rgba(245,158,11,0.12); color: var(--yellow); }}

    /* ── Forms ── */
    label {{ display: block; font-size: 12px; font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: 0.06em; margin-bottom: 6px; }}
    input[type=text], input[type=password], input[type=number], select, textarea {{
      width: 100%; background: #0b0b0b; border: 1px solid #303030;
      border-radius: 8px; padding: 11px 12px; color: var(--text); font-family: inherit;
      font-size: 13px; outline: none; transition: border-color .16s, box-shadow .16s, background .16s;
    }}
    input:hover, select:hover, textarea:hover {{ border-color: #444; }}
    input:focus, select:focus, textarea:focus {{ border-color: var(--accent); background:#0e0e0e; box-shadow: 0 0 0 3px var(--accent-glow); }}
    textarea {{ font-family: 'JetBrains Mono', 'Fira Code', monospace; resize: vertical; }}
    .form-group {{ margin-bottom: 20px; }}
    .form-row {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }}
    .hint {{ font-size: 11.5px; color: var(--muted); margin-top: 5px; }}
    .section-card {{ background: rgba(16,16,16,.94); border: 1px solid var(--border); border-radius: 10px; padding: 24px; margin-bottom: 18px; box-shadow:0 14px 40px rgba(0,0,0,.12); }}
    .section-title {{ font-size: 14px; font-weight: 650; margin-bottom: 20px; padding-bottom: 14px; border-bottom: 1px solid var(--border); letter-spacing:-.01em; }}

    /* ── Buttons ── */
    .btn {{ display: inline-flex; align-items: center; justify-content:center; gap: 7px; min-height:38px; padding: 9px 17px; border-radius: 8px; font-size: 12.5px; font-weight: 650; cursor: pointer; border: none; transition: transform .15s, background .15s, border-color .15s, color .15s, box-shadow .15s; }}
    .btn-primary {{ background: var(--accent); color: #160a03; box-shadow:0 8px 20px rgba(255,107,26,.15); }}
    .btn-primary:hover {{ background: var(--accent-hover); transform:translateY(-1px); box-shadow: 0 10px 28px rgba(255,107,26,.24); }}
    .btn-ghost {{ background: #141414; border: 1px solid var(--border); color: #b0b0b0; }}
    .btn-ghost:hover {{ border-color: #555; color: #fff; background:#191919; }}
    .btn-sm {{ padding: 5px 12px; font-size: 12px; }}
    .save-bar {{
      position: sticky; bottom: 0; left: 0; right: 0;
      background: rgba(10,10,10,0.92); backdrop-filter: blur(18px);
      border-top: 1px solid var(--border);
      padding: 14px 36px; display: flex; align-items: center; justify-content: space-between; z-index: 20;
    }}
    .save-status {{ font-size: 13px; font-weight: 500; color: var(--green); opacity: 0; transition: opacity 0.3s; }}

    /* ── Calendar ── */
    .cal-header {{ display: flex; align-items: center; justify-content: space-between; margin-bottom: 20px; }}
    .cal-grid {{ display: grid; grid-template-columns: repeat(7, 1fr); gap: 6px; }}
    .cal-day-name {{ text-align: center; font-size: 11px; color: var(--muted); font-weight: 600; padding: 8px 0; text-transform: uppercase; letter-spacing: 0.06em; }}
    .cal-cell {{
      min-height: 82px; background: #0d0d0d; border: 1px solid var(--border);
      border-radius: 8px; padding: 10px; cursor: pointer; transition: all 0.18s; position: relative;
    }}
    .cal-cell:hover {{ border-color: var(--accent); background: var(--accent-glow); transform: translateY(-2px); box-shadow: 0 8px 24px rgba(255,107,26,.08); }}
    .cal-cell.today {{ border-color: var(--accent); box-shadow: 0 0 0 2px var(--accent-glow); }}
    .cal-cell.other-month {{ opacity: 0.3; }}
    .cal-num {{ font-size: 13px; font-weight: 700; }}
    .cal-dot {{ width: 6px; height: 6px; border-radius: 50%; background: var(--accent); margin-top: 6px; box-shadow: 0 0 6px var(--accent); }}
    .cal-booking-count {{ font-size: 10px; color: var(--accent); font-weight: 600; margin-top: 3px; }}
    .day-panel {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 20px; margin-top: 20px; display: none; }}
    .day-panel.show {{ display: block; animation: fadeIn 0.2s ease; }}
    .booking-item {{ padding: 14px; background: var(--bg); border: 1px solid var(--border); border-radius: 10px; margin-bottom: 10px; transition: border-color 0.15s; }}
    .booking-item:hover {{ border-color: var(--accent); }}
    .booking-item:last-child {{ margin-bottom: 0; }}

    /* ── Modal ── */
    .modal-overlay {{
      display: none; position: fixed; inset: 0;
      background: rgba(0,0,0,0.7); backdrop-filter: blur(6px);
      z-index: 1000; align-items: center; justify-content: center;
    }}
    .modal-overlay.open {{ display: flex; animation: fadeIn 0.2s ease; }}
    .modal-box {{
      background: #121212; border: 1px solid var(--border-strong);
      border-radius: 12px; padding: 28px; min-width: 480px; max-width: 600px; width: 90%;
      box-shadow: 0 24px 60px rgba(0,0,0,0.5);
      animation: slideUp 0.25s ease;
    }}
    .modal-title {{ font-size: 18px; font-weight: 700; margin-bottom: 6px; }}
    .modal-sub {{ font-size: 12px; color: var(--muted); margin-bottom: 20px; }}
    .modal-close {{
      position: absolute; top: 20px; right: 24px;
      background: none; border: none; color: var(--muted);
      font-size: 20px; cursor: pointer; line-height: 1;
    }}
    .modal-close:hover {{ color: var(--text); }}
    @keyframes fadeIn {{ from {{ opacity:0 }} to {{ opacity:1 }} }}
    @keyframes slideUp {{ from {{ transform:translateY(20px); opacity:0 }} to {{ transform:translateY(0); opacity:1 }} }}

    /* ── Premium extras ── */
    .stat-card {{ transition: transform 0.15s, border-color .15s, box-shadow 0.15s; }}
    .stat-card:hover {{ transform: translateY(-3px); border-color:#3b3b3b; box-shadow: 0 14px 32px rgba(0,0,0,.28); }}
    .stat-accent {{ color: var(--accent); }}
    .pulse {{ animation: pulse 2s infinite; }}
    @keyframes pulse {{ 0%,100% {{ box-shadow: 0 0 6px var(--green); }} 50% {{ box-shadow: 0 0 14px var(--green); }} }}
    @media (max-width: 1050px) {{ .stat-grid {{ grid-template-columns:repeat(2,1fr); }} }}
    @media (max-width: 760px) {{
      body {{ display:block; height:auto; min-height:100vh; overflow:auto; }}
      #sidebar {{ width:100%; min-width:0; height:auto; padding:12px; position:sticky; top:0; border-right:0; border-bottom:1px solid var(--border); backdrop-filter:blur(18px); background:rgba(10,10,10,.95); }}
      .sidebar-brand {{ padding:0 2px 11px; border-bottom:0; }}
      .sidebar-brand .brand-sub, .sidebar-footer, .nav-section {{ display:none; }}
      .sidebar-nav {{ display:flex; gap:6px; padding:0; overflow-x:auto; }}
      .nav-item {{ flex:0 0 auto; padding:8px 10px; }}
      #main {{ overflow:visible; }}
      .page {{ padding:24px 16px 42px; }}
      .stat-grid {{ grid-template-columns:1fr 1fr; gap:10px; }}
      .form-row {{ grid-template-columns:1fr; gap:0; }}
      .save-bar {{ margin:0 -16px -42px; padding:13px 16px; }}
      .cal-grid {{ gap:3px; }} .cal-cell {{ min-height:62px; padding:7px; }} .cal-booking-count {{ display:none; }}
      .modal-box {{ min-width:0; padding:22px; }}
    }}
    @media (max-width: 430px) {{ .stat-grid {{ grid-template-columns:1fr; }} .page-title {{ font-size:22px; }} .section-card {{ padding:18px; }} }}
  </style>
</head>
<body>

<!-- Reusable outlined interface icons -->
<svg aria-hidden="true" style="position:absolute;width:0;height:0;overflow:hidden">
  <symbol id="i-dashboard" viewBox="0 0 24 24"><rect x="3" y="3" width="7" height="9" rx="1"/><rect x="14" y="3" width="7" height="5" rx="1"/><rect x="14" y="12" width="7" height="9" rx="1"/><rect x="3" y="16" width="7" height="5" rx="1"/></symbol>
  <symbol id="i-calendar" viewBox="0 0 24 24"><rect x="3" y="5" width="18" height="16" rx="2"/><path d="M16 3v4M8 3v4M3 10h18"/></symbol>
  <symbol id="i-bot" viewBox="0 0 24 24"><rect x="4" y="7" width="16" height="12" rx="3"/><path d="M12 3v4M8 12h.01M16 12h.01M9 16h6"/></symbol>
  <symbol id="i-wave" viewBox="0 0 24 24"><path d="M4 10v4M8 6v12M12 3v18M16 7v10M20 10v4"/></symbol>
  <symbol id="i-key" viewBox="0 0 24 24"><circle cx="8" cy="15" r="4"/><path d="m11 12 8-8M16 7l2 2M14 9l2 2"/></symbol>
  <symbol id="i-phone" viewBox="0 0 24 24"><path d="M22 16.9v3a2 2 0 0 1-2.18 2 19.8 19.8 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6A19.8 19.8 0 0 1 2.12 4.18 2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72c.13.96.36 1.9.69 2.8a2 2 0 0 1-.45 2.11L8.09 9.91a16 16 0 0 0 6 6l1.27-1.27a2 2 0 0 1 2.11-.45c.91.33 1.85.56 2.81.69A2 2 0 0 1 22 16.9z"/></symbol>
  <symbol id="i-number" viewBox="0 0 24 24"><path d="M5 4h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2zM7 9h.01M11 9h6M7 13h.01M11 13h6M7 17h.01M11 17h4"/></symbol>
  <symbol id="i-users" viewBox="0 0 24 24"><path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8M22 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75"/></symbol>
  <symbol id="i-globe" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/></symbol>
  <symbol id="i-sparkles" viewBox="0 0 24 24"><path d="m12 3-1.2 3.2L7.5 7.5l3.3 1.3L12 12l1.2-3.2 3.3-1.3-3.3-1.3L12 3zM5 13l-.8 2.2L2 16l2.2.8L5 19l.8-2.2L8 16l-2.2-.8L5 13zM18 14l-1 2.7-2.7 1L17 19l1 2.7 1-2.7 2.7-1-2.7-1L18 14z"/></symbol>
  <symbol id="i-refresh" viewBox="0 0 24 24"><path d="M20 7v5h-5M4 17v-5h5"/><path d="M6.1 9A7 7 0 0 1 18.5 6.5L20 8M4 16l1.5 1.5A7 7 0 0 0 17.9 15"/></symbol>
  <symbol id="i-save" viewBox="0 0 24 24"><path d="M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z"/><path d="M17 21v-8H7v8M7 3v5h8"/></symbol>
  <symbol id="i-check" viewBox="0 0 24 24"><path d="m5 12 4 4L19 6"/></symbol>
  <symbol id="i-x" viewBox="0 0 24 24"><path d="M6 6l12 12M18 6 6 18"/></symbol>
  <symbol id="i-copy" viewBox="0 0 24 24"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M15 9V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v7a2 2 0 0 0 2 2h3"/></symbol>
  <symbol id="i-external" viewBox="0 0 24 24"><path d="M15 3h6v6M10 14 21 3M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/></symbol>
  <symbol id="i-download" viewBox="0 0 24 24"><path d="M12 3v12M7 10l5 5 5-5M5 21h14"/></symbol>
  <symbol id="i-clock" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></symbol>
  <symbol id="i-message" viewBox="0 0 24 24"><path d="M21 15a4 4 0 0 1-4 4H8l-5 3V7a4 4 0 0 1 4-4h10a4 4 0 0 1 4 4z"/></symbol>
  <symbol id="i-loader" viewBox="0 0 24 24"><path d="M21 12a9 9 0 1 1-6.2-8.6"/></symbol>
</svg>

<!-- ── Day Detail Modal ── -->
<div class="modal-overlay" id="day-modal" onclick="if(event.target===this)closeDayModal()">
  <div class="modal-box" style="position:relative;">
    <button class="modal-close" onclick="closeDayModal()">✕</button>
    <div class="modal-title" id="modal-date-title">Bookings</div>
    <div class="modal-sub" id="modal-date-sub"></div>
    <div id="modal-bookings-body"></div>
  </div>
</div>

<!-- ── Sidebar ── -->
<nav id="sidebar">
  <div class="sidebar-brand">
    <div class="logo">
      <svg width="22" height="22" viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg">
        <circle cx="12" cy="12" r="10" fill="rgba(255,255,255,0.12)"/>
        <path d="M8 12c0-2.21 1.79-4 4-4s4 1.79 4 4" stroke="white" stroke-width="1.8" stroke-linecap="round"/>
        <circle cx="12" cy="15" r="2" fill="white"/>
        <path d="M6 18c1.5-1.5 3.5-2.5 6-2.5s4.5 1 6 2.5" stroke="white" stroke-width="1.4" stroke-linecap="round" opacity="0.6"/>
      </svg>
    </div>
    <div>
      <div class="brand-text">Voice Agent</div>
      <div class="brand-sub">RapidX AI</div>
    </div>
  </div>
  <div class="sidebar-nav">
    <div class="nav-section">Overview</div>
    <div class="nav-item active" onclick="goTo('dashboard', this)"><span class="icon"><svg class="ui-icon"><use href="#i-dashboard"/></svg></span> Dashboard</div>
    <div class="nav-item" onclick="goTo('calendar', this); loadCalendar();"><span class="icon"><svg class="ui-icon"><use href="#i-calendar"/></svg></span> Calendar</div>
    <div class="nav-section" style="margin-top:12px;">Configuration</div>
    <div class="nav-item" onclick="goTo('agent', this)"><span class="icon"><svg class="ui-icon"><use href="#i-bot"/></svg></span> Agent Settings</div>
    <div class="nav-item" onclick="goTo('models', this)"><span class="icon"><svg class="ui-icon"><use href="#i-wave"/></svg></span> Models & Voice</div>
    <div class="nav-item" onclick="goTo('credentials', this)"><span class="icon"><svg class="ui-icon"><use href="#i-key"/></svg></span> API Credentials</div>
    <div class="nav-section" style="margin-top:12px;">Data</div>
    <div class="nav-item" onclick="goTo('logs', this); loadLogs();"><span class="icon"><svg class="ui-icon"><use href="#i-phone"/></svg></span> Call Logs</div>
    <div class="nav-item" onclick="goTo('crm', this); loadCRM();"><span class="icon"><svg class="ui-icon"><use href="#i-users"/></svg></span> CRM Contacts</div>
    <div class="nav-section" style="margin-top:12px;">Calling</div>
    <div class="nav-item" onclick="goTo('numbers', this)"><span class="icon"><svg class="ui-icon"><use href="#i-number"/></svg></span> Buy a Number</div>
    <div class="nav-item" onclick="goTo('languages', this); initLanguagePage();"><span class="icon"><svg class="ui-icon"><use href="#i-globe"/></svg></span> Language Presets</div>
    <div class="nav-item" onclick="goTo('demo', this); initDemo();"><span class="icon"><svg class="ui-icon"><use href="#i-sparkles"/></svg></span> Demo Link</div>
  </div>
  <div class="sidebar-footer">
    <div style="margin-bottom:8px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="{user_email}">{user_email}</div>
    <button class="btn btn-ghost btn-sm" style="width:100%;" onclick="logout()">Sign out</button>
  </div>
</nav>

<!-- ── Main Content ── -->
<div id="main">

  <!-- ── Dashboard ── -->
  <div id="page-dashboard" class="page active">
    <div class="page-header">
      <div class="page-title">Dashboard</div>
      <div class="page-sub">Real-time overview of your AI voice agent performance</div>
    </div>
    <div class="stat-grid" id="stat-grid">
      <div class="stat-card"><div class="stat-label">Total Calls</div><div class="stat-value" id="stat-calls">—</div><div class="stat-sub">All time</div></div>
      <div class="stat-card"><div class="stat-label">Bookings Made</div><div class="stat-value" id="stat-bookings">—</div><div class="stat-sub">Confirmed appointments</div></div>
      <div class="stat-card"><div class="stat-label">Avg Duration</div><div class="stat-value" id="stat-duration">—</div><div class="stat-sub">Seconds per call</div></div>
      <div class="stat-card"><div class="stat-label">Booking Rate</div><div class="stat-value" id="stat-rate">—</div><div class="stat-sub">Calls that converted</div></div>
    </div>
    <div class="section-card">
      <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:16px;">
        <div class="section-title" style="border:none;padding:0;margin:0;">Recent Calls</div>
        <button class="btn btn-ghost btn-sm" onclick="loadDashboard()"><svg class="ui-icon"><use href="#i-refresh"/></svg> Refresh</button>
      </div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Date</th><th>Phone</th><th>Duration</th><th>Status</th><th>Actions</th></tr></thead>
          <tbody id="dash-table-body"><tr><td colspan="5" style="text-align:center;padding:24px;color:var(--muted);">Loading...</td></tr></tbody>
        </table>
      </div>
    </div>
  </div>

  <!-- ── Calendar ── -->
  <div id="page-calendar" class="page">
    <div class="page-header">
      <div class="page-title">Booking Calendar</div>
      <div class="page-sub">View confirmed appointments by date</div>
    </div>
    <div class="section-card">
      <div class="cal-header">
        <button class="btn btn-ghost btn-sm" onclick="changeMonth(-1)">← Prev</button>
        <div style="font-size:16px;font-weight:700;" id="cal-month-label">Month Year</div>
        <button class="btn btn-ghost btn-sm" onclick="changeMonth(1)">Next →</button>
      </div>
      <div class="cal-grid" id="cal-grid"></div>
      <div class="day-panel" id="day-panel">
        <div style="font-size:14px;font-weight:700;margin-bottom:12px;" id="day-panel-title">Selected Day</div>
        <div id="day-panel-body"></div>
      </div>
    </div>
  </div>

  <!-- ── Agent Settings ── -->
  <div id="page-agent" class="page">
    <div class="page-header">
      <div class="page-title">Agent Settings</div>
      <div class="page-sub">Configure AI personality, opening line, and sensitivity</div>
    </div>
    <div class="section-card">
      <div class="section-title">Opening Greeting</div>
      <div class="form-group">
        <label>First Line (What the agent says when a call connects)</label>
        <input type="text" id="first_line" value="{config.get('first_line', '')}" placeholder="Namaste! This is Aryan from RapidX AI...">
        <div class="hint">This is the very first thing the agent says. Keep it concise and warm.</div>
      </div>
    </div>
    <div class="section-card">
      <div class="section-title">System Prompt</div>
      <div class="form-group">
        <label>Master System Prompt</label>
        <textarea id="agent_instructions" rows="16" placeholder="Enter the AI's full personality and instructions...">{config.get('agent_instructions', '')}</textarea>
        <div class="hint">Date and time context are injected automatically. Do not hardcode today's date.</div>
      </div>
    </div>
    <div class="section-card">
      <div class="section-title">Listening Sensitivity</div>
      <div class="form-group" style="max-width:220px;">
        <label>Endpointing Delay (seconds)</label>
        <input type="number" id="stt_min_endpointing_delay" step="0.05" min="0.1" max="3.0" value="{config.get('stt_min_endpointing_delay', 0.6)}">
        <div class="hint">Seconds the AI waits after silence before responding. Default: 0.6</div>
      </div>
    </div>
    <div class="save-bar">
      <span class="save-status" id="save-status-agent"><svg class="ui-icon"><use href="#i-check"/></svg> Saved</span>
      <button class="btn btn-primary" onclick="saveConfig('agent')"><svg class="ui-icon"><use href="#i-save"/></svg> Save Agent Settings</button>
    </div>
  </div>

  <!-- ── Models & Voice ── -->
  <div id="page-models" class="page">
    <div class="page-header">
      <div class="page-title">Models & Voice</div>
      <div class="page-sub">Select the LLM brain and TTS voice persona</div>
    </div>
    <div class="section-card">
      <div class="section-title">Language Model (LLM)</div>
      <div class="form-group" style="max-width:360px;">
        <label>OpenAI Model</label>
        <select id="llm_model">
          <option value="gpt-4o-mini" {sel('llm_model','gpt-4o-mini')}>gpt-4o-mini — Fast &amp; Cheap (Default)</option>
          <option value="gpt-4o" {sel('llm_model','gpt-4o')}>gpt-4o — Balanced</option>
          <option value="gpt-4.1" {sel('llm_model','gpt-4.1')}>gpt-4.1 — Latest (Recommended)</option>
          <option value="gpt-4.1-mini" {sel('llm_model','gpt-4.1-mini')}>gpt-4.1-mini — Fast &amp; Latest</option>
          <option value="gpt-4.5-preview" {sel('llm_model','gpt-4.5-preview')}>gpt-4.5-preview — Most Capable</option>
          <option value="o4-mini" {sel('llm_model','o4-mini')}>o4-mini — Reasoning, Fast</option>
          <option value="o3" {sel('llm_model','o3')}>o3 — Reasoning, Best</option>
          <option value="gpt-4-turbo" {sel('llm_model','gpt-4-turbo')}>gpt-4-turbo — Legacy</option>
          <option value="gpt-3.5-turbo" {sel('llm_model','gpt-3.5-turbo')}>gpt-3.5-turbo — Cheapest</option>
        </select>
      </div>
    </div>
    <div class="section-card">
      <div class="section-title">Voice Synthesis (Sarvam bulbul:v3)</div>
      <div class="form-row" style="max-width:720px;">
        <div class="form-group">
          <label>Speaker Voice</label>
          <select id="tts_voice">
            <option value="kavya" {sel('tts_voice','kavya')}>Kavya — Female, Friendly</option>
            <option value="rohan" {sel('tts_voice','rohan')}>Rohan — Male, Balanced</option>
            <option value="priya" {sel('tts_voice','priya')}>Priya — Female, Warm</option>
            <option value="shubh" {sel('tts_voice','shubh')}>Shubh — Male, Formal</option>
            <option value="shreya" {sel('tts_voice','shreya')}>Shreya — Female, Clear</option>
            <option value="ritu" {sel('tts_voice','ritu')}>Ritu — Female, Soft</option>
            <option value="rahul" {sel('tts_voice','rahul')}>Rahul — Male, Deep</option>
            <option value="amit" {sel('tts_voice','amit')}>Amit — Male, Casual</option>
            <option value="neha" {sel('tts_voice','neha')}>Neha — Female, Energetic</option>
            <option value="dev" {sel('tts_voice','dev')}>Dev — Male, Professional</option>
          </select>
        </div>
        <div class="form-group">
          <label>Language</label>
          <select id="tts_language">
            <option value="hi-IN" {sel('tts_language','hi-IN')}>Hindi (hi-IN)</option>
            <option value="en-IN" {sel('tts_language','en-IN')}>English India (en-IN)</option>
            <option value="ta-IN" {sel('tts_language','ta-IN')}>Tamil (ta-IN)</option>
            <option value="te-IN" {sel('tts_language','te-IN')}>Telugu (te-IN)</option>
            <option value="kn-IN" {sel('tts_language','kn-IN')}>Kannada (kn-IN)</option>
            <option value="ml-IN" {sel('tts_language','ml-IN')}>Malayalam (ml-IN)</option>
            <option value="mr-IN" {sel('tts_language','mr-IN')}>Marathi (mr-IN)</option>
            <option value="gu-IN" {sel('tts_language','gu-IN')}>Gujarati (gu-IN)</option>
            <option value="bn-IN" {sel('tts_language','bn-IN')}>Bengali (bn-IN)</option>
          </select>
        </div>
      </div>
    </div>
    <div class="save-bar">
      <span class="save-status" id="save-status-models"><svg class="ui-icon"><use href="#i-check"/></svg> Saved</span>
      <button class="btn btn-primary" onclick="saveConfig('models')"><svg class="ui-icon"><use href="#i-save"/></svg> Save Model Settings</button>
    </div>
  </div>

  <!-- ── API Credentials ── -->
  <!-- CRM Contacts Page -->
  <div id="page-crm" class="page">
    <div class="page-header">
      <div class="page-title">CRM Contacts</div>
      <div class="page-sub">Every caller recorded automatically — name, phone, call history</div>
    </div>
    <div class="section-card">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:16px;">
        <div class="section-title" style="margin:0;">All Contacts</div>
        <button class="btn btn-ghost btn-sm" onclick="loadCRM()">&#x21bb; Refresh</button>
      </div>
      <div style="overflow-x:auto;">
        <table style="width:100%;border-collapse:collapse;font-size:13px;">
          <thead>
            <tr style="border-bottom:1px solid var(--border);">
              <th style="padding:10px 12px;text-align:left;color:var(--muted);font-weight:500;">Name</th>
              <th style="padding:10px 12px;text-align:left;color:var(--muted);font-weight:500;">Phone</th>
              <th style="padding:10px 12px;text-align:left;color:var(--muted);font-weight:500;">Total Calls</th>
              <th style="padding:10px 12px;text-align:left;color:var(--muted);font-weight:500;">Last Seen</th>
              <th style="padding:10px 12px;text-align:left;color:var(--muted);font-weight:500;">Status</th>
            </tr>
          </thead>
          <tbody id="crm-tbody">
            <tr><td colspan="5" style="text-align:center;padding:32px;color:var(--muted);">Loading contacts...</td></tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>

  <!-- ── Language Presets Page ── -->
  <div id="page-numbers" class="page">
    <div class="page-header">
      <div class="page-title">Buy a Phone Number</div>
      <div class="page-sub">Search live Telnyx inventory and purchase a number for this workspace</div>
    </div>
    <div class="section-card">
      <div class="section-title">Current Workspace Number</div>
      <div id="workspace-number" style="font-size:20px;font-weight:700;font-family:monospace;">{config.get('telnyx_outbound_number') or 'No number purchased yet'}</div>
      <div id="workspace-number-status" class="hint">Order status: {config.get('telnyx_number_order_status') or 'not configured'}</div>
    </div>
    <div class="section-card">
      <div class="section-title">Search Available Numbers</div>
      <div class="form-row">
        <div class="form-group">
          <label>Country code</label>
          <input type="text" id="number-country" value="US" maxlength="2" placeholder="US">
          <div class="hint">Two-letter ISO code, for example US or CA.</div>
        </div>
        <div class="form-group">
          <label>Number type</label>
          <select id="number-type">
            <option value="local">Local</option>
            <option value="toll-free">Toll-free</option>
            <option value="mobile">Mobile</option>
            <option value="national">National</option>
            <option value="shared-cost">Shared cost</option>
          </select>
        </div>
      </div>
      <div class="form-row">
        <div class="form-group">
          <label>Area code</label>
          <input type="text" id="number-area-code" inputmode="numeric" placeholder="e.g. 512">
        </div>
        <div class="form-group">
          <label>City / locality</label>
          <input type="text" id="number-locality" placeholder="e.g. Austin">
        </div>
      </div>
      <button class="btn btn-primary" id="number-search-button" onclick="searchTelnyxNumbers()"><svg class="ui-icon"><use href="#i-refresh"/></svg> Search Numbers</button>
      <div id="number-search-status" class="hint" style="margin-top:12px;"></div>
    </div>
    <div class="section-card">
      <div class="section-title">Available Numbers</div>
      <div class="hint" style="margin:-10px 0 14px;">The displayed Telnyx monthly price becomes your ongoing Stripe subscription. The Telnyx upfront price is not charged to you.</div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Phone number</th><th>Location</th><th>Features</th><th>Monthly subscription</th><th>Action</th></tr></thead>
          <tbody id="number-results"><tr><td colspan="5" style="text-align:center;padding:32px;color:var(--muted);">Search to view available numbers.</td></tr></tbody>
        </table>
      </div>
      <div class="hint" style="margin-top:14px;">Some countries require identity, address, or regulatory documents. Such orders can remain pending until those requirements are completed in Telnyx.</div>
    </div>
  </div>

  <div id="page-languages" class="page">
    <div class="page-header">
      <div class="page-title">Language Presets</div>
      <div class="page-sub">One-click language configuration — saves immediately and takes effect on the next call</div>
    </div>
    <div class="section-card">
      <div class="section-title">Select a Language Mode</div>
      <div id="lang-grid" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:14px;"></div>
    </div>
    <div class="section-card" style="margin-top:0;">
      <div class="section-title">About Multilingual Mode</div>
      <p style="font-size:13px;color:var(--muted);line-height:1.7;">
        In <strong style="color:var(--text);">Multilingual (Auto)</strong> mode the agent listens to the caller's first message and 
        automatically replies in the same language for the rest of the call. 
        Ideal for showcasing the agent across different audiences.<br><br>
        Language changes take effect on the <strong style="color:var(--accent);">next incoming call</strong>. 
        The TTS voice and language code are updated automatically.
      </p>
    </div>
  </div>

  <!-- ── Demo Link Page ── -->
  <div id="page-demo" class="page">
    <div class="page-header">
      <div class="page-title">Demo Link</div>
      <div class="page-sub">Generate a shareable browser link to let anyone test the AI agent live</div>
    </div>
    <div class="section-card" style="max-width:640px;">
      <div class="section-title">Browser Demo Call</div>
      <p style="font-size:13px;color:var(--muted);margin-bottom:20px;line-height:1.7;">
        Click <strong style="color:var(--text);">Generate Demo Link</strong> to create a unique session. 
        Share the link with anyone — they can talk to the AI agent directly from their browser, no app needed.
        Each session is valid for <strong style="color:var(--accent);">60 minutes</strong>.
      </p>
      <div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap;">
        <button class="btn btn-primary" onclick="generateDemo()"><svg class="ui-icon"><use href="#i-sparkles"/></svg> Generate Demo Link</button>
        <button class="btn btn-ghost" id="copy-demo-btn" onclick="copyDemoLink()" style="display:none;"><svg class="ui-icon"><use href="#i-copy"/></svg> Copy Link</button>
        <a id="open-demo-btn" href="#" target="_blank" class="btn btn-ghost" style="display:none;"><svg class="ui-icon"><use href="#i-external"/></svg> Open Demo</a>
      </div>
      <div id="demo-link-box" style="margin-top:16px;padding:12px 16px;background:var(--bg);border:1px solid var(--border);border-radius:8px;font-family:monospace;font-size:13px;color:var(--accent);display:none;word-break:break-all;"></div>
      <div id="demo-status" style="margin-top:10px;font-size:13px;color:var(--muted);"></div>
    </div>
    <div class="section-card" style="max-width:640px;margin-top:0;">
      <div class="section-title">Embedded Preview</div>
      <iframe id="demo-iframe" src="" allow="microphone; autoplay" style="width:100%;height:520px;border:none;border-radius:12px;background:#0f1117;display:none;"></iframe>
      <div style="font-size:12px;color:var(--muted);margin-top:8px;">The demo runs inside your dashboard. Use the generated link to share with others.</div>
    </div>
  </div>

    <div id="page-credentials" class="page">
    <div class="page-header">
      <div class="page-title">API Credentials</div>
      <div class="page-sub">Your private AI and calendar credentials. Platform infrastructure is managed securely by the service.</div>
    </div>
    <div class="section-card">
      <div class="section-title">AI Providers</div>
      <div class="form-row">
        <div class="form-group"><label>OpenAI API Key</label><input type="password" id="openai_api_key" value="{config.get('openai_api_key', '')}"></div>
        <div class="form-group"><label>Sarvam API Key</label><input type="password" id="sarvam_api_key" value="{config.get('sarvam_api_key', '')}"></div>
      </div>
    </div>
    <div class="section-card">
      <div class="section-title">Integrations</div>
      <div class="form-row">
        <div class="form-group"><label>Cal.com API Key</label><input type="password" id="cal_api_key" value="{config.get('cal_api_key', '')}"></div>
        <div class="form-group"><label>Cal.com Event Type ID</label><input type="text" id="cal_event_type_id" value="{config.get('cal_event_type_id', '')}"></div>
      </div>
    </div>
    <div class="save-bar">
      <span class="save-status" id="save-status-credentials"><svg class="ui-icon"><use href="#i-check"/></svg> Saved</span>
      <button class="btn btn-primary" onclick="saveConfig('credentials')"><svg class="ui-icon"><use href="#i-save"/></svg> Save Credentials</button>
    </div>
  </div>

  <!-- ── Call Logs ── -->
  <div id="page-logs" class="page">
    <div class="page-header">
      <div style="display:flex;align-items:center;justify-content:space-between;">
        <div>
          <div class="page-title">Call Logs</div>
          <div class="page-sub">Full history of all incoming calls and transcripts</div>
        </div>
        <button class="btn btn-ghost" onclick="loadLogs()"><svg class="ui-icon"><use href="#i-refresh"/></svg> Refresh</button>
      </div>
    </div>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>Date & Time</th>
            <th>Phone</th>
            <th>Duration</th>
            <th>Status</th>
            <th>Summary</th>
            <th>Actions</th>
          </tr>
        </thead>
        <tbody id="logs-table-body"><tr><td colspan="6" style="text-align:center;padding:32px;color:var(--muted);">Click Refresh to load call logs</td></tr></tbody>
      </table>
    </div>
  </div>

</div><!-- /main -->

<script>
function cookieValue(name) {{
  const item = document.cookie.split('; ').find(value => value.startsWith(name + '='));
  return item ? decodeURIComponent(item.split('=').slice(1).join('=')) : '';
}}
function csrfHeaders(extra = {{}}) {{
  return {{...extra, 'X-CSRF-Token': cookieValue('voice_csrf')}};
}}
function escapeHtml(value) {{
  return String(value ?? '').replace(/[&<>"']/g, character => ({{
    '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'
  }})[character]);
}}
function uiIcon(name) {{
  return `<svg class="ui-icon" aria-hidden="true"><use href="#i-${{name}}"></use></svg>`;
}}
async function logout() {{
  await fetch('/auth/logout', {{method:'POST', headers:csrfHeaders()}});
  location.replace('/login');
}}
// ── Navigation ──────────────────────────────────────────────────────────────
function goTo(pageId, el) {{
  document.querySelectorAll('.page').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.nav-item').forEach(n => n.classList.remove('active'));
  document.getElementById('page-' + pageId).classList.add('active');
  el.classList.add('active');
}}

// ── Stats & Dashboard ───────────────────────────────────────────────────────
async function loadDashboard() {{
  try {{
    const [stats, logs] = await Promise.all([
      fetch('/api/stats').then(r => r.json()),
      fetch('/api/logs').then(r => r.json())
    ]);
    document.getElementById('stat-calls').textContent = stats.total_calls ?? '—';
    document.getElementById('stat-bookings').textContent = stats.total_bookings ?? '—';
    document.getElementById('stat-duration').textContent = stats.avg_duration ? stats.avg_duration + 's' : '—';
    document.getElementById('stat-rate').textContent = stats.booking_rate ? stats.booking_rate + '%' : '—';

    const tbody = document.getElementById('dash-table-body');
    if (!logs || logs.length === 0) {{
      tbody.innerHTML = '<tr><td colspan="5" style="text-align:center;padding:24px;color:var(--muted);">No calls yet. Make a test call!</td></tr>';
      return;
    }}
    tbody.innerHTML = logs.slice(0, 10).map(log => `
      <tr>
        <td style="color:var(--muted)">${{new Date(log.created_at).toLocaleString()}}</td>
        <td style="font-weight:600">${{escapeHtml(log.phone_number || 'Unknown')}}</td>
        <td>${{log.duration_seconds || 0}}s</td>
        <td>${{badgeFor(log.summary)}}</td>
        <td>
          ${{log.id ? `<a style="color:var(--accent);font-size:12px;text-decoration:none;display:inline-flex;align-items:center;gap:6px;" href="/api/logs/${{log.id}}/transcript" download="transcript_${{log.id}}.txt">${{uiIcon('download')}} Download</a>` : ''}}
        </td>
      </tr>`).join('');
  }} catch(e) {{
    document.getElementById('dash-table-body').innerHTML = '<tr><td colspan="5" style="text-align:center;padding:24px;color:var(--muted);">Could not load data — check Supabase credentials.</td></tr>';
  }}
}}

function badgeFor(summary) {{
  if (!summary) return '<span class="badge badge-gray">Ended</span>';
  if (summary.toLowerCase().includes('confirm')) return `<span class="badge badge-green">${{uiIcon('check')}} Booked</span>`;
  if (summary.toLowerCase().includes('cancel')) return `<span class="badge badge-yellow">${{uiIcon('x')}} Cancelled</span>`;
  return '<span class="badge badge-gray">Completed</span>';
}}

// ── Call Logs ───────────────────────────────────────────────────────────────
async function loadLogs() {{
  const tbody = document.getElementById('logs-table-body');
  tbody.innerHTML = '<tr><td colspan="6" style="text-align:center;padding:24px;color:var(--muted);">Loading...</td></tr>';
  try {{
    const logs = await fetch('/api/logs').then(r => r.json());
    if (!logs || logs.length === 0) {{
      tbody.innerHTML = '<tr><td colspan="6" style="text-align:center;padding:24px;color:var(--muted);">No call logs found.</td></tr>';
      return;
    }}
    tbody.innerHTML = logs.map(log => `
      <tr>
        <td style="color:var(--muted);white-space:nowrap">${{new Date(log.created_at).toLocaleString()}}</td>
        <td style="font-weight:600">${{escapeHtml(log.phone_number || 'Unknown')}}</td>
        <td>${{log.duration_seconds || 0}}s</td>
        <td>${{badgeFor(log.summary)}}</td>
        <td style="color:var(--muted);font-size:12px;max-width:200px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${{escapeHtml(log.summary || '')}}">${{escapeHtml(log.summary || '—')}}</td>
        <td>
          ${{log.id ? `<a class="btn btn-ghost btn-sm" style="text-decoration:none;" href="/api/logs/${{log.id}}/transcript" download="transcript_${{log.id}}.txt">${{uiIcon('download')}} Transcript</a>` : '—'}}
          ${{log.recording_url ? `<a class="btn btn-ghost btn-sm" style="text-decoration:none;margin-left:4px;" href="/api/logs/${{encodeURIComponent(log.id)}}/recording" target="_blank" rel="noopener">🎧 Recording</a>` : ''}}
        </td>
      </tr>`).join('');
  }} catch(e) {{
    tbody.innerHTML = '<tr><td colspan="6" style="text-align:center;padding:24px;color:#ef4444;">Error loading logs. Check Supabase credentials.</td></tr>';
  }}
}}

// ── Calendar ────────────────────────────────────────────────────────────────
let calYear = new Date().getFullYear();
let calMonth = new Date().getMonth();
let allBookings = [];
let calendarBookingsByDate = {{}};

async function loadCalendar() {{
  try {{ allBookings = await fetch('/api/bookings').then(r => r.json()); }} catch(e) {{ allBookings = []; }}
  renderCalendar();
}}

function changeMonth(dir) {{ calMonth += dir; if (calMonth > 11) {{ calMonth = 0; calYear++; }} else if (calMonth < 0) {{ calMonth = 11; calYear--; }} renderCalendar(); }}

function renderCalendar() {{
  const months = ['January','February','March','April','May','June','July','August','September','October','November','December'];
  document.getElementById('cal-month-label').textContent = `${{months[calMonth]}} ${{calYear}}`;
  const grid = document.getElementById('cal-grid');
  const days = ['Sun','Mon','Tue','Wed','Thu','Fri','Sat'];
  const today = new Date();

  // Build booking map by date string YYYY-MM-DD
  const bookMap = {{}};
  allBookings.forEach(b => {{
    const d = b.created_at ? b.created_at.slice(0,10) : null;
    if (d) {{ bookMap[d] = bookMap[d] || []; bookMap[d].push(b); }}
  }});
  calendarBookingsByDate = bookMap;

  let html = days.map(d => `<div class="cal-day-name">${{d}}</div>`).join('');

  const first = new Date(calYear, calMonth, 1);
  const last = new Date(calYear, calMonth + 1, 0);
  const startPad = first.getDay();

  // Prev month padding
  for (let i = 0; i < startPad; i++) {{
    const d = new Date(calYear, calMonth, -startPad + i + 1);
    html += `<div class="cal-cell other-month"><div class="cal-num">${{d.getDate()}}</div></div>`;
  }}

  for (let day = 1; day <= last.getDate(); day++) {{
    const dateStr = `${{calYear}}-${{String(calMonth+1).padStart(2,'0')}}-${{String(day).padStart(2,'0')}}`;
    const bks = bookMap[dateStr] || [];
    const isToday = today.getFullYear()===calYear && today.getMonth()===calMonth && today.getDate()===day;
    html += `<div class="cal-cell${{isToday?' today':''}}" onclick="showDay('${{dateStr}}')">
      <div class="cal-num">${{day}}</div>
      ${{bks.length ? `<div class="cal-dot"></div><div class="cal-booking-count">${{bks.length}} booking${{bks.length>1?'s':''}}</div>` : ''}}
    </div>`;
  }}

  // Next month padding
  const endPad = 6 - last.getDay();
  for (let i = 1; i <= endPad; i++) {{
    html += `<div class="cal-cell other-month"><div class="cal-num">${{i}}</div></div>`;
  }}

  grid.innerHTML = html;
  document.getElementById('day-panel').classList.remove('show');
}}

function showDay(dateStr) {{
  const bookings = calendarBookingsByDate[dateStr] || [];
  // Update old inline panel too
  const panel = document.getElementById('day-panel');
  if (panel) {{
    panel.classList.add('show');
    document.getElementById('day-panel-title').textContent = `Bookings on ${{dateStr}}`;
  }}
  // Open modal overlay
  openDayModal(dateStr, bookings);
}}

function openDayModal(dateStr, bookings) {{
  const modal = document.getElementById('day-modal');
  const dateObj = new Date(dateStr + 'T00:00:00');
  const formatted = dateObj.toLocaleDateString('en-IN', {{weekday:'long', year:'numeric', month:'long', day:'numeric'}});
  document.getElementById('modal-date-title').textContent = formatted;
  document.getElementById('modal-date-sub').textContent =
    bookings.length ? `${{bookings.length}} booking${{bookings.length>1?'s':''}} on this day` : 'No bookings on this day';

  if (!bookings || bookings.length === 0) {{
    document.getElementById('modal-bookings-body').innerHTML =
      `<div style="text-align:center;padding:32px;color:var(--muted);font-size:14px;">${{uiIcon('calendar')}} No bookings on this day.</div>`;
  }} else {{
    document.getElementById('modal-bookings-body').innerHTML = bookings.map(b => `
      <div class="booking-item">
        <div style="display:flex;align-items:center;justify-content:space-between;">
          <div style="font-weight:700;font-size:14px;display:flex;align-items:center;gap:7px;">${{uiIcon('phone')}} ${{escapeHtml(b.phone_number || 'Unknown')}}</div>
          <span class="badge badge-green">${{uiIcon('check')}} Booked</span>
        </div>
        <div style="font-size:12px;color:var(--muted);margin-top:6px;display:flex;align-items:center;gap:6px;">${{uiIcon('clock')}} ${{new Date(b.created_at).toLocaleTimeString('en-IN', {{hour:'2-digit',minute:'2-digit'}})}}</div>
        ${{b.summary ? `<div style="font-size:12px;color:var(--text);margin-top:6px;padding:8px;background:rgba(255,255,255,0.04);border-radius:6px;display:flex;gap:7px;">${{uiIcon('message')}} ${{escapeHtml(b.summary)}}</div>` : ''}}
      </div>`).join('');
  }}
  modal.classList.add('open');
}}

function closeDayModal() {{
  document.getElementById('day-modal').classList.remove('open');
}}
document.addEventListener('keydown', e => {{ if (e.key === 'Escape') closeDayModal(); }});

// ── CRM ─────────────────────────────────────────────────────────────────────
async function loadCRM() {{
  const tbody = document.getElementById('crm-tbody');
  if (!tbody) return;
  tbody.innerHTML = '<tr><td colspan="5" style="text-align:center;padding:32px;color:var(--muted);">Loading contacts...</td></tr>';
  try {{
    const contacts = await fetch('/api/contacts').then(r => r.json());
    if (!contacts.length) {{
      tbody.innerHTML = '<tr><td colspan="5" style="text-align:center;padding:40px;color:var(--muted);">No contacts yet. They will appear here automatically after calls.</td></tr>';
      return;
    }}
    tbody.innerHTML = contacts.map(c => `
      <tr style="border-bottom:1px solid var(--border);transition:background 0.12s;" onmouseover="this.style.background='rgba(255,255,255,0.025)'" onmouseout="this.style.background=''">
        <td style="padding:14px 16px;font-weight:600;">${{c.caller_name ? escapeHtml(c.caller_name) : '<span style="color:var(--muted);font-weight:400;">Unknown</span>'}}</td>
        <td style="padding:14px 16px;font-family:monospace;font-size:13px;">${{escapeHtml(c.phone_number || '—')}}</td>
        <td style="padding:14px 16px;text-align:center;"><span style="background:rgba(255,107,26,0.12);color:var(--accent);padding:3px 10px;border-radius:20px;font-size:12px;font-weight:700;">${{c.total_calls}}</span></td>
        <td style="padding:14px 16px;color:var(--muted);font-size:12px;">${{c.last_seen ? new Date(c.last_seen).toLocaleString('en-IN') : '—'}}</td>
        <td style="padding:14px 16px;">${{c.is_booked
          ? `<span class="badge badge-green">${{uiIcon('check')}} Booked</span>`
          : '<span class="badge badge-gray">No booking</span>'}}</td>
      </tr>`).join('');
  }} catch(e) {{
    tbody.innerHTML = '<tr><td colspan="5" style="text-align:center;padding:24px;color:#ef4444;">Error loading contacts. Check Supabase credentials.</td></tr>';
  }}
}}

// ── Save Config ─────────────────────────────────────────────────────────────
async function saveConfig(section) {{
  const get = id => {{ const el = document.getElementById(id); return el ? el.value : null; }};

  const payload = {{}};

  if (section === 'agent') {{
    Object.assign(payload, {{
      first_line: get('first_line'),
      agent_instructions: get('agent_instructions'),
      stt_min_endpointing_delay: parseFloat(get('stt_min_endpointing_delay')),
    }});
  }} else if (section === 'models') {{
    Object.assign(payload, {{
      llm_model: get('llm_model'),
      tts_voice: get('tts_voice'),
      tts_language: get('tts_language'),
    }});
  }} else if (section === 'credentials') {{
    Object.assign(payload, {{
      openai_api_key: get('openai_api_key'), sarvam_api_key: get('sarvam_api_key'),
      cal_api_key: get('cal_api_key'), cal_event_type_id: get('cal_event_type_id'),
    }});
  }}

  const res = await fetch('/api/config', {{
    method: 'POST', headers: csrfHeaders({{'Content-Type': 'application/json'}}),
    body: JSON.stringify(payload)
  }});

  const statusEl = document.getElementById('save-status-' + section);
  if (res.ok) {{
    statusEl.style.opacity = '1';
    setTimeout(() => {{ statusEl.style.opacity = '0'; }}, 2500);
  }} else {{
    alert('Failed to save. Check server logs.');
  }}
}}


// ── Language Presets ─────────────────────────────────────────────────────────
function telnyxError(data, fallback) {{
  return data && (data.detail || data.error) ? (data.detail || data.error) : fallback;
}}

function formatTelnyxCost(amount, currency) {{
  if (amount === '' || amount === null || amount === undefined) return 'Not listed';
  const numeric = Number(amount);
  if (Number.isFinite(numeric)) {{
    try {{ return new Intl.NumberFormat(undefined, {{style:'currency', currency:currency || 'USD'}}).format(numeric); }} catch (_) {{}}
  }}
  return `${{amount}} ${{currency || ''}}`.trim();
}}

async function searchTelnyxNumbers() {{
  const button = document.getElementById('number-search-button');
  const status = document.getElementById('number-search-status');
  const tbody = document.getElementById('number-results');
  const params = new URLSearchParams({{
    country_code: document.getElementById('number-country').value.trim().toUpperCase(),
    phone_number_type: document.getElementById('number-type').value,
    area_code: document.getElementById('number-area-code').value.trim(),
    locality: document.getElementById('number-locality').value.trim(),
  }});
  button.disabled = true;
  status.textContent = 'Searching live Telnyx inventory...';
  tbody.innerHTML = '<tr><td colspan="5" style="text-align:center;padding:32px;color:var(--muted);">Searching...</td></tr>';
  try {{
    const response = await fetch('/api/telnyx/numbers?' + params.toString());
    const result = await response.json().catch(() => ({{}}));
    if (!response.ok) throw new Error(telnyxError(result, 'Number search failed'));
    const numbers = result.numbers || [];
    status.textContent = numbers.length
      ? `${{numbers.length}} number${{numbers.length === 1 ? '' : 's'}} found. Results expire in 10 minutes.`
      : 'No matching numbers were found. Try removing the area code or city.';
    if (!numbers.length) {{
      tbody.innerHTML = '<tr><td colspan="5" style="text-align:center;padding:32px;color:var(--muted);">No available numbers found.</td></tr>';
      return;
    }}
    tbody.innerHTML = numbers.map(number => `
      <tr>
        <td style="font-family:monospace;font-weight:700;">${{escapeHtml(number.phone_number)}}</td>
        <td>${{escapeHtml((number.regions || []).join(', ') || '—')}}</td>
        <td>${{escapeHtml((number.features || []).join(', ') || 'voice')}}</td>
        <td>${{escapeHtml(formatTelnyxCost(number.monthly_cost, number.currency))}} / month</td>
        <td><button class="btn btn-primary btn-sm telnyx-buy-button"
          data-number="${{escapeHtml(number.phone_number)}}"
          data-monthly="${{escapeHtml(number.monthly_cost)}}"
          data-currency="${{escapeHtml(number.currency)}}"
          onclick="purchaseTelnyxNumber(this)">Buy Number</button></td>
      </tr>`).join('');
  }} catch (error) {{
    status.textContent = error.message;
    tbody.innerHTML = `<tr><td colspan="5" style="text-align:center;padding:32px;color:var(--red);">${{escapeHtml(error.message)}}</td></tr>`;
  }} finally {{
    button.disabled = false;
  }}
}}

async function purchaseTelnyxNumber(button) {{
  const phoneNumber = button.dataset.number;
  const currency = button.dataset.currency || 'USD';
  const monthly = formatTelnyxCost(button.dataset.monthly, currency);
  const confirmed = window.confirm(
    `Subscribe to ${{phoneNumber}} for ${{monthly}} per month?\n\nThere is no upfront charge. You will continue to be billed monthly until the subscription is cancelled.`
  );
  if (!confirmed) return;

  const allButtons = document.querySelectorAll('.telnyx-buy-button');
  allButtons.forEach(item => item.disabled = true);
  const originalText = button.textContent;
  button.textContent = 'Purchasing...';
  const status = document.getElementById('number-search-status');
  status.textContent = `Submitting the order for ${{phoneNumber}}...`;
  try {{
    const response = await fetch('/api/stripe/phone-checkout', {{
      method: 'POST',
      headers: csrfHeaders({{'Content-Type':'application/json'}}),
      body: JSON.stringify({{phone_number: phoneNumber}}),
    }});
    const result = await response.json().catch(() => ({{}}));
    if (!response.ok) throw new Error(telnyxError(result, 'Purchase failed'));
    if (!result.checkout_url) throw new Error('Stripe Checkout URL was not returned');
    location.assign(result.checkout_url);
  }} catch (error) {{
    status.textContent = error.message;
    button.textContent = originalText;
    allButtons.forEach(item => item.disabled = false);
  }}
}}

const LANG_PRESETS = {{
  hinglish:    {{ flag:'🇮🇳', label:'Hinglish',                sub:'Hindi + English mix',        color:'#ff6b1a' }},
  hindi:       {{ flag:'🇮🇳', label:'Hindi',                   sub:'Pure Hindi',                  color:'#ff8a4c' }},
  english:     {{ flag:'🇬🇧', label:'English (India)',          sub:'Indian English',              color:'#3b82f6' }},
  tamil:       {{ flag:'🇮🇳', label:'Tamil',                   sub:'தமிழ்',                       color:'#f59e0b' }},
  telugu:      {{ flag:'🇮🇳', label:'Telugu',                  sub:'తెలుగు',                      color:'#10b981' }},
  gujarati:    {{ flag:'🇮🇳', label:'Gujarati',                sub:'ગુજરાતી',                     color:'#ef4444' }},
  bengali:     {{ flag:'🇮🇳', label:'Bengali',                 sub:'বাংলা',                       color:'#f97316' }},
  marathi:     {{ flag:'🇮🇳', label:'Marathi',                 sub:'मराठी',                       color:'#14b8a6' }},
  kannada:     {{ flag:'🇮🇳', label:'Kannada',                 sub:'ಕನ್ನಡ',                       color:'#8b5cf6' }},
  malayalam:   {{ flag:'🇮🇳', label:'Malayalam',               sub:'മലയാളം',                      color:'#ec4899' }},
  multilingual:{{ flag:'<svg class="ui-icon" style="width:28px;height:28px"><use href="#i-globe"></use></svg>', label:'Multilingual (Auto)', sub:"Detects caller's language", color:'#22c55e' }},
}};

let currentLangPreset = 'hinglish';

async function initLanguagePage() {{
  try {{
    const cfg = await fetch('/api/config').then(r=>r.json());
    currentLangPreset = cfg.lang_preset || 'hinglish';
  }} catch(e) {{}}
  renderLangGrid();
}}

function renderLangGrid() {{
  const grid = document.getElementById('lang-grid');
  if (!grid) return;
  grid.innerHTML = Object.entries(LANG_PRESETS).map(([id, p]) => `
    <div onclick="selectLangPreset('${{id}}')" style="
      background:${{id===currentLangPreset ? 'rgba(255,107,26,0.12)' : 'var(--bg)'}};
      border:2px solid ${{id===currentLangPreset ? p.color : 'var(--border)'}};
      border-radius:12px;padding:18px;cursor:pointer;transition:all 0.15s;
      ${{id===currentLangPreset ? 'box-shadow:0 10px 26px rgba(255,107,26,0.1)' : ''}}
    " onmouseover="this.style.borderColor='${{p.color}}'" onmouseout="this.style.borderColor='${{id===currentLangPreset?p.color:'var(--border)'}}'">
      <div style="font-size:28px;margin-bottom:8px;">${{p.flag}}</div>
      <div style="font-weight:700;font-size:14px;color:${{id===currentLangPreset?p.color:'var(--text)'}}">${{p.label}}</div>
      <div style="font-size:11px;color:var(--muted);margin-top:3px;">${{p.sub}}</div>
      ${{id===currentLangPreset ? `<div style="font-size:10px;color:#22c55e;margin-top:6px;font-weight:600;display:flex;align-items:center;gap:4px;">${{uiIcon('check')}} ACTIVE</div>` : ''}}
    </div>`).join('');
}}

async function selectLangPreset(id) {{
  const p = LANG_PRESETS[id];
  if (!p) return;
  currentLangPreset = id;
  renderLangGrid();
  // Save lang_preset, tts_language, tts_voice to config
  try {{
    const cfg = await fetch('/api/config').then(r=>r.json());
    const voices = {{ hinglish:'kavya', hindi:'ritu', english:'dev', tamil:'priya', telugu:'kavya', gujarati:'rohan', bengali:'neha', marathi:'shubh', kannada:'rahul', malayalam:'ritu', multilingual:'kavya' }};
    const langs  = {{ hinglish:'hi-IN', hindi:'hi-IN', english:'en-IN', tamil:'ta-IN', telugu:'te-IN', gujarati:'gu-IN', bengali:'bn-IN', marathi:'mr-IN', kannada:'kn-IN', malayalam:'ml-IN', multilingual:'hi-IN' }};
    await fetch('/api/config', {{
      method:'POST', headers:csrfHeaders({{'Content-Type':'application/json'}}),
      body: JSON.stringify({{ lang_preset: id, tts_language: langs[id], tts_voice: voices[id] }})
    }});
    const toast = document.createElement('div');
    toast.style.cssText='position:fixed;bottom:24px;right:24px;background:#22c55e;color:#fff;padding:12px 20px;border-radius:10px;font-size:13px;font-weight:600;z-index:9999;animation:slideUp 0.3s ease';
    toast.innerHTML = `${{uiIcon('check')}} ${{escapeHtml(p.label)}} preset activated`;
    document.body.appendChild(toast);
    setTimeout(()=>toast.remove(), 2500);
  }} catch(e) {{ alert('Failed to save: ' + e); }}
}}

// ── Demo Link ─────────────────────────────────────────────────────────────────
let demoUrl = '';
function initDemo() {{
  // no-op until user clicks generate
}}
async function generateDemo() {{
  const statusEl = document.getElementById('demo-status');
  statusEl.innerHTML = `${{uiIcon('loader')}} Generating session...`;
  try {{
    const response = await fetch('/api/demo-links', {{method:'POST', headers:csrfHeaders()}});
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || result.detail || 'Unable to create demo link');
    demoUrl = result.url;
    document.getElementById('demo-link-box').textContent = demoUrl;
    document.getElementById('demo-link-box').style.display = 'block';
    document.getElementById('copy-demo-btn').style.display = 'inline-flex';
    document.getElementById('open-demo-btn').style.display = 'inline-flex';
    document.getElementById('open-demo-btn').href = demoUrl;
    document.getElementById('demo-iframe').src = demoUrl;
    document.getElementById('demo-iframe').style.display = 'block';
    statusEl.textContent = 'Session ready — share the link or use the preview below';
  }} catch(e) {{
    statusEl.textContent = 'Unable to generate session — ' + e;
  }}
}}
function copyDemoLink() {{
  navigator.clipboard.writeText(demoUrl);
  document.getElementById('copy-demo-btn').innerHTML = `${{uiIcon('check')}} Copied`;
  setTimeout(()=>document.getElementById('copy-demo-btn').innerHTML=`${{uiIcon('copy')}} Copy Link`, 2000);
}}

// ── Boot ────────────────────────────────────────────────────────────────────
loadDashboard();
const phoneCheckoutResult = new URLSearchParams(location.search).get('phone_checkout');
if (phoneCheckoutResult) {{
  const numberNav = [...document.querySelectorAll('.nav-item')].find(item => item.textContent.includes('Buy a Number'));
  if (numberNav) goTo('numbers', numberNav);
  const status = document.getElementById('number-search-status');
  if (status) status.textContent = phoneCheckoutResult === 'success'
    ? 'Payment received. Your number is being provisioned; refresh shortly to see the active order.'
    : 'Stripe Checkout was cancelled. No subscription or number purchase was created.';
}}
</script>
</body>
</html>"""

    return HTMLResponse(content=html)


if __name__ == "__main__":
    import uvicorn
    # Passing the app object avoids importing this module a second time on
    # Windows, which would register the Prometheus collectors twice.
    uvicorn.run(app, host="0.0.0.0", port=8001)
