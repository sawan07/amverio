"""
Domain registry for the Amverio platform demo.

Each entry describes one agent persona/vertical available in this demo:
its tool schemas/functions, system prompt, and UI branding:

    get_domain("salon")         -- BookPulse at Lumen & Lark, a studio (demo_salon.py).
    get_domain("shop")          -- ShopFlow at Fernside Outdoor (demo_shop.py).
    get_domain("website")       -- SitePulse at Harbour Lane Accountants (demo_website.py).
    get_domain("restaurant")    -- DineSync at The Copper Fork: table booking + food ordering.

Adding an additional vertical later means adding one _load_* function and one
line in _LOADERS -- nothing else (app.py, chat.py, frontend) needs to change,
since they all go through get_domain()/list_domains().
"""

import os


def _load_restaurant() -> dict:
    from tools import TOOL_SCHEMAS, TOOL_FUNCTIONS

    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "system_prompt.md")) as f:
        system_prompt_base = f.read()

    return {
        "id": "restaurant",
        "brand_name": "The Copper Fork",
        "brand_tag": "DINESYNC · AI ASSISTANT",
        "greeting": (
            "Hi, welcome to The Copper Fork. I'm DineSync, your AI restaurant assistant. "
            "I can book you a table or take a food order (pickup or delivery) — what would you like to do?"
        ),
        "new_conversation_label": "Start again",
        "input_placeholder": "Book a table or place an order…",
        "system_prompt_base": system_prompt_base,
        "tool_schemas": TOOL_SCHEMAS,
        "tool_functions": TOOL_FUNCTIONS,
        "path": "demo/dinesync",
        "demo": {
            "agent": "DineSync",
            "category": "AI restaurant assistant",
            "business_note": "The Copper Fork, a sample restaurant",
            "product_url": "/dinesync",
            "suggestions": [
                {"title": "See the menu", "msg": "Can I see the dinner menu?"},
                {"title": "Order food", "msg": "I'd like to order a chicken burger and skin-on fries for delivery"},
                {"title": "Book a table", "msg": "Can I book a table for 4 people tonight at 7:30 PM?"},
                {"title": "Hours", "msg": "What are your opening hours and address?"},
            ],
        },
    }


def _load_demo(module_name: str, cfg: dict) -> dict:
    import importlib
    mod = importlib.import_module(module_name)
    return {
        **cfg,
        "system_prompt_base": mod.SYSTEM_PROMPT,
        "tool_schemas": mod.TOOL_SCHEMAS,
        "tool_functions": mod.TOOL_FUNCTIONS,
    }


def _load_salon() -> dict:
    return _load_demo("demo_salon", {
        "id": "salon",
        "brand_name": "Lumen & Lark",
        "brand_tag": "BOOKPULSE · AI BOOKING ASSISTANT",
        "greeting": "Hi, welcome to Lumen & Lark. I'm BookPulse, the studio's booking assistant. I can book any of our hair, beauty or wellness appointments, take a deposit if one's needed, or move or cancel a booking. What can I do for you?",
        "new_conversation_label": "Start again",
        "input_placeholder": "Book or ask about an appointment…",
        "path": "demo/bookpulse",
        "demo": {
            "agent": "BookPulse",
            "category": "AI booking assistant",
            "business_note": "Lumen & Lark, a sample hair, beauty and wellness studio",
            "product_url": "/bookpulse",
            "suggestions": [
                {"title": "Book with a deposit", "msg": "Can I book a full colour with Priya this Saturday?"},
                {"title": "Book and pay in full", "msg": "I'd like a sports massage on Friday afternoon and to pay for it now."},
                {"title": "Quick booking", "msg": "Any gel manicure slots on Thursday after 5?"},
                {"title": "Deposits and cancellations", "msg": "Which services need a deposit, and what's your cancellation policy?"},
            ],
        },
    })


def _load_shop() -> dict:
    return _load_demo("demo_shop", {
        "id": "shop",
        "brand_name": "Fernside Outdoor",
        "brand_tag": "SHOPFLOW · AI SALES ASSISTANT",
        "greeting": "Hi, welcome to Fernside Outdoor. I'm ShopFlow. Tell me what you're looking for and I'll help you find the right kit, then you can check out right here.",
        "new_conversation_label": "Start again",
        "input_placeholder": "What are you looking for?",
        "path": "demo/shopflow",
        "demo": {
            "agent": "ShopFlow",
            "category": "AI sales assistant",
            "business_note": "Fernside Outdoor, a sample online outdoor shop",
            "product_url": "/shopflow",
            "suggestions": [
                {"title": "Rain jacket", "msg": "I need a waterproof jacket for hiking, under £150."},
                {"title": "Boots for wet hills", "msg": "What boots would you recommend for muddy, wet hills? I'm a UK 9."},
                {"title": "Daypack", "msg": "Is the Summit 28L daypack in stock?"},
                {"title": "Returns", "msg": "What's your delivery and returns policy?"},
            ],
        },
    })


def _load_website() -> dict:
    return _load_demo("demo_website", {
        "id": "website",
        "brand_name": "Harbour Lane Accountants",
        "brand_tag": "SITEPULSE · AI WEBSITE ASSISTANT",
        "greeting": "Hi, welcome to Harbour Lane Accountants. I'm SitePulse, the firm's website assistant. Ask me about our services and fees, or tell me what you need and I'll get the right person to contact you.",
        "new_conversation_label": "Start again",
        "input_placeholder": "Ask a question…",
        "path": "demo/sitepulse",
        "demo": {
            "agent": "SitePulse",
            "category": "AI website assistant",
            "business_note": "Harbour Lane Accountants, a sample accountancy firm",
            "product_url": "/sitepulse",
            "suggestions": [
                {"title": "Tax returns", "msg": "Do you do self-assessment tax returns? How much?"},
                {"title": "Bookkeeping", "msg": "How much is bookkeeping for a small café?"},
                {"title": "Starting up", "msg": "I'm about to start a limited company. Can you help?"},
                {"title": "Call me back", "msg": "Can someone call me back tomorrow about switching accountants?"},
            ],
        },
    })


_LOADERS = {
    "salon": _load_salon,
    "shop": _load_shop,
    "website": _load_website,
    "restaurant": _load_restaurant,
}

DOMAIN_IDS = list(_LOADERS.keys())

_cache: dict = {}


def get_domain(domain_id: str) -> dict:
    """
    Returns the full config dict for a domain id (case-insensitive),
    including its tool_functions -- only call this server-side. Raises
    KeyError for an unknown id; callers decide how to surface that (a loud
    startup failure in chat.py, an HTTP 400 in app.py).
    """
    key = (domain_id or "").strip().lower()
    if key not in _LOADERS:
        raise KeyError(domain_id)
    if key not in _cache:
        _cache[key] = _LOADERS[key]()
    return _cache[key]


def list_domains() -> list:
    """
    Public branding info for every registered domain, safe to hand to the
    frontend (no tool_functions/tool_schemas) -- used by the picker screen
    to render one card per available agent.
    """
    public_fields = (
        "id", "brand_name", "brand_tag", "greeting",
        "new_conversation_label", "input_placeholder",
    )
    out = []
    for domain_id in DOMAIN_IDS:
        cfg = get_domain(domain_id)
        entry = {field: cfg[field] for field in public_fields}
        # "path": a dedicated page (/<path>) that opens straight into this
        # agent. "listed": whether it shows as a card on the picker at /.
        entry["path"] = cfg.get("path")
        entry["listed"] = cfg.get("listed", True)
        entry["theme"] = cfg.get("theme")
        entry["demo"] = cfg.get("demo")
        out.append(entry)
    return out


def domain_paths() -> dict:
    """{path: domain_id} for every domain that has its own dedicated page."""
    return {
        get_domain(d)["path"]: d
        for d in DOMAIN_IDS
        if get_domain(d).get("path")
    }
