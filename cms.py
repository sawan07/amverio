"""
Blog and page SEO, managed in Strapi (the open-source CMS in ./cms).

The SEO team signs in to Strapi (cms.amverio.co.uk/admin) to:
  - write and publish blog posts  -> shown at /blog and /blog/<slug>
  - set page titles/descriptions  -> "Page SEO" entries, keyed by path ("/", "/bookpulse" ...)

This module reads that content over Strapi's REST API and renders it in the
site's own design (header, footer, fonts are taken from static/index.html, so
the blog always matches the rest of the site). Nothing is rendered in the
browser: pages are complete HTML for search engines.

Configuration (environment variables of the main app):
    STRAPI_URL        e.g. https://cms.amverio.co.uk  (no trailing slash)
    STRAPI_API_TOKEN  a read-only API token created in Strapi (Settings > API Tokens)
    SITE_URL          optional, default https://amverio.co.uk

Content is cached in memory for a minute (page SEO for five), and if Strapi is
unreachable the last good copy is used, so a CMS outage never takes the site down.
If STRAPI_URL isn't set, the blog shows an empty "coming soon" page and pages keep
their built-in titles.
"""

import html
import json
import logging
import math
import os
import re
import threading
import time
from datetime import datetime
from typing import Optional

import httpx

log = logging.getLogger("amverio.cms")

_here = os.path.dirname(os.path.abspath(__file__))
_static = os.path.join(_here, "static")
POSTS_PER_PAGE = 12
POST_TTL = 60
SEO_TTL = 300
_cache: dict = {}
_lock = threading.Lock()


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def site_url() -> str:
    return (_env("SITE_URL") or "https://amverio.co.uk").rstrip("/")


def strapi_url() -> str:
    return _env("STRAPI_URL").rstrip("/")


def is_configured() -> bool:
    return bool(strapi_url())


# ---------------------------------------------------------------------------
# Strapi client (cached, stale-on-error)
# ---------------------------------------------------------------------------

def _get(path: str, params: dict, ttl: int, http=None):
    """GET {STRAPI_URL}/api/{path}. Returns parsed JSON, a cached copy, or None."""
    if not is_configured():
        return None
    key = path + "?" + json.dumps(params, sort_keys=True)
    now = time.time()
    with _lock:
        hit = _cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    headers = {"Accept": "application/json"}
    token = _env("STRAPI_API_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        getter = http.get if http is not None else httpx.get
        resp = getter(f"{strapi_url()}/api/{path}", params=params, headers=headers, timeout=6)
        if resp.status_code >= 300:
            raise RuntimeError(f"HTTP {resp.status_code}")
        data = resp.json()
    except Exception as e:
        log.warning("Strapi request failed (%s): %s", path, e)
        return hit[1] if hit else None
    with _lock:
        _cache[key] = (now, data)
    return data


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def media_url(media: Optional[dict]) -> str:
    """Absolute URL for a Strapi media object (uploads are relative unless on a CDN)."""
    if not media:
        return ""
    url = media.get("url") or ""
    if url.startswith("/"):
        url = strapi_url() + url
    return url


def list_posts(page: int = 1, http=None) -> tuple:
    """Returns (posts, page_count). Published posts only, newest first."""
    params = {
        "sort[0]": "publishedAt:desc",
        "pagination[page]": max(1, page),
        "pagination[pageSize]": POSTS_PER_PAGE,
        "populate[cover]": "true",
        "status": "published",
    }
    data = _get("posts", params, POST_TTL, http=http) or {}
    posts = data.get("data") or []
    pages = ((data.get("meta") or {}).get("pagination") or {}).get("pageCount") or 1
    return posts, pages


def get_post(slug: str, http=None) -> Optional[dict]:
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug or ""):
        return None
    params = {
        "filters[slug][$eq]": slug,
        "populate[cover]": "true",
        "populate[seo][populate][shareImage]": "true",
        "status": "published",
    }
    data = _get("posts", params, POST_TTL, http=http) or {}
    items = data.get("data") or []
    return items[0] if items else None


def all_post_slugs(http=None) -> list:
    """[(slug, updatedAt)] for the sitemap."""
    out, page = [], 1
    while page <= 20:
        params = {"fields[0]": "slug", "fields[1]": "updatedAt", "pagination[page]": page,
                  "pagination[pageSize]": 100, "status": "published"}
        data = _get("posts", params, POST_TTL, http=http) or {}
        for p in data.get("data") or []:
            if p.get("slug"):
                out.append((p["slug"], p.get("updatedAt") or p.get("publishedAt") or ""))
        if page >= (((data.get("meta") or {}).get("pagination") or {}).get("pageCount") or 1):
            break
        page += 1
    return out


def page_seo_map(http=None) -> dict:
    """{path: {"title": ..., "description": ...}} from the Page SEO collection."""
    data = _get("page-seos", {"pagination[pageSize]": 100}, SEO_TTL, http=http) or {}
    out = {}
    for item in data.get("data") or []:
        path = "/" + str(item.get("path") or "").strip().strip("/")
        out[path.rstrip("/") or "/"] = {
            "title": (item.get("metaTitle") or "").strip(),
            "description": (item.get("metaDescription") or "").strip(),
        }
    return out


# ---------------------------------------------------------------------------
# Page SEO overrides for the static pages
# ---------------------------------------------------------------------------

def apply_page_seo(page_html: str, path: str, http=None) -> str:
    """Replaces <title>, meta description and their Open Graph twins if the SEO team set them."""
    override = page_seo_map(http=http).get(path.rstrip("/") or "/")
    if not override:
        return page_html
    title, desc = override.get("title"), override.get("description")
    if title:
        t = html.escape(title, quote=True)
        page_html = re.sub(r"<title>.*?</title>", f"<title>{t}</title>", page_html, count=1, flags=re.S)
        page_html = re.sub(r'(<meta property="og:title" content=")[^"]*(")', rf"\g<1>{t}\g<2>", page_html, count=1)
    if desc:
        d = html.escape(desc, quote=True)
        page_html = re.sub(r'(<meta name="description" content=")[^"]*(")', rf"\g<1>{d}\g<2>", page_html, count=1)
        page_html = re.sub(r'(<meta property="og:description" content=")[^"]*(")', rf"\g<1>{d}\g<2>", page_html, count=1)
    return page_html


# ---------------------------------------------------------------------------
# Rich text (Strapi "blocks") -> HTML
# ---------------------------------------------------------------------------

def _inline(children: list) -> str:
    out = []
    for c in children or []:
        if c.get("type") == "link":
            url = str(c.get("url") or "")
            if not re.match(r"^(https?://|mailto:|tel:|/|#)", url):
                url = "#"
            external = url.startswith("http") and not url.startswith(site_url())
            rel = ' target="_blank" rel="noopener noreferrer"' if external else ""
            out.append(f'<a href="{html.escape(url, quote=True)}"{rel}>{_inline(c.get("children"))}</a>')
            continue
        text = html.escape(c.get("text") or "").replace("\n", "<br>")
        if c.get("code"):
            text = f"<code>{text}</code>"
        if c.get("bold"):
            text = f"<strong>{text}</strong>"
        if c.get("italic"):
            text = f"<em>{text}</em>"
        if c.get("underline"):
            text = f"<u>{text}</u>"
        if c.get("strikethrough"):
            text = f"<s>{text}</s>"
        out.append(text)
    return "".join(out)


def _plain(children: list) -> str:
    return "".join((c.get("text") or _plain(c.get("children"))) for c in children or [])


def render_blocks(blocks) -> str:
    if isinstance(blocks, str):  # tolerate a Markdown/plain text field
        return "".join(f"<p>{html.escape(p).replace(chr(10), '<br>')}</p>" for p in blocks.split("\n\n") if p.strip())
    out = []
    for b in blocks or []:
        t = b.get("type")
        if t == "paragraph":
            inner = _inline(b.get("children"))
            if inner.strip():
                out.append(f"<p>{inner}</p>")
        elif t == "heading":
            level = min(max(int(b.get("level") or 2), 2), 4)  # the page title is the only h1
            out.append(f"<h{level}>{_inline(b.get('children'))}</h{level}>")
        elif t == "list":
            tag = "ol" if b.get("format") == "ordered" else "ul"
            items = "".join(f"<li>{_inline(li.get('children'))}</li>" if li.get("type") == "list-item"
                            else render_blocks([li]) for li in b.get("children") or [])
            out.append(f"<{tag}>{items}</{tag}>")
        elif t == "quote":
            out.append(f"<blockquote>{_inline(b.get('children'))}</blockquote>")
        elif t == "code":
            out.append(f"<pre><code>{html.escape(_plain(b.get('children')))}</code></pre>")
        elif t == "image":
            img = b.get("image") or {}
            src = media_url(img)
            if src:
                alt = html.escape(img.get("alternativeText") or "", quote=True)
                size = f' width="{img["width"]}" height="{img["height"]}"' if img.get("width") and img.get("height") else ""
                cap = f"<figcaption>{html.escape(img['caption'])}</figcaption>" if img.get("caption") else ""
                out.append(f'<figure><img src="{html.escape(src, quote=True)}" alt="{alt}"{size} loading="lazy">{cap}</figure>')
    return "\n".join(out)


def reading_minutes(blocks) -> int:
    text = blocks if isinstance(blocks, str) else " ".join(_plain(b.get("children")) for b in blocks or [])
    return max(1, math.ceil(len(text.split()) / 220))


# ---------------------------------------------------------------------------
# Page shell: header, footer and head assets borrowed from the homepage
# ---------------------------------------------------------------------------

_shell_cache: dict = {}


def _shell() -> dict:
    path = os.path.join(_static, "index.html")
    mtime = os.path.getmtime(path)
    if _shell_cache.get("mtime") != mtime:
        src = open(path, encoding="utf-8").read()
        _shell_cache.update({
            "mtime": mtime,
            "head": re.search(r'(<link rel="preconnect".*?</style>)\s*<style>', src, re.S).group(1),
            "mobile": re.search(r"(<style>\s*img,svg.*?</style>)", src, re.S).group(1),
            "header": re.search(r"(<header .*?</header>)", src, re.S).group(1),
            "footer": re.search(r"(<footer.*?</footer>)", src, re.S).group(1),
        })
    return _shell_cache


ARTICLE_CSS = """
.prose{font-size:19px;line-height:1.7;color:#1F2638}
.prose p{margin:0 0 22px}
.prose h2{font-size:32px;line-height:1.2;font-weight:700;letter-spacing:-.025em;margin:48px 0 16px;color:#0B1020}
.prose h3{font-size:24px;line-height:1.3;font-weight:600;letter-spacing:-.02em;margin:36px 0 12px;color:#0B1020}
.prose h4{font-size:20px;font-weight:600;margin:28px 0 10px;color:#0B1020}
.prose ul,.prose ol{margin:0 0 22px;padding-left:26px}
.prose li{margin-bottom:8px}
.prose a{color:#1F6AE0;text-decoration:underline}
.prose blockquote{margin:28px 0;padding:4px 0 4px 22px;border-left:3px solid #1F6AE0;color:#3B4356;font-size:21px}
.prose code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:.9em;background:#EEF2F8;padding:2px 6px;border-radius:6px}
.prose pre{background:#0A1020;color:#EEF1F7;padding:20px;border-radius:16px;overflow-x:auto;margin:0 0 22px}
.prose pre code{background:none;padding:0;color:inherit}
.prose figure{margin:32px 0}
.prose img{max-width:100%;height:auto;border-radius:16px;display:block}
.prose figcaption{font-size:15px;color:#5B6478;margin-top:8px}
.post-card:hover h2{text-decoration:underline}
"""


def _page(title: str, description: str, canonical: str, body: str, extra_head: str = "", og_image: str = "", noindex: bool = False) -> str:
    s = _shell()
    t, d = html.escape(title, quote=True), html.escape(description, quote=True)
    robots = '<meta name="robots" content="noindex">\n' if noindex else ""
    og_img = f'<meta property="og:image" content="{html.escape(og_image, quote=True)}">\n<meta name="twitter:card" content="summary_large_image">\n' if og_image else '<meta name="twitter:card" content="summary">\n'
    return f"""<!doctype html>
<html lang="en-GB">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{t}</title>
<meta name="description" content="{d}">
<link rel="canonical" href="{html.escape(canonical, quote=True)}">
{robots}<meta name="theme-color" content="#0A1020">
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<link rel="apple-touch-icon" href="/static/brand/amverio-app-icon.svg">
<link rel="alternate" type="application/rss+xml" title="Amverio blog" href="{site_url()}/blog/rss.xml">
<meta property="og:type" content="{'article' if '/blog/' in canonical else 'website'}">
<meta property="og:site_name" content="Amverio">
<meta property="og:title" content="{t}">
<meta property="og:description" content="{d}">
<meta property="og:url" content="{html.escape(canonical, quote=True)}">
<meta property="og:locale" content="en_GB">
{og_img}{s['head']}
{s['mobile']}
<style>{ARTICLE_CSS}</style>
{extra_head}
</head>
<body>
<div style="font-family: Inter, system-ui, -apple-system, sans-serif; color: #0B1020; background: #FFFFFF; font-size: 17px; line-height: 1.5; letter-spacing: -0.01em">
{s['header']}
{body}
{s['footer']}
</div>
</body>
</html>"""


def _date(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).strftime("%-d %B %Y")
    except Exception:
        return ""


def _ld(obj: dict) -> str:
    return f'<script type="application/ld+json">{json.dumps(obj, ensure_ascii=False)}</script>'


def _trial_box() -> str:
    return """<aside style="margin-top: 56px; background: #0A1020; color: #EEF1F7; border-radius: 24px; padding: 36px">
<p style="font-size: 24px; font-weight: 700; letter-spacing: -0.02em; margin: 0 0 8px">Try an AI agent on your business</p>
<p style="font-size: 17px; color: #C3CAD8; margin: 0 0 20px">Get your own Amverio agent free for 14 days. No card needed.</p>
<a href="/trial" style="display: inline-block; padding: 12px 24px; background: #1F6AE0; color: #FFFFFF; border-radius: 999px; font-weight: 500">Get a free trial</a>
</aside>"""


def render_blog_index(page: int = 1, http=None) -> str:
    posts, pages = list_posts(page, http=http)
    base = site_url()
    cards = []
    for p in posts:
        slug = html.escape(p.get("slug") or "", quote=True)
        cover = media_url(p.get("cover"))
        img = (f'<img src="{html.escape(cover, quote=True)}" alt="" loading="lazy" style="width: 100%; aspect-ratio: 16 / 9; object-fit: cover; border-radius: 16px; display: block; margin-bottom: 18px">'
               if cover else '<div aria-hidden="true" style="width: 100%; aspect-ratio: 16 / 9; border-radius: 16px; background: #EEF2F8; margin-bottom: 18px"></div>')
        cat = f'<p style="font-size: 13px; font-weight: 600; letter-spacing: .08em; text-transform: uppercase; color: #1F6AE0; margin: 0 0 8px">{html.escape(p["category"])}</p>' if p.get("category") else ""
        cards.append(f"""<a class="post-card" href="/blog/{slug}" style="display: flex; flex-direction: column; color: #0B1020">
{img}{cat}<h2 style="font-size: 23px; line-height: 1.25; font-weight: 700; letter-spacing: -.02em; margin: 0 0 10px">{html.escape(p.get('title') or '')}</h2>
<p style="font-size: 16px; color: #3B4356; margin: 0 0 12px">{html.escape(p.get('excerpt') or '')}</p>
<p style="font-size: 14px; color: #5B6478; margin: 0">{_date(p.get('publishedAt') or '')}</p>
</a>""")
    if cards:
        grid = '<div style="display: grid; grid-template-columns: repeat(auto-fill, minmax(min(100%, 320px), 1fr)); gap: 48px 32px">' + "".join(cards) + "</div>"
    else:
        grid = '<p style="font-size: 20px; color: #3B4356; text-align: center; padding: 48px 0">Our first articles are on their way. In the meantime, <a href="/demo" style="color: #1F6AE0">try the live demos</a>.</p>'
    nav = ""
    if pages > 1:
        prev_link = f'<a href="/blog?page={page - 1}" style="color: #1F6AE0">‹ Newer</a>' if page > 1 else "<span></span>"
        next_link = f'<a href="/blog?page={page + 1}" style="color: #1F6AE0">Older ›</a>' if page < pages else "<span></span>"
        nav = f'<nav aria-label="Pages" style="display: flex; justify-content: space-between; margin-top: 64px; font-size: 18px">{prev_link}{next_link}</nav>'
    body = f"""<section style="background: #0A1020; color: #EEF1F7">
<div style="max-width: 1100px; margin: 0 auto; padding: 32px 24px 96px">
<nav aria-label="Breadcrumb" style="font-size: 13px; color: #9AA3B5; margin-bottom: 96px"><a href="/">Home</a> › <span aria-current="page" style="color: #C3CAD8">Blog</span></nav>
<p style="font-size: 21px; font-weight: 600; color: #6FA6FF; margin: 0 0 14px">Blog</p>
<h1 style="font-size: 64px; line-height: 1.05; font-weight: 700; letter-spacing: -0.035em; margin: 0 0 24px">Ideas for busy front desks.</h1>
<p style="font-size: 22px; line-height: 1.45; color: #C3CAD8; max-width: 680px; margin: 0">Practical guides on bookings, customer messaging, AI assistants and getting found online, for UK small businesses.</p>
</div>
</section>
<main style="background: #FFFFFF">
<div style="max-width: 1100px; margin: 0 auto; padding: 96px 24px 128px">
{grid}
{nav}
</div>
</main>"""
    canonical = f"{base}/blog" + (f"?page={page}" if page > 1 else "")
    ld = _ld({"@context": "https://schema.org", "@type": "Blog", "name": "Amverio blog", "url": f"{base}/blog",
              "publisher": {"@id": f"{base}/#org"}})
    return _page("Blog – Guides on AI Assistants, Bookings and Customer Messaging | Amverio",
                 "Practical guides on bookings, customer messaging, AI assistants and getting found online, for UK small businesses.",
                 canonical, body, extra_head=ld, noindex=bool(posts) is False and page > 1)


def render_post(post: dict) -> str:
    base = site_url()
    slug = post.get("slug") or ""
    url = f"{base}/blog/{slug}"
    seo = post.get("seo") or {}
    title = (seo.get("metaTitle") or "").strip() or f"{post.get('title', '')} | Amverio"
    description = (seo.get("metaDescription") or "").strip() or (post.get("excerpt") or "")
    canonical = (seo.get("canonicalUrl") or "").strip() or url
    cover = media_url(post.get("cover"))
    share = media_url(seo.get("shareImage")) or cover
    content = post.get("content")
    published = post.get("publishedAt") or ""
    author = (post.get("authorName") or "").strip() or "Amverio"
    cat = f'<p style="font-size: 15px; font-weight: 600; letter-spacing: .08em; text-transform: uppercase; color: #6FA6FF; margin: 0 0 14px">{html.escape(post["category"])}</p>' if post.get("category") else ""
    cover_html = (f'<img src="{html.escape(cover, quote=True)}" alt="{html.escape((post.get("cover") or {}).get("alternativeText") or "", quote=True)}" style="width: 100%; height: auto; border-radius: 24px; display: block; margin: -64px 0 48px; position: relative; box-shadow: 0 30px 60px -30px rgba(4,8,20,.5)">'
                  if cover else "")
    body = f"""<section style="background: #0A1020; color: #EEF1F7">
<div style="max-width: 800px; margin: 0 auto; padding: 32px 24px {'112' if cover else '80'}px">
<nav aria-label="Breadcrumb" style="font-size: 13px; color: #9AA3B5; margin-bottom: 72px"><a href="/">Home</a> › <a href="/blog">Blog</a> › <span aria-current="page" style="color: #C3CAD8">{html.escape(post.get('title') or '')}</span></nav>
{cat}<h1 style="font-size: 52px; line-height: 1.08; font-weight: 700; letter-spacing: -0.035em; margin: 0 0 20px">{html.escape(post.get('title') or '')}</h1>
<p style="font-size: 21px; line-height: 1.45; color: #C3CAD8; margin: 0 0 24px">{html.escape(post.get('excerpt') or '')}</p>
<p style="font-size: 15px; color: #9AA3B5; margin: 0">{html.escape(author)} · <time datetime="{html.escape(published, quote=True)}">{_date(published)}</time> · {reading_minutes(content)} min read</p>
</div>
</section>
<main style="background: #FFFFFF">
<article style="max-width: 800px; margin: 0 auto; padding: 0 24px 128px">
{cover_html}<div class="prose"{'' if cover else ' style="padding-top: 64px"'}>
{render_blocks(content)}
</div>
{_trial_box()}
<p style="margin-top: 40px"><a href="/blog" style="color: #1F6AE0; font-size: 17px">‹ All articles</a></p>
</article>
</main>"""
    ld = _ld({
        "@context": "https://schema.org", "@type": "BlogPosting", "headline": post.get("title") or "",
        "description": description, "url": url, "mainEntityOfPage": url,
        "datePublished": published, "dateModified": post.get("updatedAt") or published,
        "author": {"@type": "Organization" if author == "Amverio" else "Person", "name": author},
        "publisher": {"@id": f"{base}/#org"}, **({"image": share} if share else {}),
    }) + _ld({"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": [
        {"@type": "ListItem", "position": 1, "name": "Home", "item": f"{base}/"},
        {"@type": "ListItem", "position": 2, "name": "Blog", "item": f"{base}/blog"},
        {"@type": "ListItem", "position": 3, "name": post.get("title") or "", "item": url}]})
    return _page(title, description, canonical, body, extra_head=ld, og_image=share, noindex=bool(seo.get("noIndex")))


def render_rss(http=None) -> str:
    posts, _ = list_posts(1, http=http)
    base = site_url()
    items = []
    for p in posts:
        link = f"{base}/blog/{p.get('slug')}"
        try:
            pub = datetime.fromisoformat((p.get("publishedAt") or "").replace("Z", "+00:00")).strftime("%a, %d %b %Y %H:%M:%S +0000")
        except Exception:
            pub = ""
        items.append(f"<item><title>{html.escape(p.get('title') or '')}</title><link>{link}</link><guid>{link}</guid>"
                     f"<pubDate>{pub}</pubDate><description>{html.escape(p.get('excerpt') or '')}</description></item>")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0"><channel><title>Amverio blog</title>'
            f"<link>{base}/blog</link><description>Guides for UK small businesses on bookings, messaging and AI assistants.</description>"
            f"<language>en-gb</language>{''.join(items)}</channel></rss>")


def sitemap_with_posts(static_sitemap: str, http=None) -> str:
    """Adds /blog and every published post to the static sitemap.xml."""
    base = site_url()
    extra = [f"  <url><loc>{base}/blog</loc></url>"]
    for slug, updated in all_post_slugs(http=http):
        lastmod = f"<lastmod>{html.escape(updated[:10])}</lastmod>" if updated else ""
        extra.append(f"  <url><loc>{base}/blog/{html.escape(slug)}</loc>{lastmod}</url>")
    return static_sitemap.replace("</urlset>", "\n".join(extra) + "\n</urlset>")
