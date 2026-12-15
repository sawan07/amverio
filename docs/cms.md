# Blog and page SEO (Strapi CMS)

The SEO team writes blog posts and edits page titles and descriptions in **Strapi**, an open-source CMS. Strapi runs as its own service at **cms.amverio.co.uk**. The main site reads from it and shows the content in the Amverio design.

| What | Where it is edited | Where it appears |
|---|---|---|
| Blog posts | Strapi → Content Manager → **Blog post** | amverio.co.uk/blog and /blog/&lt;slug&gt;, RSS at /blog/rss.xml, sitemap.xml |
| Page titles and descriptions | Strapi → Content Manager → **Page SEO** | `<title>`, meta description and social previews of the marketing pages |

Code: the Strapi project is in `cms/`; the site side is `cms.py` and the `/blog` routes in `app.py`.

---

## 1. First deployment (Coolify)

1. **DNS (Cloudflare):** add a record `cms` pointing to the VPS, the same way as `staging`.
2. **Coolify → New resource → your GitHub repo**, branch `main`:
   - Build pack: **Dockerfile**
   - Base directory: **`/cms`**
   - Port: **1337**
   - Domain: **https://cms.amverio.co.uk**
3. **Persistent storage** (Coolify → Storages). Without these, posts and images are lost on every redeploy:
   - Volume mounted at `/opt/app/data` (the database)
   - Volume mounted at `/opt/app/public/uploads` (images)
4. **Environment variables** (Coolify → Environment Variables). Generate each secret with `openssl rand -base64 32` on your own machine and paste it straight into Coolify. Never send them over chat or email.

   | Variable | Value |
   |---|---|
   | `NODE_ENV` | `production` |
   | `PUBLIC_URL` | `https://cms.amverio.co.uk` |
   | `DATABASE_CLIENT` | `sqlite` |
   | `DATABASE_FILENAME` | `/opt/app/data/data.db` |
   | `APP_KEYS` | four secrets, comma-separated |
   | `API_TOKEN_SALT` | secret |
   | `ADMIN_JWT_SECRET` | secret |
   | `TRANSFER_TOKEN_SALT` | secret |
   | `JWT_SECRET` | secret |
   | `ENCRYPTION_KEY` | secret |

   Keep a copy in your password manager. Changing `APP_KEYS` or `ADMIN_JWT_SECRET` later logs everyone out; losing `ENCRYPTION_KEY` makes saved tokens unreadable.
5. **Deploy.** The first build takes a few minutes (it compiles the admin panel). Note: the admin build could not be test-run in our sandbox, so watch the first Coolify build log. If it fails, send me the log.
6. Open **https://cms.amverio.co.uk/admin** straight away and create the **Super Admin** account (you). Until this is done, anyone who opens the page could claim it.

## 2. Connect the site to Strapi

1. In Strapi: **Settings → API Tokens → Create new API Token**
   - Name: `amverio-site`, Token duration: Unlimited, Token type: **Read-only**
   - Copy the token once (Strapi shows it only once).
2. In Coolify, on the **main site** (staging first, then production), add:
   - `STRAPI_URL` = `https://cms.amverio.co.uk`
   - `STRAPI_API_TOKEN` = the token
   - `SITE_URL` = `https://amverio.co.uk` (on staging: `https://staging.amverio.co.uk`)
   - `STRAPI_WEBHOOK_SECRET` = a new secret
3. Redeploy the site. /blog now shows published posts.
4. **Instant updates (optional but recommended).** Posts refresh within a minute and page titles within 5 minutes. To show changes immediately:
   Strapi → **Settings → Webhooks → Create new webhook**
   - URL: `https://amverio.co.uk/api/cms/revalidate`
   - Header: `x-webhook-secret` = the same value as `STRAPI_WEBHOOK_SECRET`
   - Events: Entry → publish, unpublish, update, delete
   Add a second webhook for staging if you use both.

If Strapi is ever down, the site keeps showing the last content it fetched; if it never fetched any, /blog shows "Our first articles are on their way" and the pages keep their built-in titles.

## 3. Giving the SEO team their own logins

Strapi → **Settings → Administration Panel → Users → Invite new user**. Enter their name and email, pick a role and send them the invite link it generates.

| Role | Can do | Use for |
|---|---|---|
| **Editor** | Create, edit and publish all posts and Page SEO entries | SEO lead / agency |
| **Author** | Create and edit their own posts only; can't touch others' | Freelance writers |
| **Super Admin** | Everything, including users and settings | You only |

To remove someone, deactivate or delete their user; their posts stay.

## 4. Writing a blog post

Content Manager → **Blog post** → **Create new entry**

- **Title**, **Excerpt** (shown on the blog list and as the default meta description), **Category** (e.g. Bookings, WhatsApp, Guides), **Cover** image (16:9, at least 1600×900, under 500 KB), **Content** (headings, lists, links, quotes, images), **Author name**.
- **Slug** is filled in from the title. Don't change it after publishing, or old links break.
- **SEO** section (optional): meta title (up to 70 characters), meta description (up to 170), share image, canonical URL (only if the article was first published elsewhere), and **No index** to keep a post out of Google.
- **Save** keeps a draft; **Publish** puts it live. Drafts are never shown on the site.

The site adds the article's structured data (BlogPosting, breadcrumbs), its RSS entry and its sitemap entry automatically.

## 5. Changing a page's title and description

Content Manager → **Page SEO** → **Create new entry**

- **Path**: the page's address after the domain, starting with `/`:
  `/` (home), `/bookpulse`, `/shopflow`, `/sitepulse`, `/dinesync`, `/pricing`, `/trial`, `/about`, `/contact`, `/privacy`, `/terms`
- **Meta title** (up to 70 characters) and **Meta description** (up to 170). Leave one empty to keep the built-in text.
- Save. These apply straight away with the webhook (otherwise within 5 minutes) and also update the Facebook/LinkedIn preview text.

Deleting an entry puts the built-in title and description back.

## 6. Backups

Everything lives in the two volumes. Back up `/opt/app/data/data.db` and `/opt/app/public/uploads` with Coolify's scheduled backups or a nightly copy off the server.

## 7. Updating Strapi

In `cms/`, run `npx @strapi/upgrade minor` on a machine with Node 22, test locally (`npm run develop`), commit, and redeploy. Back up first.
