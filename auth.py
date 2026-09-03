"""Authentication, session-cookie, CSRF, and demo-link helpers."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import os
import secrets
import time
from dataclasses import dataclass
from urllib.parse import quote

import jwt
from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.middleware.base import BaseHTTPMiddleware
from supabase import create_client


COOKIE_SECURE = os.getenv("AUTH_COOKIE_SECURE", "false").lower() in {"1", "true", "yes"}
ACCESS_COOKIE = "__Host-voice_access" if COOKIE_SECURE else "voice_access"
REFRESH_COOKIE = "__Host-voice_refresh" if COOKIE_SECURE else "voice_refresh"
CSRF_COOKIE = "voice_csrf"

PUBLIC_PATHS = {
    "/",
    "/landing",
    "/login",
    "/signup",
    "/forgot-password",
    "/auth/login",
    "/auth/signup",
    "/auth/forgot",
    "/auth/callback",
    "/auth/session",
    "/health",
    "/demo",
    "/api/demo-token",
    "/api/stripe/webhook",
    "/internal/record-call",
    "/metrics",
}

_login_attempts: dict[str, list[float]] = {}


@dataclass
class AuthContext:
    user: object
    access_token: str
    refresh_token: str
    refreshed_session: object | None = None

    @property
    def role(self) -> str:
        metadata = getattr(self.user, "app_metadata", None) or {}
        return metadata.get("role", "viewer")


def _supabase_client():
    url = os.getenv("SUPABASE_URL", "")
    key = os.getenv("SUPABASE_KEY", "")
    if not url or not key:
        raise RuntimeError("SUPABASE_URL and SUPABASE_KEY are required for authentication")
    return create_client(url, key)


async def authenticate_tokens(access_token: str, refresh_token: str) -> AuthContext | None:
    if not access_token and not refresh_token:
        return None

    def validate():
        client = _supabase_client()
        if access_token:
            try:
                response = client.auth.get_user(access_token)
                if response and response.user:
                    return AuthContext(response.user, access_token, refresh_token)
            except Exception:
                pass

        if not refresh_token:
            return None
        try:
            response = client.auth.refresh_session(refresh_token)
            if response.session and response.user:
                return AuthContext(
                    response.user,
                    response.session.access_token,
                    response.session.refresh_token,
                    response.session,
                )
        except Exception:
            return None
        return None

    return await asyncio.to_thread(validate)


async def sign_in(email: str, password: str):
    return await asyncio.to_thread(
        lambda: _supabase_client().auth.sign_in_with_password({"email": email, "password": password})
    )


async def sign_up(email: str, password: str, redirect_to: str, full_name: str = ""):
    return await asyncio.to_thread(
        lambda: _supabase_client().auth.sign_up(
            {
                "email": email,
                "password": password,
                "options": {
                    "email_redirect_to": redirect_to,
                    "data": {"full_name": full_name},
                },
            }
        )
    )


async def send_recovery_email(email: str, redirect_to: str) -> None:
    await asyncio.to_thread(
        lambda: _supabase_client().auth.reset_password_email(
            email, {"redirect_to": redirect_to}
        )
    )


async def establish_session(access_token: str, refresh_token: str):
    return await asyncio.to_thread(
        lambda: _supabase_client().auth.set_session(access_token, refresh_token)
    )


async def update_password(access_token: str, refresh_token: str, password: str):
    def update():
        client = _supabase_client()
        client.auth.set_session(access_token, refresh_token)
        return client.auth.update_user({"password": password})

    return await asyncio.to_thread(update)


async def revoke_session(access_token: str, refresh_token: str) -> None:
    def revoke():
        client = _supabase_client()
        client.auth.set_session(access_token, refresh_token)
        client.auth.sign_out({"scope": "global"})

    try:
        await asyncio.to_thread(revoke)
    except Exception:
        pass


def set_session_cookies(response: Response, session) -> None:
    cookie_args = {
        "httponly": True,
        "secure": COOKIE_SECURE,
        "samesite": "lax",
        "path": "/",
    }
    response.set_cookie(ACCESS_COOKIE, session.access_token, max_age=3600, **cookie_args)
    response.set_cookie(REFRESH_COOKIE, session.refresh_token, max_age=60 * 60 * 24 * 30, **cookie_args)
    response.set_cookie(
        CSRF_COOKIE,
        secrets.token_urlsafe(32),
        max_age=60 * 60 * 24 * 30,
        httponly=False,
        secure=COOKIE_SECURE,
        samesite="lax",
        path="/",
    )


def clear_session_cookies(response: Response) -> None:
    for name in (ACCESS_COOKIE, REFRESH_COOKIE, CSRF_COOKIE):
        response.delete_cookie(name, path="/", secure=COOKIE_SECURE, samesite="lax")


def is_admin(request: Request) -> bool:
    context = getattr(request.state, "auth", None)
    return bool(context and context.role in {"owner", "admin"})


def validate_csrf(request: Request) -> bool:
    cookie = request.cookies.get(CSRF_COOKIE, "")
    header = request.headers.get("X-CSRF-Token", "")
    return bool(cookie and header and hmac.compare_digest(cookie, header))


def validate_internal_token(request: Request) -> bool:
    expected = os.getenv("INTERNAL_API_TOKEN", "")
    supplied = request.headers.get("X-Internal-Token", "")
    authorization = request.headers.get("Authorization", "")
    if not supplied and authorization.startswith("Bearer "):
        supplied = authorization.removeprefix("Bearer ").strip()
    return bool(expected and supplied and hmac.compare_digest(expected, supplied))


def allow_login_attempt(request: Request, email: str) -> bool:
    key = f"{request.client.host if request.client else 'unknown'}:{email.lower()}"
    now = time.time()
    recent = [stamp for stamp in _login_attempts.get(key, []) if now - stamp < 900]
    if len(recent) >= 5:
        _login_attempts[key] = recent
        return False
    recent.append(now)
    _login_attempts[key] = recent
    return True


class AuthenticationMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path.rstrip("/") or "/"
        if path in PUBLIC_PATHS:
            response = await call_next(request)
            return _secure_response(response)

        context = await authenticate_tokens(
            request.cookies.get(ACCESS_COOKIE, ""),
            request.cookies.get(REFRESH_COOKIE, ""),
        )
        if context is None:
            if path.startswith("/api/") or path.startswith("/internal/"):
                return JSONResponse({"error": "authentication_required"}, status_code=401)
            destination = quote(path if path.startswith("/") else "/")
            return RedirectResponse(f"/login?next={destination}", status_code=303)

        request.state.auth = context
        request.state.user = context.user
        request.state.access_token = context.access_token

        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and not validate_csrf(request):
            return JSONResponse({"error": "invalid_csrf_token"}, status_code=403)

        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        if context.refreshed_session:
            set_session_cookies(response, context.refreshed_session)
        return _secure_response(response)


def _secure_response(response: Response) -> Response:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), geolocation=(), payment=()")
    if COOKIE_SECURE:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


def _page(title: str, body: str, script: str = "") -> HTMLResponse:
    return HTMLResponse(
        f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)} | RapidX AI</title><style>
:root{{--bg:#070707;--card:rgba(16,16,16,.92);--line:#292929;--text:#f5f5f5;--muted:#969696;--primary:#ff6b1a;--primary-soft:#ffad7a;--danger:#fda4af}}
*{{box-sizing:border-box}} html{{color-scheme:dark}} body{{margin:0;min-height:100vh;background:var(--bg);color:var(--text);font-family:Inter,ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif;-webkit-font-smoothing:antialiased}}
body{{background-image:linear-gradient(rgba(255,255,255,.018) 1px,transparent 1px),linear-gradient(90deg,rgba(255,255,255,.018) 1px,transparent 1px);background-size:28px 28px}}
body:before,body:after{{content:"";position:fixed;z-index:0;border-radius:999px;filter:blur(18px);pointer-events:none}}
body:before{{width:460px;height:460px;left:-190px;top:-190px;background:radial-gradient(circle,rgba(255,107,26,.18),transparent 68%)}}
body:after{{width:520px;height:520px;right:-230px;bottom:-250px;background:radial-gradient(circle,rgba(255,107,26,.09),transparent 70%)}}
.auth-shell{{position:relative;z-index:1;display:grid;grid-template-columns:minmax(330px,.9fr) minmax(420px,1.1fr);min-height:100vh}}
.brand-panel{{position:relative;overflow:hidden;display:flex;flex-direction:column;justify-content:space-between;padding:44px 52px;border-right:1px solid var(--line);background:linear-gradient(155deg,rgba(255,107,26,.075),transparent 48%)}}
.brand-panel:after{{content:"";position:absolute;width:360px;height:360px;right:-180px;top:26%;border:1px solid rgba(255,107,26,.2);border-radius:50%;box-shadow:0 0 0 55px rgba(255,107,26,.03),0 0 0 110px rgba(255,255,255,.018)}}
.brand{{position:relative;z-index:1;display:flex;align-items:center;gap:12px;color:#fff;font-size:18px;font-weight:750;letter-spacing:-.02em}}
.brand-mark{{display:grid;place-items:center;width:38px;height:38px;border-radius:10px;background:linear-gradient(145deg,#ff7d38,#f4510b);box-shadow:0 10px 30px rgba(255,107,26,.28),inset 0 1px rgba(255,255,255,.2);color:#160a03;font-size:15px;font-weight:900}}
.brand-copy{{position:relative;z-index:1;max-width:470px;margin:auto 0}}
.eyebrow{{display:inline-flex;align-items:center;gap:8px;margin-bottom:22px;color:var(--primary-soft);font-size:12px;font-weight:750;letter-spacing:.14em;text-transform:uppercase}}
.eyebrow:before{{content:"";width:22px;height:1px;background:var(--primary)}}
.brand-copy h2{{max-width:440px;margin:0;font-size:clamp(34px,4vw,58px);line-height:1.05;letter-spacing:-.055em}}
.brand-copy h2 span{{background:linear-gradient(100deg,#ff8b4d,var(--primary-soft));-webkit-background-clip:text;background-clip:text;color:transparent}}
.brand-copy>p{{max-width:430px;margin:22px 0 0;color:var(--muted);font-size:16px;line-height:1.75}}
.trust-row{{position:relative;z-index:1;display:flex;align-items:center;gap:10px;color:#6f809a;font-size:12px}}
.status-dot{{width:7px;height:7px;border-radius:50%;background:#34d399;box-shadow:0 0 12px #34d399}}
.form-panel{{display:grid;place-items:center;padding:36px}}
.card{{width:min(440px,100%);padding:38px;border:1px solid var(--line);border-radius:14px;background:var(--card);box-shadow:0 28px 90px rgba(0,0,0,.46);backdrop-filter:blur(22px)}}
.card:before{{content:"";display:block;width:42px;height:3px;margin-bottom:28px;border-radius:99px;background:linear-gradient(90deg,var(--primary),var(--primary-soft))}}
h1{{margin:0 0 10px;font-size:30px;line-height:1.15;letter-spacing:-.04em}} p{{margin:0 0 4px;color:var(--muted);line-height:1.6;font-size:14px}} label{{display:block;margin:20px 0 8px;color:#c9d3e3;font-size:12px;font-weight:650;letter-spacing:.025em}}
input{{width:100%;height:50px;padding:0 15px;border:1px solid #303030;border-radius:9px;outline:none;background:#0a0a0a;color:#fff;font:inherit;transition:border-color .2s,box-shadow .2s,background .2s}}
input::placeholder{{color:#595959}} input:hover{{border-color:#484848}} input:focus{{border-color:var(--primary);background:#0d0d0d;box-shadow:0 0 0 4px rgba(255,107,26,.12)}}
button{{width:100%;height:50px;margin-top:24px;border:0;border-radius:9px;background:var(--primary);box-shadow:0 12px 28px rgba(255,107,26,.18);color:#160a03;font:inherit;font-weight:750;cursor:pointer;transition:transform .18s,box-shadow .18s,background .18s,opacity .18s}}
button:hover:not(:disabled){{transform:translateY(-1px);background:#ff7d38;box-shadow:0 16px 35px rgba(255,107,26,.27)}} button:active:not(:disabled){{transform:translateY(0)}} button:disabled{{cursor:wait;opacity:.62}}
a{{color:var(--primary-soft);text-decoration:none;font-weight:650}} a:hover{{color:#ffc29f;text-decoration:underline}} .card>p:last-child{{margin-top:18px;text-align:center;font-size:13px}}
#message{{min-height:22px;margin-top:14px;color:var(--danger);font-size:13px;line-height:1.45;text-align:center}}
@media(max-width:820px){{.auth-shell{{display:block}}.brand-panel{{min-height:auto;padding:24px;border:0;border-bottom:1px solid var(--line)}}.brand-copy,.trust-row{{display:none}}.form-panel{{min-height:calc(100vh - 87px);padding:26px 18px}}.card{{padding:30px 24px;border-radius:20px}}}}
@media(max-width:420px){{.brand-panel{{padding:20px}}.form-panel{{place-items:start center;padding-top:32px}}h1{{font-size:27px}}}}
</style></head><body><div class="auth-shell"><aside class="brand-panel">
<div class="brand"><div class="brand-mark">RX</div><span>RapidX AI</span></div>
<div class="brand-copy"><div class="eyebrow">AI voice infrastructure</div><h2>Conversations that <span>move business forward.</span></h2><p>Build, launch, and monitor intelligent voice agents from one focused workspace.</p></div>
<div class="trust-row"><span class="status-dot"></span><span>Secure authentication powered by Supabase</span></div>
</aside><section class="form-panel"><main class="card">{body}</main></section></div><script>{script}</script></body></html>""",
        headers={"Cache-Control": "no-store"},
    )


def login_page(next_path: str = "/dashboard") -> HTMLResponse:
    safe_next = (
        next_path
        if next_path.startswith("/") and not next_path.startswith("//") and "\\" not in next_path
        else "/dashboard"
    )
    safe_next_json = json.dumps(safe_next).replace("<", "\\u003c")
    body = """<h1>Welcome back</h1><p>Sign in to continue to your workspace.</p>
<label>Email address</label><input id="email" type="email" autocomplete="username" placeholder="you@company.com" required>
<label>Password</label><input id="password" type="password" autocomplete="current-password" placeholder="Enter your password" required>
<button id="submit">Sign in</button><div id="message"></div>
<p><a href="/forgot-password">Forgot password?</a></p>
<p>New here? <a href="/signup">Create an account</a></p>"""
    script = f"""
const button=document.getElementById('submit'),message=document.getElementById('message');
const emailInput=document.getElementById('email'),passwordInput=document.getElementById('password');
button.onclick=async()=>{{button.disabled=true;message.textContent='Signing in…';
try{{const response=await fetch('/auth/login',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{email:emailInput.value,password:passwordInput.value}})}});
const data=await response.json();if(!response.ok)throw new Error(data.error||'Sign in failed');location.href={safe_next_json};}}
catch(error){{message.textContent=error.message;button.disabled=false;}}}};
document.addEventListener('keydown',event=>{{if(event.key==='Enter')button.click();}});"""
    return _page("Sign in", body, script)


def signup_page() -> HTMLResponse:
    body = """<h1>Create your account</h1><p>Start building better customer conversations.</p>
<label>Full name</label><input id="full-name" type="text" autocomplete="name" placeholder="Your name" required>
<label>Email address</label><input id="email" type="email" autocomplete="username" placeholder="you@company.com" required>
<label>Password</label><input id="password" type="password" autocomplete="new-password" minlength="12" placeholder="At least 12 characters" required>
<label>Confirm password</label><input id="confirm-password" type="password" autocomplete="new-password" minlength="12" placeholder="Repeat your password" required>
<button id="submit">Create account</button><div id="message"></div>
<p>Already registered? <a href="/login">Sign in</a></p>"""
    script = """
const button=document.getElementById('submit'),message=document.getElementById('message');
const nameInput=document.getElementById('full-name'),emailInput=document.getElementById('email'),passwordInput=document.getElementById('password'),confirmInput=document.getElementById('confirm-password');
button.onclick=async()=>{if(passwordInput.value.length<12){message.textContent='Password must be at least 12 characters.';return;}
if(!nameInput.value.trim()){message.textContent='Please enter your name.';return;}
if(passwordInput.value!==confirmInput.value){message.textContent='Passwords do not match.';return;}
button.disabled=true;message.textContent='Creating account...';
try{const response=await fetch('/auth/signup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({full_name:nameInput.value,email:emailInput.value,password:passwordInput.value})});
const data=await response.json();if(!response.ok)throw new Error(data.error||'Account creation failed');
if(data.status==='confirmation_required'){message.style.color='#86efac';message.textContent='Account created. Check your email to confirm it, then sign in.';button.disabled=false;return;}
location.href='/dashboard';}catch(error){message.textContent=error.message;button.disabled=false;}};
document.addEventListener('keydown',event=>{if(event.key==='Enter')button.click();});"""
    return _page("Create account", body, script)


def forgot_page() -> HTMLResponse:
    body = """<h1>Reset password</h1><p>Enter your email. If an account exists, we’ll send a recovery link.</p>
<label>Email</label><input id="email" type="email" autocomplete="email" required>
<button id="submit">Send recovery link</button><div id="message"></div><p><a href="/login">Back to sign in</a></p>"""
    script = """const submitButton=document.getElementById('submit'),emailInput=document.getElementById('email'),message=document.getElementById('message');submitButton.onclick=async()=>{submitButton.disabled=true;await fetch('/auth/forgot',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({email:emailInput.value})});message.style.color='#86efac';message.textContent='If that account exists, a recovery email has been sent.';}"""
    return _page("Reset password", body, script)


def callback_page() -> HTMLResponse:
    body = """<h1>Verifying session</h1><p id="message">Please wait…</p>"""
    script = """
const message=document.getElementById('message');
const params=new URLSearchParams(location.hash.slice(1));
const query=new URLSearchParams(location.search);
const access=params.get('access_token')||query.get('access_token');
const refresh=params.get('refresh_token')||query.get('refresh_token');
const type=params.get('type')||query.get('type');
if(!access||!refresh){message.textContent='The recovery link is invalid or expired.';}
else{fetch('/auth/session',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({access_token:access,refresh_token:refresh})})
.then(async r=>{if(!r.ok)throw new Error('Unable to verify session');location.replace(['recovery','invite'].includes(type)?'/reset-password':'/dashboard');})
.catch(e=>message.textContent=e.message);}"""
    return _page("Verify session", body, script)


def reset_page() -> HTMLResponse:
    body = """<h1>Choose a new password</h1><p>Use at least 12 characters.</p>
<label>New password</label><input id="password" type="password" autocomplete="new-password" minlength="12">
<button id="submit">Update password</button><div id="message"></div>"""
    script = """
function cookie(name){return document.cookie.split('; ').find(v=>v.startsWith(name+'='))?.split('=').slice(1).join('=')||'';}
const submitButton=document.getElementById('submit'),passwordInput=document.getElementById('password'),message=document.getElementById('message');
submitButton.onclick=async()=>{if(passwordInput.value.length<12){message.textContent='Password must be at least 12 characters.';return;}
const response=await fetch('/auth/reset-password',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':decodeURIComponent(cookie('voice_csrf'))},body:JSON.stringify({password:passwordInput.value})});
const data=await response.json();if(!response.ok){message.textContent=data.error||'Update failed';return;}location.replace('/dashboard');};"""
    return _page("New password", body, script)


def _demo_secret() -> str:
    secret = os.getenv("DEMO_LINK_SECRET") or os.getenv("AUTH_SESSION_SECRET") or os.getenv("LIVEKIT_API_SECRET")
    if not secret:
        raise RuntimeError("DEMO_LINK_SECRET is required")
    return hashlib.sha256(f"voice-demo:{secret}".encode()).hexdigest()


def create_demo_share(
    user_id: str,
    organization_id: str | None = None,
    expires_minutes: int = 60,
) -> str:
    now = int(time.time())
    claims = {
        "sub": user_id,
        "scope": "demo",
        "iat": now,
        "exp": now + expires_minutes * 60,
        "jti": secrets.token_urlsafe(16),
    }
    if organization_id:
        claims["org"] = organization_id
    return jwt.encode(
        claims,
        _demo_secret(),
        algorithm="HS256",
    )


def verify_demo_share(token: str) -> dict | None:
    if not token:
        return None
    try:
        claims = jwt.decode(token, _demo_secret(), algorithms=["HS256"])
        return claims if claims.get("scope") == "demo" else None
    except Exception:
        return None
