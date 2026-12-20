"""
Web version of the Amverio agent prototype.

Serves EVERY registered domain (domain.DOMAIN_IDS) at once -- the browser
chat UI shows a picker screen first ("who would you like to talk to?"),
and each conversation thread remembers which domain it started as. This is
different from chat.py, the terminal harness, which has no picker and so
still runs as a single domain picked by the AMVERIO_DOMAIN environment
variable.

Each browser tab/session keeps its own conversation by sending a
`thread_id` with every message after calling POST /api/new-thread with a
`domain`; the "New order"/"New donation" button in the UI starts a fresh
thread in the SAME domain, and "Switch agent" goes back to the picker.

This is still a demo: thread history lives in memory and is lost on
restart/redeploy. No auth, no rate limiting -- fine for a demo subdomain,
not for production traffic.
"""

import os
import re
import json
import time
import uuid
import secrets
import logging
from datetime import datetime

# Load .env file if present
_env_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
if os.path.exists(_env_file):
    try:
        with open(_env_file) as _f:
            for _line in _f:
                _line = _line.strip()
                if _line and not _line.startswith("#") and "=" in _line:
                    _k, _v = _line.split("=", 1)
                    os.environ.setdefault(_k.strip(), _v.strip().strip("'\""))
    except Exception:
        pass

from fastapi import FastAPI, HTTPException, Request, Response, Header, Cookie, Depends, BackgroundTasks
from fastapi.responses import FileResponse, PlainTextResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import Optional
from openai import OpenAI

import domain
import data
import db
import contact as contact_form
import chat as chat_engine
from twilio.request_validator import RequestValidator
import whatsapp as whatsapp_layer
import meta_whatsapp
import messenger
import cms as cms_content
from twilio.twiml.messaging_response import MessagingResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("amverio")

# Models:
# - PUBLIC_MODEL: used for open public demo visitors (fast, inexpensive, safe)
# - PRO_MODEL: used for authenticated BAs / internal team (premier model, unconstrained)
PUBLIC_MODEL = os.environ.get("AMVERIO_PUBLIC_MODEL", "gpt-4o-mini").strip()
PRO_MODEL = os.environ.get("AMVERIO_PRO_MODEL", os.environ.get("AMVERIO_MODEL", "gpt-4o")).strip()

# Limits for Public Demo
PUBLIC_MAX_INPUT_CHARS = 500
PUBLIC_MAX_TOOL_HOPS = 3
PUBLIC_MAX_TURNS = 14          # 7 user turns + 7 agent replies
PUBLIC_MAX_COMPLETION_TOKENS = 350
PUBLIC_RATE_LIMIT_WINDOW = 600 # 10 minutes
PUBLIC_MAX_REQUESTS_PER_WINDOW = 15
PUBLIC_MAX_REQUESTS_PER_DAY = 50

# Limits for Authenticated BA / Pro Demo
PRO_MAX_INPUT_CHARS = 4000
PRO_MAX_TOOL_HOPS = 6
PRO_MAX_TURNS = 60
PRO_MAX_COMPLETION_TOKENS = 1200

THREAD_TTL_SECONDS = 60 * 60 * 6  # drop threads untouched for 6h

# Public IP rate tracking: {ip: {"window": [timestamps], "day": [timestamps]}}
_public_ip_requests: dict[str, dict[str, list[float]]] = {}


def _check_public_rate_limit(ip: str) -> None:
    now = time.time()
    data = _public_ip_requests.setdefault(ip, {"window": [], "day": []})
    data["window"] = [t for t in data["window"] if now - t < PUBLIC_RATE_LIMIT_WINDOW]
    if len(data["window"]) >= PUBLIC_MAX_REQUESTS_PER_WINDOW:
        retry_after = int(PUBLIC_RATE_LIMIT_WINDOW - (now - data["window"][0]))
        raise HTTPException(
            status_code=429,
            detail=f"Public demo rate limit reached (15 messages / 10 min). Please try again in {max(1, retry_after)}s, or sign in as an authorized BA.",
        )
    data["day"] = [t for t in data["day"] if now - t < 86400]
    if len(data["day"]) >= PUBLIC_MAX_REQUESTS_PER_DAY:
        raise HTTPException(
            status_code=429,
            detail="Daily public demo message limit reached. Please contact Amverio for full access or sign in with BA credentials.",
        )
    data["window"].append(now)
    data["day"].append(now)

_here = os.path.dirname(os.path.abspath(__file__))

# One OpenAI-format tool list per domain, built lazily and cached -- avoids
# rebuilding the same translation on every request.
_openai_tools_cache: dict = {}


def _openai_tools_for(domain_id: str) -> list:
    if domain_id not in _openai_tools_cache:
        cfg = domain.get_domain(domain_id)
        _openai_tools_cache[domain_id] = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["input_schema"],
                },
            }
            for t in cfg["tool_schemas"]
        ]
    return _openai_tools_cache[domain_id]


def _system_prompt(domain_id: str) -> str:
    # Re-grounded on every new thread so the date is always "now", not
    # whenever the server process happened to start.
    cfg = domain.get_domain(domain_id)
    now = datetime.now()
    return (
        f"Today's date is {now.strftime('%A, %Y-%m-%d')}, current time {now.strftime('%H:%M')}.\n\n"
        + cfg["system_prompt_base"]
    )


def run_tool(domain_id: str, name: str, tool_input: dict) -> dict:
    tool_functions = domain.get_domain(domain_id)["tool_functions"]
    fn = tool_functions.get(name)
    if fn is None:
        log.error("run_tool error: Unknown tool %r for domain %r (input=%s)", name, domain_id, tool_input)
        return {"error": f"Unknown tool: {name}"}
    try:
        log.info("Executing tool: domain=%s tool=%s args=%s", domain_id, name, tool_input)
        result = fn(**tool_input)
        if isinstance(result, dict) and result.get("success") is False:
            log.warning("Tool %s returned failure: %s (args=%s)", name, result.get("reason"), tool_input)
        else:
            log.info("Tool %s succeeded (args=%s)", name, tool_input)
        return result
    except Exception as e:
        log.exception("Tool execution failed: tool=%s input=%s error=%s", name, tool_input, e)
        return {"error": str(e)}


# ---------------------------------------------------------------------------
# In-memory thread store. Each thread remembers which domain it belongs to,
# so /api/chat never needs the client to resend it (and can't be tricked
# into switching a thread's domain mid-conversation).
# {thread_id: {"domain": str, "messages": [...], "last_seen": ts}}
# ---------------------------------------------------------------------------
THREADS: dict[str, dict] = {}


def _evict_stale_threads() -> None:
    cutoff = time.time() - THREAD_TTL_SECONDS
    stale = [tid for tid, t in THREADS.items() if t["last_seen"] < cutoff]
    for tid in stale:
        del THREADS[tid]


def _client() -> OpenAI:
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise HTTPException(status_code=500, detail="Server is missing OPENAI_API_KEY.")
    return OpenAI(api_key=api_key)


class NewThreadRequest(BaseModel):
    domain: str


class ChatRequest(BaseModel):
    thread_id: str
    message: str


class ChatResponse(BaseModel):
    thread_id: str
    reply: str


class ContactRequest(BaseModel):
    name: str = ""
    email: str = ""
    phone: str = ""
    company: str = ""
    interest: str = ""
    message: str = ""
    website: str = ""  # honeypot: real visitors never fill this in


app = FastAPI(title="Amverio Demo")


@app.get("/healthz")
def healthz():
    return {"ok": True, "domains": domain.DOMAIN_IDS}


@app.get("/api/domains")
def domains():
    # Public branding only (no tool schemas/functions) -- the picker screen
    # renders one card per entry.
    return {"domains": domain.list_domains()}


@app.post("/api/new-thread")
def new_thread(req: NewThreadRequest):
    try:
        domain.get_domain(req.domain)
    except KeyError:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown domain: {req.domain!r}. Expected one of: {', '.join(domain.DOMAIN_IDS)}",
        )

    _evict_stale_threads()
    thread_id = str(uuid.uuid4())
    THREADS[thread_id] = {
        "domain": req.domain,
        "messages": [{"role": "system", "content": _system_prompt(req.domain)}],
        "last_seen": time.time(),
    }
    return {"thread_id": thread_id, "domain": req.domain}


# ---------------------------------------------------------------------------
# Client Admin / BA Portal Auth & Session Management
# ---------------------------------------------------------------------------
ADMIN_USERNAME = os.environ.get("AMVERIO_ADMIN_USERNAME", "admin").strip()
ADMIN_PASSWORD = os.environ.get("AMVERIO_ADMIN_PASSWORD", "amverio2026").strip()
_admin_sessions: set[str] = set()
_login_failures: dict[str, list[float]] = {}


def _check_login_rate_limit(ip: str) -> None:
    now = time.time()
    attempts = [t for t in _login_failures.get(ip, []) if now - t < 300]
    if len(attempts) >= 5:
        raise HTTPException(status_code=429, detail="Too many failed login attempts. Please wait 5 minutes.")
    _login_failures[ip] = attempts


def _is_authenticated_admin(request: Request) -> bool:
    auth = request.headers.get("authorization")
    if auth and auth.startswith("Bearer "):
        token = auth.split("Bearer ", 1)[1].strip()
        if token in _admin_sessions:
            return True
    cookie_token = request.cookies.get("amverio_admin_token")
    if cookie_token and cookie_token in _admin_sessions:
        return True
    header_token = request.headers.get("x-admin-token")
    if header_token and header_token in _admin_sessions:
        return True
    return False


def _require_admin(
    request: Request,
    authorization: Optional[str] = Header(None),
    amverio_admin_token: Optional[str] = Cookie(None),
) -> str:
    token = None
    if authorization and authorization.startswith("Bearer "):
        token = authorization.split("Bearer ", 1)[1].strip()
    elif amverio_admin_token:
        token = amverio_admin_token
    elif "x-admin-token" in request.headers:
        token = request.headers["x-admin-token"]

    if not token or token not in _admin_sessions:
        raise HTTPException(status_code=401, detail="Unauthorized: Please log in to admin portal.")
    return token


@app.get("/api/auth-status")
def auth_status(request: Request):
    is_admin = _is_authenticated_admin(request)
    return {
        "authenticated": is_admin,
        "mode": "pro" if is_admin else "public",
        "model": PRO_MODEL if is_admin else PUBLIC_MODEL,
        "rate_limited": not is_admin,
    }


@app.post("/api/chat", response_model=ChatResponse)
def chat(req: ChatRequest, request: Request):
    message = (req.message or "").strip()
    if not message:
        raise HTTPException(status_code=400, detail="Empty message.")
    if not req.thread_id:
        raise HTTPException(status_code=400, detail="Missing thread_id.")

    is_pro = _is_authenticated_admin(request)
    client_ip = (
        request.headers.get("cf-connecting-ip")
        or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        or (request.client.host if request.client else "unknown")
    )

    if not is_pro:
        # Public visitor guardrails
        if len(message) > PUBLIC_MAX_INPUT_CHARS:
            raise HTTPException(
                status_code=400,
                detail=f"Message too long for public demo (max {PUBLIC_MAX_INPUT_CHARS} characters). Please keep prompts concise.",
            )
        _check_public_rate_limit(client_ip)
    else:
        # BA / Admin unrestricted mode
        if len(message) > PRO_MAX_INPUT_CHARS:
            raise HTTPException(
                status_code=400,
                detail=f"Message exceeds maximum character length ({PRO_MAX_INPUT_CHARS}).",
            )

    _evict_stale_threads()
    thread = THREADS.get(req.thread_id)
    if thread is None:
        raise HTTPException(
            status_code=404,
            detail="Unknown or expired thread_id. Start a new conversation (POST /api/new-thread with a domain).",
        )
    thread["last_seen"] = time.time()
    domain_id = thread["domain"]
    messages = thread["messages"]

    # Public turn ceiling
    if not is_pro and len(messages) >= PUBLIC_MAX_TURNS:
        return ChatResponse(
            thread_id=req.thread_id,
            reply=(
                "You have reached the message limit for this public demo session. "
                "Please click **'Start again'** above to start a fresh conversation, "
                "or sign in with authorized BA credentials for unlimited live demos."
            ),
        )

    # Dynamic tier selection
    selected_model = PRO_MODEL if is_pro else PUBLIC_MODEL
    max_hops = PRO_MAX_TOOL_HOPS if is_pro else PUBLIC_MAX_TOOL_HOPS
    max_tokens = PRO_MAX_COMPLETION_TOKENS if is_pro else PUBLIC_MAX_COMPLETION_TOKENS
    max_turns_retained = PRO_MAX_TURNS if is_pro else PUBLIC_MAX_TURNS

    client = _client()
    log.info("Chat incoming: thread_id=%s domain=%s ip=%s pro=%s message=%r", req.thread_id, domain_id, client_ip, is_pro, message)
    messages.append({"role": "user", "content": message})

    hops = 0
    while True:
        try:
            response = client.chat.completions.create(
                model=selected_model,
                tools=_openai_tools_for(domain_id),
                messages=messages,
                max_tokens=max_tokens,
            )
        except Exception as e:
            log.exception("OpenAI call failed (model=%s, is_pro=%s)", selected_model, is_pro)
            raise HTTPException(status_code=502, detail=f"Upstream model error: {e}")

        msg = response.choices[0].message
        messages.append(msg.model_dump(exclude_none=True))

        if not msg.tool_calls:
            reply = msg.content or ""
            break

        hops += 1
        if hops > max_hops:
            reply = "I've gathered what I can, but reached the tool execution limit for this step. Could you clarify what you'd like to do next?"
            messages.append({"role": "assistant", "content": reply})
            break

        for call in msg.tool_calls:
            args = json.loads(call.function.arguments or "{}")
            result = run_tool(domain_id, call.function.name, args)
            log.info("Chat tool_call finished: thread=%s domain=%s name=%s args=%s -> result=%s", req.thread_id, domain_id, call.function.name, args, result)
            messages.append({
                "role": "tool",
                "tool_call_id": call.id,
                "content": json.dumps(result),
            })

    # Trim overly long threads
    if len(messages) > max_turns_retained:
        messages[:] = [messages[0]] + messages[-(max_turns_retained - 1):]

    log.info("Chat reply sent: thread_id=%s reply_preview=%r", req.thread_id, reply[:120] if reply else "")
    return ChatResponse(thread_id=req.thread_id, reply=reply)


class AdminLoginRequest(BaseModel):
    username: str
    password: str


class OrderStatusUpdate(BaseModel):
    status: str


class ReservationStatusUpdate(BaseModel):
    status: str


_contact_requests: dict = {}
CONTACT_MAX_PER_HOUR = 5
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@app.post("/api/contact")
def contact(req: ContactRequest, request: Request):
    """Website contact form (/contact). Emails the enquiry to the Amverio inbox."""
    if req.website.strip():
        return {"ok": True}  # silently drop bots that fill the honeypot

    name = req.name.strip()[:120]
    email = req.email.strip()[:200]
    message = req.message.strip()[:4000]
    if not name or not email or not message:
        raise HTTPException(status_code=400, detail="Please add your name, email and a message.")
    if not _EMAIL_RE.match(email):
        raise HTTPException(status_code=400, detail="Please check your email address.")

    client_ip = (
        request.headers.get("cf-connecting-ip")
        or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        or (request.client.host if request.client else "unknown")
    )
    now = time.time()
    recent = [t for t in _contact_requests.get(client_ip, []) if now - t < 3600]
    if len(recent) >= CONTACT_MAX_PER_HOUR:
        raise HTTPException(
            status_code=429,
            detail="You've sent several messages already. Please call us on 020 3468 8882.",
        )
    recent.append(now)
    _contact_requests[client_ip] = recent

    sent = contact_form.send_contact_message(
        name=name,
        email=email,
        phone=req.phone.strip()[:40],
        company=req.company.strip()[:160],
        interest=req.interest.strip()[:60],
        message=message,
    )
    if not sent:
        raise HTTPException(
            status_code=502,
            detail="Sorry, we couldn't send your message. Please call us on 020 3468 8882 or email hello@amverio.co.uk.",
        )
    return {"ok": True}


# Free trial applications (/trial). Each entry: (field, label in the email, required, max length)
TRIAL_FIELDS = [
    ("name", "Your name", True, 120),
    ("email", "Email", True, 200),
    ("phone", "Phone", True, 40),
    ("role", "Role", False, 60),
    ("business_name", "Business name", True, 160),
    ("business_type", "Type of business", True, 160),
    ("address", "Business address", True, 300),
    ("website", "Website", False, 300),
    ("website_platform", "Website built with", True, 80),
    ("agent", "Agent wanted", True, 60),
    ("channels", "Channels wanted", False, 200),
    ("opening_hours", "Opening hours", True, 1500),
    ("services", "Services or products, prices and durations", True, 4000),
    ("facilities", "Facilities", False, 1500),
    ("booking_rules", "Booking, cancellation and payment rules", False, 2000),
    ("staff", "Staff, rooms or resources", False, 1500),
    ("faqs", "Common customer questions", False, 3000),
    ("notify_email", "Send booking notifications to", True, 200),
    ("existing_systems", "Existing booking, calendar, POS or CRM tools", False, 500),
    ("notes", "Anything else", False, 3000),
]
_trial_requests: dict = {}
TRIAL_MAX_PER_HOUR = 3


@app.post("/api/trial")
async def trial_application(request: Request):
    """Free trial form (/trial). Emails the application to the Amverio inbox for the team to build the agent."""
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid form data.")
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="Invalid form data.")
    if str(data.get("website_url_confirm", "")).strip():
        return {"ok": True}  # honeypot filled: silently drop bots

    clean, missing = {}, []
    for key, label, required, max_len in TRIAL_FIELDS:
        value = data.get(key, "")
        if isinstance(value, list):
            value = ", ".join(str(v) for v in value)
        value = str(value or "").strip()[:max_len]
        if required and not value:
            missing.append(label)
        clean[key] = value
    if missing:
        raise HTTPException(status_code=400, detail="Please fill in: " + ", ".join(missing) + ".")
    for key in ("email", "notify_email"):
        if not _EMAIL_RE.match(clean[key]):
            raise HTTPException(status_code=400, detail="Please check the email addresses.")
    if not data.get("consent"):
        raise HTTPException(status_code=400, detail="Please tick the box to agree to be contacted about your trial.")

    client_ip = (
        request.headers.get("cf-connecting-ip")
        or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        or (request.client.host if request.client else "unknown")
    )
    now = time.time()
    recent = [t for t in _trial_requests.get(client_ip, []) if now - t < 3600]
    if len(recent) >= TRIAL_MAX_PER_HOUR:
        raise HTTPException(status_code=429, detail="You've sent several applications already. Please call us on 020 3468 8882.")
    recent.append(now)
    _trial_requests[client_ip] = recent

    sent = contact_form.send_trial_request(
        [(label, clean[key]) for key, label, _, _ in TRIAL_FIELDS],
        business_name=clean["business_name"], agent=clean["agent"], name=clean["name"], email=clean["email"],
    )
    if not sent:
        raise HTTPException(
            status_code=502,
            detail="Sorry, we couldn't send your application. Please call us on 020 3468 8882 or email hello@amverio.co.uk.",
        )
    return {"ok": True}


@app.post("/api/admin/login")
def admin_login(req: AdminLoginRequest, request: Request, response: Response):
    client_ip = (
        request.headers.get("cf-connecting-ip")
        or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        or (request.client.host if request.client else "unknown")
    )
    _check_login_rate_limit(client_ip)

    user_input = (req.username or "").strip()
    pass_input = (req.password or "").strip()

    valid_user = bool(ADMIN_USERNAME) and secrets.compare_digest(user_input, ADMIN_USERNAME)
    valid_pass = bool(ADMIN_PASSWORD) and secrets.compare_digest(pass_input, ADMIN_PASSWORD)

    if valid_user and valid_pass:
        _login_failures.pop(client_ip, None)
        token = str(uuid.uuid4())
        _admin_sessions.add(token)
        response.set_cookie(
            key="amverio_admin_token",
            value=token,
            httponly=True,
            secure=True,
            samesite="lax",
            max_age=86400 * 7,
        )
        return {"ok": True, "token": token, "username": user_input}

    now = time.time()
    attempts = [t for t in _login_failures.get(client_ip, []) if now - t < 300]
    attempts.append(now)
    _login_failures[client_ip] = attempts
    raise HTTPException(status_code=401, detail="Invalid username or password.")


@app.post("/api/admin/logout")
def admin_logout(response: Response, token: str = Depends(_require_admin)):
    _admin_sessions.discard(token)
    response.delete_cookie(key="amverio_admin_token")
    return {"ok": True}


@app.get("/api/admin/check-auth")
def admin_check_auth(token: str = Depends(_require_admin)):
    return {"authenticated": True, "username": ADMIN_USERNAME}


@app.get("/api/admin/overview")
def admin_overview(_token: str = Depends(_require_admin)):
    orders = db.get_orders()
    reservations = db.get_reservations()
    total_sales = sum(float(o.get("total", 0)) for o in orders)
    orders_count = len(orders)
    avg_order_value = round(total_sales / orders_count, 2) if orders_count else 0.0
    active_reservations = sum(1 for r in reservations if r.get("status") in ("CONFIRMED", "SEATED"))

    return {
        "business": {
            "name": data.BUSINESS.get("name", "The Copper Fork"),
            "cuisine": data.BUSINESS.get("cuisine", "Modern British bistro & grill"),
            "currency": data.BUSINESS.get("currency", "GBP"),
            "address": data.BUSINESS.get("address", "14 Mill Lane"),
        },
        "stats": {
            "total_sales": round(total_sales, 2),
            "orders_count": orders_count,
            "reservations_count": len(reservations),
            "active_reservations": active_reservations,
            "avg_order_value": avg_order_value,
            "currency_symbol": "£",
            "active_threads": len(THREADS),
        },
        "recent_orders": orders[:8],
        "recent_reservations": reservations[:8],
    }


@app.get("/api/admin/orders")
def admin_orders(_token: str = Depends(_require_admin)):
    return {"orders": db.get_orders()}


@app.api_route("/order-success", methods=["GET", "HEAD"])
@app.api_route("/order-success/", methods=["GET", "HEAD"])
def order_success_page(request: Request, order_id: Optional[str] = None, session_id: Optional[str] = None):
    """Callback landing page when customer finishes Stripe checkout."""
    if order_id:
        db.update_order_status(order_id, "PAID")
        log.info("Order %s automatically marked as PAID upon checkout completion", order_id)
    return FileResponse(os.path.join(_here, "static", "order-success.html"))


STRIPE_WEBHOOK_TOLERANCE = 300  # seconds, Stripe's recommended default


def _stripe_signature_ok(body: bytes, header: str, secret: str, now: Optional[float] = None) -> bool:
    """Check a Stripe-Signature header (t=...,v1=...) against the raw body."""
    import hashlib
    import hmac
    timestamp, signatures = None, []
    for part in header.split(","):
        key, _, value = part.strip().partition("=")
        if key == "t":
            timestamp = value
        elif key == "v1":
            signatures.append(value)
    if not timestamp or not signatures:
        return False
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    if abs((now if now is not None else time.time()) - ts) > STRIPE_WEBHOOK_TOLERANCE:
        return False
    expected = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, sig) for sig in signatures)


@app.post("/api/stripe/webhook")
@app.post("/webhook/stripe")
async def stripe_webhook(request: Request):
    """Stripe Webhook handler to automatically mark orders as PAID on successful payment.

    Every request must carry a valid Stripe-Signature for STRIPE_WEBHOOK_SECRET;
    without the secret set, all webhook calls are refused.
    """
    body = await request.body()
    secret = os.environ.get("STRIPE_WEBHOOK_SECRET", "").strip()
    if not secret:
        log.warning("Stripe webhook refused: STRIPE_WEBHOOK_SECRET is not set")
        raise HTTPException(status_code=503, detail="Webhook not configured")
    if not _stripe_signature_ok(body, request.headers.get("stripe-signature", ""), secret):
        log.warning("Stripe webhook refused: invalid signature")
        raise HTTPException(status_code=400, detail="Invalid signature")
    try:
        event = json.loads(body.decode("utf-8"))
    except Exception as e:
        log.warning("Invalid Stripe webhook payload: %s", e)
        raise HTTPException(status_code=400, detail="Invalid payload")

    event_type = event.get("type", "")
    log.info("Stripe webhook received: %s", event_type)

    if event_type in ("checkout.session.completed", "payment_intent.succeeded"):
        data_obj = event.get("data", {}).get("object", {})
        metadata = data_obj.get("metadata", {}) or {}
        order_id = metadata.get("order_id") or data_obj.get("client_reference_id")
        if order_id:
            db.update_order_status(order_id, "PAID")
            log.info("Stripe Webhook: Order %s updated to PAID", order_id)

    return {"status": "success", "received": True}


@app.get("/api/orders/{order_id}")
def get_order_endpoint(order_id: str):
    """Retrieve public order status for receipt page or customer lookup."""
    order = db.get_order(order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    return {"order": order}


@app.post("/api/admin/orders/{order_id}/mark-paid")
def admin_mark_order_paid(order_id: str, _token: str = Depends(_require_admin)):
    """Allow admin to mark an order as PAID."""
    order = db.update_order_status(order_id, "PAID")
    if not order:
        raise HTTPException(status_code=404, detail=f"Order {order_id} not found.")
    return {"ok": True, "order": order}


@app.post("/api/admin/orders/{order_id}/status")
def admin_update_order_status(order_id: str, req: OrderStatusUpdate, _token: str = Depends(_require_admin)):
    new_status = req.status.strip().upper()
    order = db.update_order_status(order_id, new_status)
    if order:
        return {"ok": True, "order": order}
    raise HTTPException(status_code=404, detail=f"Order {order_id} not found.")


@app.get("/api/admin/reservations")
def admin_reservations(_token: str = Depends(_require_admin)):
    return {"reservations": db.get_reservations()}


@app.post("/api/admin/reservations/{res_id}/status")
def admin_update_reservation_status(res_id: str, req: ReservationStatusUpdate, _token: str = Depends(_require_admin)):
    res = db.update_reservation_status(res_id, req.status)
    if res:
        return {"ok": True, "reservation": res}
    raise HTTPException(status_code=404, detail=f"Reservation {res_id} not found.")


@app.get("/api/admin/menu")
def admin_menu(_token: str = Depends(_require_admin)):
    return {
        "menu": data.MENU,
        "tables": data.TABLES,
        "business": {
            "name": data.BUSINESS.get("name"),
            "cuisine": data.BUSINESS.get("cuisine"),
            "currency": data.BUSINESS.get("currency"),
            "address": data.BUSINESS.get("address"),
        },
    }


# ---------------------------------------------------------------------------
# Twilio WhatsApp Webhook Endpoint
# ---------------------------------------------------------------------------
_processed_message_sids: dict[str, float] = {}
MESSAGE_SID_TTL_SECONDS = 3600  # retain SIDs for 1 hour for idempotency


def _evict_stale_message_sids() -> None:
    now = time.time()
    stale = [sid for sid, t in _processed_message_sids.items() if now - t > MESSAGE_SID_TTL_SECONDS]
    for sid in stale:
        _processed_message_sids.pop(sid, None)


# Formatting helpers now live in whatsapp.py (shared with the Meta Cloud API path);
# the old private names are kept so existing callers and tests keep working.
_format_for_whatsapp = whatsapp_layer.format_for_whatsapp
_split_whatsapp_message = whatsapp_layer.split_message


def _validate_twilio_signature(request: Request, form_data: dict) -> bool:
    """
    Validates X-Twilio-Signature header using Twilio's RequestValidator.
    Rejects requests without valid signatures or missing auth tokens.
    """
    auth_token = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
    if not auth_token:
        log.warning("Rejecting Twilio webhook: TWILIO_AUTH_TOKEN is not configured.")
        return False

    signature = request.headers.get("x-twilio-signature") or request.headers.get("X-Twilio-Signature")
    if not signature:
        log.warning("Rejecting Twilio webhook: missing X-Twilio-Signature header.")
        return False

    validator = RequestValidator(auth_token)

    override_url = os.environ.get("TWILIO_WEBHOOK_URL", "").strip()
    if override_url:
        candidates = [override_url]
    else:
        proto = request.headers.get("x-forwarded-proto", request.url.scheme)
        host = request.headers.get("x-forwarded-host", request.headers.get("host", request.url.netloc))
        url_with_proxy = f"{proto}://{host}{request.url.path}"
        candidates = [url_with_proxy, str(request.url)]

    for u in candidates:
        if validator.validate(u, form_data, signature):
            return True

    log.warning("Rejecting Twilio webhook: signature verification failed for URLs: %s", candidates)
    return False


@app.get("/webhooks/twilio/whatsapp")
def twilio_whatsapp_info():
    return {
        "status": "ready",
        "description": "Amverio Twilio WhatsApp webhook endpoint (HTTP POST expected)",
    }


@app.post("/webhooks/twilio/whatsapp")
async def twilio_whatsapp_webhook(request: Request):
    """
    Twilio WhatsApp incoming message webhook.
    Validates signature, enforces idempotency, calls chat.respond(),
    splits long replies, and returns TwiML MessagingResponse.
    """
    form = await request.form()
    form_data = {k: str(v) for k, v in form.items()}

    # 1. Signature validation
    if not _validate_twilio_signature(request, form_data):
        raise HTTPException(status_code=403, detail="Invalid Twilio signature.")

    message_sid = form_data.get("MessageSid", "").strip()
    from_number = form_data.get("From", "").strip()
    body = form_data.get("Body", "").strip()
    num_media = int(form_data.get("NumMedia", "0") or "0")

    # 2. Idempotency: ignore duplicate MessageSid
    _evict_stale_message_sids()
    if message_sid:
        if message_sid in _processed_message_sids:
            log.info("Ignoring duplicate MessageSid: %s", message_sid)
            resp = MessagingResponse()
            return Response(content=str(resp), media_type="application/xml")
        _processed_message_sids[message_sid] = time.time()

    # Track 24-hour customer window in database
    if from_number:
        try:
            db.record_whatsapp_inbound(from_number, body)
        except Exception as e:
            log.warning("Could not record WhatsApp inbound timestamp for %s: %s", from_number, e)

    # 3. Handle empty / media-only messages politely
    resp = MessagingResponse()
    if not body:
        if num_media > 0:
            resp.message("Thanks for sharing that! Currently, I can only read text messages. Please send your question or request as text.")
        else:
            resp.message("Hello! Welcome to The Copper Fork. How can I help you today with table bookings or menu orders?")
        return Response(content=str(resp), media_type="application/xml")

    # 4. Drive agent response via chat_engine.respond()
    session_id = from_number or "whatsapp-default"
    try:
        reply_text = chat_engine.respond(session_id=session_id, user_text=body, domain_id="restaurant")
    except Exception as e:
        log.exception("Error generating agent reply for %s: %s", session_id, e)
        reply_text = "I'm having a little trouble right now. Please give us a call at the restaurant or try again shortly."

    # 5. Format for WhatsApp readability (*bold*, links) & split replies > 1600 chars
    reply_text = _format_for_whatsapp(reply_text)
    chunks = _split_whatsapp_message(reply_text, max_length=1500)
    for chunk in chunks:
        resp.message(chunk)

    return Response(content=str(resp), media_type="application/xml")


# ---------------------------------------------------------------------------
# Meta WhatsApp Cloud API Webhook (direct, no Twilio)
#   GET  /webhooks/meta/whatsapp  -> Meta's one-off verification handshake
#   POST /webhooks/meta/whatsapp  -> inbound messages + delivery statuses
# Unlike Twilio, the reply is NOT the HTTP response: Meta needs a fast 200, so the
# agent runs in a background task and the answer goes out via the Graph API.
# ---------------------------------------------------------------------------
META_FALLBACK_REPLY = "I'm having a little trouble right now. Please give us a call at the restaurant or try again shortly."
META_UNSUPPORTED_REPLY = (
    "Thanks for sharing that! Currently, I can only read text messages. "
    "Please send your question or request as text."
)


@app.get("/webhooks/meta/whatsapp")
def meta_whatsapp_verify(request: Request):
    q = request.query_params
    challenge = meta_whatsapp.verify_webhook_challenge(
        q.get("hub.mode"), q.get("hub.verify_token"), q.get("hub.challenge")
    )
    if challenge is None:
        raise HTTPException(status_code=403, detail="Webhook verification failed.")
    return PlainTextResponse(challenge)


def _process_meta_message(from_number: str, msg: dict) -> None:
    """Runs in the background: ask the agent, send the reply. Never raises."""
    text = msg.get("text", "")
    try:
        if not text:
            reply = META_UNSUPPORTED_REPLY
        else:
            try:
                reply = chat_engine.respond(session_id=from_number, user_text=text, domain_id="restaurant")
            except Exception as e:
                log.exception("Error generating agent reply for %s: %s", from_number, e)
                reply = META_FALLBACK_REPLY
        meta_whatsapp.send_reply(from_number, reply)
    except Exception as e:
        log.exception("Could not deliver Meta WhatsApp reply to %s: %s", from_number, e)


@app.post("/webhooks/meta/whatsapp")
async def meta_whatsapp_webhook(request: Request, background: BackgroundTasks):
    raw_body = await request.body()

    # 1. Signature validation (X-Hub-Signature-256, signed with the Meta App Secret)
    if not meta_whatsapp.verify_signature(raw_body, request.headers.get("x-hub-signature-256")):
        raise HTTPException(status_code=403, detail="Invalid Meta signature.")

    try:
        payload = json.loads(raw_body or b"{}")
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")

    # 2. Each inbound message: dedupe (Meta retries), track the 24h window, hand to the agent
    _evict_stale_message_sids()
    accepted = 0
    for msg in meta_whatsapp.parse_inbound(payload):
        message_id = msg["message_id"]
        if message_id:
            if message_id in _processed_message_sids:
                log.info("Ignoring duplicate Meta message id: %s", message_id)
                continue
            _processed_message_sids[message_id] = time.time()

        # Same key format as the Twilio path ("whatsapp:+44..."), so a customer's
        # conversation and 24h window carry over if you switch provider.
        from_number = whatsapp_layer.normalize_whatsapp_number(msg["from"])
        try:
            db.record_whatsapp_inbound(
                from_number, msg["text"], timestamp=meta_whatsapp.inbound_timestamp(msg["timestamp"])
            )
        except Exception as e:
            log.warning("Could not record WhatsApp inbound timestamp for %s: %s", from_number, e)

        background.add_task(_process_meta_message, from_number, msg)
        accepted += 1

    # Delivery-status updates and duplicates land here too; always 200 so Meta stops retrying.
    return {"status": "ok", "accepted": accepted}


# ---------------------------------------------------------------------------
# Facebook Messenger (Meta Messenger Platform)
#   GET  /webhooks/meta/messenger  -> Meta's one-off verification handshake
#   POST /webhooks/meta/messenger  -> inbound messages and postbacks from the Facebook Page
# The agent that answers is META_MESSENGER_DOMAIN (default "salon", BookPulse).
# See docs/meta-messenger.md.
# ---------------------------------------------------------------------------
MESSENGER_FALLBACK_REPLY = "Sorry, I'm having a little trouble right now. Please try again in a few minutes."


@app.get("/webhooks/meta/messenger")
def messenger_verify(request: Request):
    q = request.query_params
    challenge = messenger.verify_webhook_challenge(
        q.get("hub.mode"), q.get("hub.verify_token"), q.get("hub.challenge")
    )
    if challenge is None:
        raise HTTPException(status_code=403, detail="Webhook verification failed.")
    return PlainTextResponse(challenge)


def _process_messenger_message(msg: dict) -> None:
    """Runs in the background: show typing, ask the agent, send the reply. Never raises."""
    psid = msg["psid"]
    text = msg.get("text", "")
    try:
        messenger.send_action(psid, "mark_seen")
        if not text:
            reply = META_UNSUPPORTED_REPLY
        else:
            messenger.send_action(psid, "typing_on")
            try:
                reply = chat_engine.respond(
                    session_id=messenger.session_key(psid), user_text=text, domain_id=messenger.agent_domain()
                )
            except Exception as e:
                log.exception("Error generating Messenger agent reply for %s: %s", psid, e)
                reply = MESSENGER_FALLBACK_REPLY
        messenger.send_reply(psid, reply)
    except Exception as e:
        log.exception("Could not deliver Messenger reply to %s: %s", psid, e)


@app.post("/webhooks/meta/messenger")
async def messenger_webhook(request: Request, background: BackgroundTasks):
    raw_body = await request.body()

    # 1. Signature validation (X-Hub-Signature-256, signed with the Meta App Secret)
    if not messenger.verify_signature(raw_body, request.headers.get("x-hub-signature-256")):
        raise HTTPException(status_code=403, detail="Invalid Meta signature.")

    try:
        payload = json.loads(raw_body or b"{}")
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")

    # 2. Each inbound message: dedupe (Meta retries), open the 24h window, hand to the agent
    _evict_stale_message_sids()
    accepted = 0
    for msg in messenger.parse_inbound(payload):
        message_id = msg["message_id"]
        if message_id:
            if message_id in _processed_message_sids:
                log.info("Ignoring duplicate Messenger message id: %s", message_id)
                continue
            _processed_message_sids[message_id] = time.time()
        try:
            messenger.record_inbound(msg["psid"], msg["text"], timestamp=messenger.inbound_timestamp(msg["timestamp"]))
        except Exception as e:
            log.warning("Could not record Messenger inbound for %s: %s", msg["psid"], e)
        background.add_task(_process_messenger_message, msg)
        accepted += 1

    # Echoes, delivery/read receipts and duplicates land here too; always 200 so Meta stops retrying.
    return {"status": "ok", "accepted": accepted}


@app.get("/api/whatsapp/sessions/{phone}")
def get_whatsapp_session_status(phone: str, request: Request):
    """Inspect WhatsApp session and 24-hour service window status."""
    sess = db.get_whatsapp_session(phone)
    inside_24h = db.is_inside_24h_window(phone)
    if not sess:
        return {
            "phone": phone,
            "exists": False,
            "inside_24h_window": False,
            "detail": "No inbound messages recorded from this number.",
        }
    return {
        "phone": phone,
        "exists": True,
        "inside_24h_window": inside_24h,
        "last_inbound_at": sess.get("last_inbound_at"),
        "last_outbound_at": sess.get("last_outbound_at"),
        "created_at": sess.get("created_at"),
        "updated_at": sess.get("updated_at"),
    }


@app.post("/api/reminders/run")
def trigger_booking_reminders(
    hours: float = 3.0,
    dry_run: bool = False,
    request: Request = None,
):
    """
    Manually trigger or schedule the booking reminder job.
    Requires BA/Admin authorization.
    """
    if not _is_authenticated_admin(request):
        raise HTTPException(status_code=401, detail="Unauthorized: Admin access required.")
    import reminder_job
    results = reminder_job.run_booking_reminders(hours_ahead=hours, dry_run=dry_run)
    return {
        "status": "success",
        "processed_count": len(results),
        "results": results,
    }


def _admin_page():
    return FileResponse(os.path.join(_here, "static", "admin.html"))


app.add_api_route("/admin", _admin_page, methods=["GET", "HEAD"], include_in_schema=False)
app.add_api_route("/admin/", _admin_page, methods=["GET", "HEAD"], include_in_schema=False)


def _demo_page():
    return FileResponse(os.path.join(_here, "static", "demo.html"))


app.add_api_route("/demo", _demo_page, methods=["GET", "HEAD"], include_in_schema=False)
app.add_api_route("/demo/", _demo_page, methods=["GET", "HEAD"], include_in_schema=False)
app.add_api_route("/restaurant", _demo_page, methods=["GET", "HEAD"], include_in_schema=False)
app.add_api_route("/restaurant/", _demo_page, methods=["GET", "HEAD"], include_in_schema=False)
app.add_api_route("/client-demo", _demo_page, methods=["GET", "HEAD"], include_in_schema=False)
app.add_api_route("/client-demo/", _demo_page, methods=["GET", "HEAD"], include_in_schema=False)

for _path in domain.domain_paths():
    app.add_api_route(f"/{_path}", _demo_page, methods=["GET", "HEAD"], include_in_schema=False)
    app.add_api_route(f"/{_path}/", _demo_page, methods=["GET", "HEAD"], include_in_schema=False)


# --- Marketing site -------------------------------------------------------
# amverio.co.uk serves the new marketing site (static/index.html plus one page
# per agent, plus /about, /privacy, /terms, /contact, /pricing and /trial),
# and the blog (/blog, content from Strapi via cms.py). legacy.amverio.co.uk serves the previous homepage
# (static/legacy/index.html); every other path on the legacy host (demo, admin,
# API, webhooks) behaves exactly as on the main host, and all legacy responses
# carry X-Robots-Tag: noindex so search engines only index the main site.
# Unknown paths get static/404.html (StaticFiles html mode).
_static_dir = os.path.join(_here, "static")
LEGACY_HOST_PREFIX = "legacy."


def _request_host(request: Request) -> str:
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    return host.split(",")[0].strip().lower()


@app.middleware("http")
async def _legacy_site(request: Request, call_next):
    if not _request_host(request).startswith(LEGACY_HOST_PREFIX):
        return await call_next(request)
    if request.method in ("GET", "HEAD") and request.url.path in ("/", "/index.html"):
        response = FileResponse(os.path.join(_static_dir, "legacy", "index.html"))
    else:
        response = await call_next(request)
    response.headers["X-Robots-Tag"] = "noindex"
    return response


def _static_page(filename: str, path: str):
    """Serves a marketing page, with the title/description the SEO team set in Strapi (Page SEO), if any."""
    def handler():
        with open(os.path.join(_static_dir, filename), encoding="utf-8") as f:
            page_html = f.read()
        return HTMLResponse(cms_content.apply_page_seo(page_html, path))
    return handler


app.add_api_route("/", _static_page("index.html", "/"), methods=["GET", "HEAD"], include_in_schema=False)
for _slug in ("bookpulse", "shopflow", "sitepulse", "dinesync", "about", "privacy", "terms", "contact", "pricing", "trial"):
    app.add_api_route(f"/{_slug}", _static_page(f"{_slug}.html", f"/{_slug}"), methods=["GET", "HEAD"], include_in_schema=False)


# --- Blog (content from Strapi, see cms.py and docs/cms.md) -------------------
@app.get("/blog", include_in_schema=False)
@app.get("/blog/", include_in_schema=False)
def blog_index(page: int = 1):
    return HTMLResponse(cms_content.render_blog_index(max(1, min(page, 500))))


@app.get("/blog/rss.xml", include_in_schema=False)
def blog_rss():
    return Response(content=cms_content.render_rss(), media_type="application/rss+xml")


@app.get("/blog/{slug}", include_in_schema=False)
def blog_post(slug: str):
    post = cms_content.get_post(slug)
    if not post:
        return FileResponse(os.path.join(_static_dir, "404.html"), status_code=404)
    return HTMLResponse(cms_content.render_post(post))


@app.get("/sitemap.xml", include_in_schema=False)
def sitemap():
    with open(os.path.join(_static_dir, "sitemap.xml"), encoding="utf-8") as f:
        base = f.read()
    return Response(content=cms_content.sitemap_with_posts(base), media_type="application/xml")


@app.post("/api/cms/revalidate", include_in_schema=False)
def cms_revalidate(request: Request):
    """Strapi webhook: clears the content cache so a publish shows up immediately."""
    expected = os.environ.get("STRAPI_WEBHOOK_SECRET", "").strip()
    supplied = request.headers.get("x-webhook-secret", "")
    if not expected or not secrets.compare_digest(expected, supplied):
        raise HTTPException(status_code=403, detail="Forbidden")
    cms_content.clear_cache()
    return {"ok": True}


def _favicon():
    return FileResponse(os.path.join(_static_dir, "favicon.svg"), media_type="image/svg+xml")


app.add_api_route("/favicon.ico", _favicon, methods=["GET", "HEAD"], include_in_schema=False)


# Serve static files (index.html at root is the Amverio marketing site).
app.mount("/static", StaticFiles(directory=os.path.join(_here, "static")), name="static_dir")
app.mount("/", StaticFiles(directory=os.path.join(_here, "static"), html=True), name="static")
