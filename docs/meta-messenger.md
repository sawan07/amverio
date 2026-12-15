# Facebook Messenger (Meta Messenger Platform)

Customers message a business's Facebook Page and an Amverio agent replies in Messenger. By default the agent is **BookPulse** (`META_MESSENGER_DOMAIN=salon`), so customers can book, pay a deposit through a secure link, and move or cancel appointments, all inside Messenger.

- Webhook (inbound): `GET` + `POST /webhooks/meta/messenger` in [`app.py`](../app.py)
- Client: [`messenger.py`](../messenger.py) (signature check, parser, Send API, typing indicator, Get Started setup)
- Tests: `tests/test_meta_messenger_webhook.py` (no network needed)

## 1. How it works

```
Customer -> Messenger -> Meta -> POST /webhooks/meta/messenger   (signed, X-Hub-Signature-256)
                                   |  verify signature, dedupe by message id, open the 24h window, return 200 fast
                                   v  (background task)
                         mark_seen + typing indicator
                         chat_engine.respond(session_id="messenger:<PSID>", domain_id=META_MESSENGER_DOMAIN)
                                   v
                         messenger.send_reply -> POST graph.facebook.com/{version}/me/messages?access_token=<page token>
```

- Each customer is identified by a **page-scoped ID (PSID)**. Conversations are stored as `messenger:<PSID>`, separate from WhatsApp.
- Replies go out as plain text (Messenger doesn't render markdown), split into parts under Messenger's 2,000-character limit. Payment links stay clickable.
- The **Get Started** button arrives as a postback and is treated as "Hi", so the agent greets the customer.
- Photos, stickers and voice notes get a polite "please send text" reply.
- **24-hour rule:** a business can reply freely within 24 hours of the customer's last message. After that, Messenger only allows messages with an approved tag (for example `CONFIRMED_EVENT_UPDATE` for an appointment reminder). `messenger.send_text()` enforces this before calling Meta. Meta changes the list of allowed tags from time to time, so check their docs before relying on one.

## 2. Environment variables

| Variable | Purpose |
|---|---|
| `META_MESSENGER_PAGE_ACCESS_TOKEN` | Page access token for the Facebook Page (use a long-lived System User token in production) |
| `META_MESSENGER_VERIFY_TOKEN` | Any random string you choose; must match what you enter in the Meta dashboard |
| `META_APP_SECRET` | App Secret, used to verify `X-Hub-Signature-256` (shared with WhatsApp when it's the same Meta app) |
| `META_MESSENGER_APP_SECRET` | Optional. Only if Messenger is in a different Meta app from WhatsApp |
| `META_MESSENGER_DOMAIN` | Optional. Which agent answers: `salon` (BookPulse, default), `shop`, `website`, `restaurant` |
| `META_MESSENGER_GREETING` | Optional. Text shown on the Page's Messenger welcome screen (max 160 characters) |
| `META_GRAPH_API_VERSION` | Optional. Default `v23.0` (shared with WhatsApp) |

Secrets go in Coolify's environment settings, never in the repo.

## 3. One-time setup

You need a **Facebook Page** for the business (for the demo, a Page for Amverio or for the sample studio) and admin access to it.

1. **Deploy this code first**, with `META_MESSENGER_VERIFY_TOKEN` and `META_APP_SECRET` set in Coolify. Meta checks the webhook the moment you save it, so the server must already answer.
2. At developers.facebook.com, open the Business app you use for WhatsApp (or create one) and add the **Messenger** product.
3. In *Messenger > Messenger API Settings*, under **Access tokens**, connect the Facebook Page and generate a token. Put it in `META_MESSENGER_PAGE_ACCESS_TOKEN` and redeploy.
   For production, create a **System User** in Business Settings, assign it the app and the Page, and generate a token with `pages_messaging` and `pages_manage_metadata`. That token doesn't expire.
4. Under **Configure webhooks**: Callback URL `https://amverio.co.uk/webhooks/meta/messenger`, Verify token = your `META_MESSENGER_VERIFY_TOKEN`. Click **Verify and save**.
5. Under the Page in the same screen, **Add subscriptions**: tick `messages` and `messaging_postbacks`.
6. Set the Get Started button and greeting once, from the Coolify terminal for the app:
   ```
   python messenger.py setup-profile
   ```
7. Test: open the Page in Messenger and send "Hi". Until the app passes App Review, only people with a role on the app (admins, developers, testers) get replies. Add your team as testers under *App roles*.

## 4. Going live for the public

1. **Business verification** of Amverio Ltd in Meta Business Settings.
2. **App Review**: request Advanced Access to `pages_messaging` (and `pages_manage_metadata`). Meta asks for a short screen recording of a booking conversation and a description of how messages are used.
3. In *App settings > Basic* Meta requires a **Privacy Policy URL** (`https://amverio.co.uk/privacy`) and a **User data deletion** URL or instructions. Amverio doesn't have a data-deletion page yet: add one (for example `/data-deletion` explaining how to email hello@amverio.co.uk) before submitting.
4. Switch the app to **Live** mode.

## 5. For each client business

A client's customers message the client's own Facebook Page. Today the app serves **one Page** with one agent (set by the environment variables above). Serving several client Pages from one deployment needs a Page-ID-to-token-and-agent mapping; that's the next step when the first client goes live.

## 6. Not yet wired up

- Proactive Messenger messages (for example appointment reminders from `reminder_job.py`) aren't sent yet. `messenger.send_text(psid, text, tag="CONFIRMED_EVENT_UPDATE")` is ready for it.
- Instagram Direct uses almost the same API and could reuse this module.
