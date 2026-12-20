# AMVERIO — Autonomous Web Intelligence & Agent Platform

Welcome to **AMVERIO**, a state-of-the-art autonomous conversational agent platform for modern businesses.

This repository powers:
1. **The Amverio marketing website** (`/` -> `static/index.html`) with one page per agent: `/dinesync`, `/bookpulse`, `/shopflow`, `/sitepulse` (`static/<agent>.html`), plus `/about`, `/privacy`, `/terms`, `/contact`, `/pricing` and `/trial`. The contact form posts to `/api/contact` (`contact.py`), which emails the enquiry through the Brevo settings used for order emails to `CONTACT_TO_EMAIL` (default hello@amverio.co.uk), with the visitor as Reply-To. The free trial form (`/trial`) posts to `/api/trial`, which emails the full onboarding answers to the same inbox for the team to build the trial agent. Brand files are in `static/brand/`; `static/sitemap.xml`, `static/llms.txt`, `static/favicon.svg` and `static/404.html` are served from the site root.
   The previous homepage lives at `static/legacy/index.html` and is served at the root of **legacy.amverio.co.uk** (any host starting with `legacy.`). Every response on that host carries `X-Robots-Tag: noindex`. To enable it: add a Cloudflare DNS record for `legacy` pointing at the VPS, and add `https://legacy.amverio.co.uk` to this app's domains in Coolify.
2. **Live demos** (`static/demo.html`): `/demo` lists the agents, and each has its own page, all on fictional businesses:
   - `/demo/bookpulse`: BookPulse at Lumen & Lark, a hair, beauty and wellness studio (`demo_salon.py`): availability, booking, deposits or full payment through a Stripe test-mode link, rescheduling and cancelling, with the customer confirmations and staff notifications listed (simulated), held in memory.
   - `/demo/shopflow`: ShopFlow at Fernside Outdoor, an outdoor shop (`demo_shop.py`): product search, details, add-ons and a Stripe test-mode checkout link.
   - `/demo/sitepulse`: SitePulse at Harbour Lane Accountants (`demo_website.py`): answers from a small knowledge base and lead capture, held in memory.
   - `/demo/dinesync` (also `/restaurant`, `/client-demo`): DineSync at The Copper Fork (`tools.py`, `data.py`): table booking, food ordering, Stripe payment links and Brevo confirmation emails.
   Agents are registered in `domain.py`. The BookPulse, ShopFlow and SitePulse demos keep their bookings, orders and leads in memory only (they reset on redeploy) and send no texts or emails.

3. **Facebook Messenger** (`messenger.py`, `POST /webhooks/meta/messenger`): customers message the business's Facebook Page and an agent (BookPulse by default, set by `META_MESSENGER_DOMAIN`) replies in Messenger. Setup steps are in [`docs/meta-messenger.md`](docs/meta-messenger.md).

---

## Architecture & Structure

```
├── app.py                  # FastAPI web server serving marketing site & live agent API
├── chat.py                 # Terminal interactive test harness
├── data.py                 # Restaurant persona ("The Copper Fork"), menu, and tables
├── domain.py               # Domain registry for agent verticals
├── requirements.txt        # Python package dependencies
├── system_prompt.md        # System prompt and guardrails for The Copper Fork
├── test_conversation.py    # Automated conversational test suite
├── tools.py                # Agent tools (Stripe payment link, Brevo SMTP email, table booking)
├── static/
│   ├── amverio-icon.svg    # Concept 4 emblem icon (cyber eye aperture + node)
│   ├── amverio-logo.svg    # Concept 4 primary logo with wordmark
│   ├── index.html          # AMVERIO futuristic dark-mode marketing website
│   └── demo.html           # Live interactive test platform for The Copper Fork
├── Dockerfile              # Production container definition
├── .env.example            # Environment configuration template
└── .gitignore              # Git ignore rules
```

---

## Core Features & Integrations

### 1. Stripe Sandbox Payment Links
- Generates clean, secure Stripe Checkout URLs (`https://buy.stripe.com/test_...`) directly in agent chat when an order is placed.
- Configured with `restrictions[completed_sessions][limit]=1` to ensure single-use payment sessions, preventing double charging if a customer clicks both the chat link and the email link.

### 2. Brevo Transactional Email Dispatch
- Automatically triggers upon order completion to send a branded order confirmation email with full itemised breakdown, delivery/pickup details, and payment link.
- Delivered over Brevo SMTP relay (`smtp-relay.brevo.com:587`) using verified sender `orders@amverio.co.uk`.

### 3. Concept 4 Branding & UI
- Custom SVG vectors for the iconic cyber eye aperture, stylized 'A' apex, and neon cyan central intelligence node.
- Responsive dark-mode interface with glassmorphism, glowing micro-animations, and live tool execution previews.

---

### 4. Blog and page SEO (Strapi)
The blog (`/blog`, `/blog/<slug>`, `/blog/rss.xml`) and the title/description of each marketing page are edited by the SEO team in a Strapi CMS that lives in `cms/` and runs as its own Coolify service at cms.amverio.co.uk. `cms.py` fetches the content (cached for a few minutes, served stale if Strapi is down) and renders it in the site's design. Blog posts are added to `/sitemap.xml` automatically. Setup and day-to-day use: [docs/cms.md](docs/cms.md).

## Local Setup

### 1. Prerequisites
- Python 3.10+
- OpenAI API Key

### 2. Installation
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 3. Environment Variables
Create a `.env` file in the project root (see `.env.example`):
```env
OPENAI_API_KEY=sk-...
AMVERIO_MODEL=gpt-4.1

# Stripe Sandbox
STRIPE_SECRET_KEY=sk_test_...
STRIPE_WEBHOOK_SECRET=whsec_...   # webhook at /api/stripe/webhook; unsigned calls are refused

# Brevo SMTP Relay
BREVO_API_KEY=xsmtpsib-...
SMTP_SERVER=smtp-relay.brevo.com
SMTP_PORT=587
SMTP_USER=your-brevo-login@domain.com
SMTP_PASSWORD=your-smtp-master-key
BREVO_SENDER_EMAIL=orders@amverio.co.uk
```

### 4. Running the Web Server
```bash
uvicorn app:app --reload --port 8000
```
- Open `http://localhost:8000/` for the AMVERIO marketing landing page.
- Open `http://localhost:8000/demo` for the Copper Fork interactive agent demo.

### 5. Running the Terminal Chat Harness
```bash
python3 chat.py
```

### 6. Running Automated Tests
```bash
pip install pytest
pytest tests --ignore=tests/scenarios        # unit + persistence tests (no API key needed)
python3 test_conversation.py                 # live-model scripted conversations (needs OPENAI_API_KEY)
```
`tests/conftest.py` points the suite at a throw-away database so it never touches your dev data.
If you run the tests another way (e.g. `python -m unittest`), set `AMVERIO_DB_PATH` to a temp file first.

---

## Data persistence

Bookings, orders, the WhatsApp 24-hour-window records and **conversation history** are stored in a database, so a restart or redeploy does not lose them.

| Setting | Meaning |
|---|---|
| `DATABASE_URL` | If set to a `postgres://` / `postgresql://` URL, PostgreSQL is used (needs `psycopg2`, already in `requirements.txt`). |
| `AMVERIO_DB_PATH` | Where the SQLite file lives when PostgreSQL is not configured. Default `./data/amverio.db` (next to the code). Missing folders are created automatically. |
| `AMVERIO_SEED_DEMO_DATA` | Default `1`: an **empty** database gets 3 sample orders and 3 sample bookings so the demo/admin portal isn't blank. Set to `0` for a real pilot so sample bookings never block real tables. |

What is stored: `reservations`, `orders` (items as JSON), `whatsapp_sessions`, `conversations` (full message history per WhatsApp/web session, restored on the next message and expired after 6 hours idle) and `counters` (so IDs such as `R0007` / `O0012` are never reused).

How it behaves:
- Tables are created on startup and the code is safe to run repeatedly (`CREATE TABLE IF NOT EXISTS`).
- SQLite runs in WAL mode with a 10-second busy timeout.
- Booking a table is **atomic**: the "is it free?" check and the insert happen in one transaction (`BEGIN IMMEDIATE` on SQLite, an advisory lock on PostgreSQL), so two simultaneous requests can never double-book a table or receive the same ID. `tests/test_persistence.py` proves this with 12 simultaneous booking attempts.
- The browser demo's chat threads (`app.py`, `/api/chat`) are still in memory; only the WhatsApp/`chat.respond()` conversations are persisted.
- Existing rows in a database file are kept; new tables are added alongside them. Note the default location moved from `./amverio.db` to `./data/amverio.db`, so if you have local dev data in the old file, move it into `data/`.

### Keeping the SQLite file across redeploys (Coolify)
A container's own filesystem is thrown away on every redeploy, so the SQLite file must live on a **persistent volume**. This repo does not change the live deployment; whoever owns Coolify needs to do this once:

1. In Coolify open the Amverio application, then **Storages** -> **Add** -> *Volume Mount*.
2. Name: `amverio-data`, **Destination path**: `/app/data`.
3. Under **Environment Variables** add `AMVERIO_DB_PATH=/app/data/amverio.db`.
4. For the real pilot also add `AMVERIO_SEED_DEMO_DATA=0` (before the first start with the new volume, or the sample rows will be inserted once).
5. Redeploy. The startup log should say `Database initialized successfully (engine=SQLite, path=/app/data/amverio.db)`.
6. Check it: make a test booking, redeploy again, and confirm the booking is still there.

Skip all of this if `DATABASE_URL` points at a managed PostgreSQL: that database already lives outside the container.

---

## Deployment (Coolify / Docker)
Deploy using the included `Dockerfile` with build port `8000`. Set the environment variables in your deployment dashboard. Health check endpoint is available at `GET /healthz`.

**Persistence:** mount a volume at `/app/data` and set `AMVERIO_DB_PATH=/app/data/amverio.db` (or use `DATABASE_URL` for PostgreSQL), otherwise data is lost on every redeploy. See *Data persistence* above for the exact Coolify steps.
