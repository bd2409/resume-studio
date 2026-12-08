import base64
import html
import json
import logging
import re
import secrets
import shutil
import tempfile
import threading
import urllib.parse
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi import Depends
from fastapi.concurrency import run_in_threadpool

from . import ai, auth, blog, config, db, faq, linkedin, mailer, payments, quiz, render, sheet
from .profile import PROFILE
from .schemas import Profile, Resume

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")

BASE = Path(__file__).parent
ALLOWED_EXT = {".pdf", ".docx", ".doc", ".rtf", ".odt", ".txt"}

app = FastAPI(title=config.SITE_NAME, docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")


@app.get("/ai", include_in_schema=False)
def ai_page_slash():
    # The /ai pages use relative links, so they need the trailing slash.
    return RedirectResponse("/ai/", status_code=301)


# AI automations for US real-estate agents: a static services page and demo, no server-side logic.
app.mount("/ai", StaticFiles(directory=BASE / "ai_site", html=True), name="ai_site")
templates = Jinja2Templates(directory=BASE / "templates")
# Blog posts shown on the home page: one for each audience (founders and job seekers).
HOME_POSTS = ["startup-marketing-engine-checklist", "tailor-resume-to-job-description", "strategy-frameworks-for-founders"]
templates.env.globals.update(linkedin_posts=lambda limit=None: linkedin.posts(limit), cfg=config, year=datetime.now().year, me=PROFILE, resume_templates=render.TEMPLATES,
                             latest_posts=blog.POSTS[:3], featured_posts=blog.featured(HOME_POSTS),
                             services_schema=[
                                 {"@type": "Offer", "price": pr["price"], "priceCurrency": "INR",
                                  "url": f"{config.SITE_URL}/book/{k}" if pr["service"] else f"{config.SITE_URL}/build?product={k}",
                                  "itemOffered": {"@type": "Service", "name": pr["label"], "description": pr["blurb"]}}
                                 for k, pr in config.PRODUCTS.items() if k != "version"])

_generation_lock = threading.Lock()
_running = set()


# ------------------------------------------------------------------ helpers

def current_user(request):
    return auth.read_cookie(request.cookies.get(auth.COOKIE)) if auth.enabled() else None


def current_user_email(request):
    user = current_user(request)
    return user["email"] if user else None


DEVICE_COOKIE = "rs_device"


def device_id(request):
    """A random id kept in a long-lived cookie, so one browser gets one free resume even with a new email."""
    value = request.cookies.get(DEVICE_COOKIE, "")
    return value if re.fullmatch(r"[A-Za-z0-9_-]{16,64}", value) else None


def remember_device(response, value):
    response.set_cookie(DEVICE_COOKIE, value, max_age=5 * 365 * 86400, httponly=True, samesite="lax",
                        secure=config.SITE_URL.startswith("https"))
    return response


def free_trial_state(request, order):
    """None when the free resume doesn't apply to this order, else "eligible", "used" or "full" (today's are gone)."""
    if not (config.FREE_TRIAL and order["status"] == "awaiting_payment" and (order.get("product") or "resume") == "resume"
            and not order.get("parent_id") and (config.AI_MODE == "live" or config.DEV_SKIP_PAYMENT)):
        return None
    if db.free_trial_used(order["email"], order["phone"], current_user_email(request) or order.get("user_email"),
                          device_id(request) or order.get("device_id"), exclude_id=order["id"]):
        return "used"
    if db.free_trials_today() >= config.FREE_TRIALS_PER_DAY:
        return "full"
    return "eligible"


def page(request, name, **ctx):
    ctx.setdefault("user", current_user(request))
    return templates.TemplateResponse(request, name, ctx)


def order_dir(order_id):
    return config.FILES_DIR / order_id


def output_paths(order):
    safe = re.sub(r"[^A-Za-z0-9]+", "_", order["customer_name"]).strip("_") or "Resume"
    d = order_dir(order["id"])
    return d / f"{safe}_Resume.docx", d / f"{safe}_Resume.pdf"


def cover_paths(order):
    docx_path, _ = output_paths(order)
    stem = docx_path.with_name(docx_path.name.replace("_Resume.docx", "_Cover_Letter.docx"))
    return stem, stem.with_suffix(".pdf")


def load_order(token):
    order = db.get_by_token(token)
    if not order:
        raise HTTPException(404, "Order not found")
    return order


def editable(order):
    if not order["paid_at"]:
        return False
    paid = datetime.fromisoformat(order["paid_at"])
    return datetime.now(timezone.utc) - paid < timedelta(days=config.EDIT_WINDOW_DAYS)


def render_files(order, resume: Resume, trim=False):
    """Writes the Word, PDF and preview files within the 2-page limit. Returns the resume as rendered
    (with trim=True, an AI-written resume may lose its least important lines to fit)."""
    docx_path, pdf_path = output_paths(order)
    template = order.get("template") or render.DEFAULT_TEMPLATE
    data, _ = render.build_fitted(resume.model_dump(), docx_path, template, trim=trim)
    resume = Resume.model_validate(data)
    render.to_previews(pdf_path)
    if order.get("cover_json"):
        cover_docx, _ = cover_paths(order)
        render.build_cover(resume.header.model_dump(), json.loads(order["cover_json"]), cover_docx, template,
                           datetime.now().strftime("%d %B %Y"))
        render.to_pdf(cover_docx)
    return resume


# ------------------------------------------------------------------ generation

def product_of(order):
    return config.PRODUCTS.get(order.get("product") or "resume", config.PRODUCTS["resume"])


def extra_of(order):
    return json.loads(order.get("extra_json") or "{}")


def owner_alert(order, what):
    product = product_of(order)
    free = (order.get("rzp_payment_id") or "").startswith(db.FREE_PREFIX)
    lines = [f"{what}: {product['label']} ({'FREE first resume' if free else 'Rs ' + str(order['amount_paise'] // 100)})",
             f"{order['customer_name']} · {order['email']} · {order['phone']}"]
    lines += [f"{k.replace('_', ' ').capitalize()}: {v}" for k, v in extra_of(order).items() if v]
    if order.get("target_role"):
        lines.append(f"Target role: {order['target_role']}")
    link = f"{config.SITE_URL}/order/{order['token']}"
    lines.append(link)
    mailer.owner_alert(f"{what}: {product['label']} - {order['customer_name']}", lines)
    sheet.append(what, order["customer_name"], order["email"], order["phone"],
                 product["label"] + (f" (target: {order['target_role']})" if order.get("target_role") else ""),
                 "Free" if free else f"Rs {order['amount_paise'] // 100}", order.get("source") or "", link)


def started_row(order_id, price=None):
    """Sheet row the moment someone fills in a resume or booking form, even if they never pay or finish."""
    order = db.get_by_id(order_id)
    product = product_of(order)
    sheet.append(f"Started: {product['label']} (not finished yet)", order["customer_name"], order["email"],
                 order["phone"], order.get("target_role") or "", price or f"Rs {order['amount_paise'] // 100}",
                 order.get("source") or "", f"{config.SITE_URL}/order/{order['token']}")


def run_generation(order_id, instructions="", part="all"):
    """part: "all" on first run, or "resume" / "linkedin" / "pack" when the customer regenerates one deliverable."""
    with _generation_lock:
        if order_id in _running:
            return
        _running.add(order_id)
    try:
        order = db.get_by_id(order_id)
        product = product_of(order)
        if product["service"]:
            # Calls and audits are done by Bhargab himself: confirm the booking and tell him.
            if order["status"] in ("paid", "generating"):
                db.update(order_id, status="ready", progress="")
                mailer.booking_confirmed(order)
                owner_alert(order, "New booking")
            return
        do_resume = product["resume"] and part in ("all", "resume")
        do_linkedin = product["linkedin"] and part in ("all", "linkedin")
        do_pack = bool(product["pack"]) and part in ("all", "pack")
        first_time = not order["resume_json"] and not order["linkedin_json"] and not order["pack_json"]
        db.update(order_id, status="generating", error="", progress="Reading your resumes")
        updates = {}
        if config.AI_MODE == "mock":
            time.sleep(2)
            if do_resume:
                resume, notes = ai.mock_generate()
                if not order["cover_json"]:
                    updates["cover_json"] = ai.mock_cover_letter(resume).model_dump_json()
            if do_linkedin:
                updates["linkedin_json"] = ai.mock_linkedin().model_dump_json()
            if do_pack:
                updates["pack_json"] = ai.mock_pack(product["pack"]).model_dump_json()
        else:
            if order["profile_json"]:
                profile = Profile.model_validate_json(order["profile_json"])
            else:
                files = [order_dir(order_id) / "uploads" / f for f in json.loads(order["files_json"])]
                profile = ai.extract_profile(files)
                db.update(order_id, profile_json=profile.model_dump_json())
            job = ai.job_brief(order["job_description"], order["target_role"])
            if do_resume:
                db.update(order_id, progress="Writing and checking your tailored resume")
                resume, notes = ai.write_and_verify(profile, job, instructions)
                if not order["cover_json"]:
                    db.update(order_id, progress="Writing your cover letter")
                    try:
                        updates["cover_json"] = ai.write_cover_letter(profile, job, resume).model_dump_json()
                    except Exception:
                        log.exception("Cover letter failed for %s", order_id)  # the resume still ships
            if do_linkedin:
                db.update(order_id, progress="Rewriting your LinkedIn profile")
                updates["linkedin_json"] = ai.write_linkedin(profile, job, instructions).model_dump_json()
            if do_pack:
                db.update(order_id, progress=f"Writing your {product['label'].lower()}")
                details = extra_of(order).get("offer_details", "")
                updates["pack_json"] = ai.write_pack(product["pack"], profile, job, details, instructions).model_dump_json()
        if updates:
            db.update(order_id, **updates)
        if do_resume:
            db.update(order_id, progress="Creating your Word and PDF files")
            resume = render_files(db.get_by_id(order_id), resume, trim=True)
            db.update(order_id, resume_json=resume.model_dump_json(), notes_json=json.dumps(notes))
        db.update(order_id, status="ready", progress="")
        if first_time:
            done = db.get_by_id(order_id)
            mailer.order_ready(done)
            # Tell Bhargab about every new order, so he knows who used the service even if they never download.
            owner_alert(done, "Premium order to review" if product["human"] else
                        "New free resume" if (done["rzp_payment_id"] or "").startswith(db.FREE_PREFIX) else "New paid order")
    except Exception as exc:
        log.exception("Generation failed for %s", order_id)
        db.update(order_id, status="failed", progress="", error=str(exc)[:500])
    finally:
        with _generation_lock:
            _running.discard(order_id)


def start_generation(background: BackgroundTasks, order_id, instructions="", part="all"):
    db.update(order_id, status="generating", progress="Starting")
    background.add_task(run_generation, order_id, instructions, part)


def cleanup_loop():
    while True:
        try:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=config.RETENTION_DAYS)).isoformat()
            for order_id in db.expired_orders(cutoff):
                if order_dir(order_id).exists():
                    shutil.rmtree(order_dir(order_id), ignore_errors=True)
                    db.purge_content(order_id)
                    log.info("Deleted files for %s (retention)", order_id)
        except Exception:
            log.exception("Cleanup failed")
        time.sleep(6 * 3600)


@app.on_event("startup")
def startup():
    db.init()
    linkedin.start()
    threading.Thread(target=cleanup_loop, daemon=True).start()
    # Resume work interrupted by a restart.
    with db.conn() as c:
        stuck = [r["id"] for r in c.execute("SELECT id FROM orders WHERE status IN ('paid', 'generating')")]
    for order_id in stuck:
        threading.Thread(target=run_generation, args=(order_id,), daemon=True).start()


# ------------------------------------------------------------------ website pages

STATIC_PAGES = {
    "/": "personal.html",
    "/resume": "home.html",
    "/pricing": "pricing.html",
    "/contact": "contact.html",
    "/terms": "terms.html",
    "/privacy": "privacy.html",
    "/refund-policy": "refund.html",
    "/services": "services.html",
    "/colleges": "colleges.html",
    "/free": "free.html",
    "/free/marketing-scorecard": "scorecard.html",
    "/editorial-policy": "editorial.html",
}


def _static_page(template):
    def handler(request: Request):
        return page(request, template)
    return handler


for _path, _template in STATIC_PAGES.items():
    app.add_api_route(_path, _static_page(_template), methods=["GET"], response_class=HTMLResponse)


# Short, clean links for LinkedIn DMs: bhargabdas.in/check reads better than a long /free/...?utm_... link.
SHORT_LINKS = {"/check": "/free/resume-check", "/playbook": "/free/playbook", "/scorecard": "/free/marketing-scorecard",
               "/quiz": "/free/hidden-gem"}
# /quiz is shared in public LinkedIn posts rather than DMs, so it is tagged as a post by default.
SHORT_LINK_SOURCE = {"/quiz": "utm_source=linkedin&utm_medium=post"}


def _short_link(target, default="utm_source=linkedin&utm_medium=dm"):
    def handler(request: Request):
        query = str(request.url.query) or default
        return RedirectResponse(f"{target}?{query}", status_code=302)
    return handler


for _path, _target in SHORT_LINKS.items():
    app.add_api_route(_path, _short_link(_target, SHORT_LINK_SOURCE.get(_path, "utm_source=linkedin&utm_medium=dm")),
                      methods=["GET"], include_in_schema=False)

BOT_UA = re.compile(r"bot|crawl|spider|preview|slurp|facebookexternalhit|whatsapp|embedly|headless", re.I)


@app.middleware("http")
async def count_free_page_views(request: Request, call_next):
    """Counts views of the free tools by source, so /admin shows how many people opened each link vs. used it."""
    response = await call_next(request)
    path = request.url.path.rstrip("/") or "/"
    if request.method == "GET" and path.startswith("/free") and response.status_code == 200 \
            and not BOT_UA.search(request.headers.get("user-agent", "")) and "t" not in request.query_params:
        q = request.query_params
        source = " / ".join(x for x in (q.get("utm_source", ""), q.get("utm_medium", "")) if x)[:60]
        if not source:
            ref = request.headers.get("referer", "")
            host = urllib.parse.urlparse(ref).netloc.lower()
            source = "linkedin" if "linkedin" in host or "lnkd" in host else ("direct" if not host else
                                                                               "internal" if "bhargabdas" in host else host)
        try:
            await run_in_threadpool(db.add_visit, path, source)
        except Exception:
            log.exception("Could not count visit")
        if source not in ("internal",) and not request.cookies.get("rs_src"):
            response.set_cookie("rs_src", source, max_age=60 * 60 * 24 * 30, samesite="lax")
    return response


PUBLIC_PAGES = ["/", "/resume", "/blog", "/services", "/free", "/free/playbook", "/free/resume-check", "/free/marketing-scorecard", "/free/hidden-gem", "/book/claude", "/colleges", "/pricing", "/faq", "/contact", "/terms", "/privacy", "/refund-policy", "/editorial-policy", "/ai/", "/ai/demo.html"]


AI_CRAWLERS = ["GPTBot", "OAI-SearchBot", "ChatGPT-User", "ClaudeBot", "Claude-SearchBot", "Claude-User",
               "PerplexityBot", "Google-Extended", "Applebot-Extended", "Bingbot"]


@app.get("/robots.txt", response_class=PlainTextResponse)
def robots():
    private = "Disallow: /order/\nDisallow: /admin\nDisallow: /webhooks/\nDisallow: /account\n"
    # Search engines and AI assistants are welcome on the public pages, so they can cite and recommend the site.
    ai_rules = "".join(f"User-agent: {bot}\nAllow: /\n{private}\n" for bot in AI_CRAWLERS)
    return f"User-agent: *\nAllow: /\n{private}\n{ai_rules}Sitemap: {config.SITE_URL}/sitemap.xml\n"


@app.get("/sitemap.xml")
def sitemap():
    today = datetime.now(timezone.utc).date().isoformat()
    entries = [(path, today, "1.0" if path in ("/", "/resume") else "0.7" if path in ("/blog", "/services", "/free") else "0.5")
               for path in PUBLIC_PAGES]
    entries += [(f"/blog/{p['slug']}", p["updated"].isoformat(), "0.8") for p in blog.POSTS]
    urls = "".join(f"<url><loc>{config.SITE_URL}{path}</loc><lastmod>{mod}</lastmod><priority>{prio}</priority></url>"
                   for path, mod, prio in entries)
    xml = f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>'
    return Response(xml, media_type="application/xml")


@app.get("/llms.txt", response_class=PlainTextResponse)
def llms_txt():
    """A plain-text guide to the site for AI assistants (the llms.txt convention)."""
    u = config.SITE_URL
    lines = [f"# {config.SITE_NAME} by {PROFILE['name']}", "",
             f"> {PROFILE['name']} is the founder of Furrytail, a natural pet-care brand sold B2C and D2C (since Dec 2025), "
             "after 18+ years in B2B marketing. He also helps startups with marketing, and helps students and working "
             f"professionals with career counselling, resumes and LinkedIn, based in India. {config.SITE_NAME} ({u}/resume) "
             "writes job-tailored, ATS-friendly resumes and cover letters from a customer's own existing resumes, "
             "checking every line against their real experience. It also offers LinkedIn makeovers, interview, outreach and "
             "salary negotiation packs, free tools for professionals over 35, 1:1 Claude AI coaching, career calls and "
             "startup marketing audits.", "",
             "## Services and prices (one-time, in Indian rupees)"]
    for key, pr in config.PRODUCTS.items():
        if key == "version":
            continue
        link = f"{u}/book/{key}" if pr["service"] else f"{u}/build?product={key}"
        lines.append(f"- [{pr['label']}]({link}): Rs {pr['price']:,}. {pr['blurb']}")
    lines += ["", "## Free tools",
              f"- [Free age-proof resume check]({u}/free/resume-check): score out of 100 and fixes for experienced professionals",
              f"- [35+ Career Comeback Playbook]({u}/free/playbook): resume and LinkedIn fixes plus 15 Claude prompts",
              f"- [Free startup marketing scorecard]({u}/free/marketing-scorecard): 10 questions that show which parts of a startup's marketing engine are missing",
              "", "## Key facts",
              "- Resumes use only facts from the customer's own uploaded resumes; nothing is invented.",
              "- Output: editable Word and PDF, four ATS-friendly single-column designs, one page under 5 years of experience, two pages at most otherwise.",
              f"- Edits for {config.EDIT_WINDOW_DAYS} days, {config.MAX_REGENERATIONS} free regenerations; files deleted after {config.RETENTION_DAYS} days.",
              "- Payments by UPI, cards, netbanking and wallets through Cashfree.",
              "", "## Guides"]
    lines += [f"- [{p['title']}]({u}/blog/{p['slug']}): {p['summary']}" for p in blog.POSTS]
    lines += ["", "## More", f"- [About {PROFILE['name']}]({u}/)", f"- [All services]({u}/services)", f"- [Pricing]({u}/pricing)",
              f"- [FAQ]({u}/faq)", f"- [Contact]({u}/contact)"]
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------ blog and FAQ

def _faq_schema(pairs):
    return {"@type": "FAQPage", "mainEntity": [
        {"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}} for q, a in pairs]}


@app.get("/faq", response_class=HTMLResponse)
def faq_page(request: Request):
    items = faq.items()
    return page(request, "faq.html", faqs=items, schema={"@context": "https://schema.org", **_faq_schema(items)})


@app.get("/blog", response_class=HTMLResponse)
def blog_index(request: Request):
    schema = {"@context": "https://schema.org", "@type": "Blog", "name": f"{config.SITE_NAME} blog",
              "url": f"{config.SITE_URL}/blog",
              "author": {"@type": "Person", "name": PROFILE["name"], "url": f"{config.SITE_URL}/"},
              "blogPost": [{"@type": "BlogPosting", "headline": p["title"], "url": f"{config.SITE_URL}/blog/{p['slug']}",
                            "datePublished": p["date"].isoformat()} for p in blog.POSTS]}
    return page(request, "blog_index.html", posts=blog.POSTS, schema=schema)


@app.get("/blog/feed.xml")
def blog_feed():
    from email.utils import format_datetime
    from xml.sax.saxutils import escape
    items = "".join(
        f"<item><title>{escape(p['title'])}</title><link>{config.SITE_URL}/blog/{p['slug']}</link>"
        f"<guid>{config.SITE_URL}/blog/{p['slug']}</guid><description>{escape(p['description'])}</description>"
        f"<pubDate>{format_datetime(datetime(p['date'].year, p['date'].month, p['date'].day, tzinfo=timezone.utc))}</pubDate></item>"
        for p in blog.POSTS)
    xml = (f'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>{escape(config.SITE_NAME)} blog</title>'
           f"<link>{config.SITE_URL}/blog</link><description>Career guides by {escape(PROFILE['name'])}</description>{items}</channel></rss>")
    return Response(xml, media_type="application/rss+xml")


@app.get("/blog/{slug}", response_class=HTMLResponse)
def blog_post(request: Request, slug: str):
    post = blog.BY_SLUG.get(slug)
    if not post:
        raise HTTPException(404)
    url = f"{config.SITE_URL}/blog/{slug}"
    graph = [
        {"@type": "BlogPosting", "@id": url + "#article", "headline": post["title"], "description": post["description"],
         "abstract": post["summary"], "datePublished": post["date"].isoformat(), "dateModified": post["updated"].isoformat(),
         "keywords": post["keywords"], "articleSection": post["category"], "inLanguage": "en-IN", "mainEntityOfPage": url,
         "image": config.SITE_URL + PROFILE["photo"],
         "author": {"@type": "Person", "name": PROFILE["name"], "url": f"{config.SITE_URL}/", "sameAs": [PROFILE["linkedin"]]},
         "publisher": {"@type": "Organization", "name": config.SITE_NAME, "url": f"{config.SITE_URL}/resume"}},
        {"@type": "BreadcrumbList", "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "Home", "item": f"{config.SITE_URL}/"},
            {"@type": "ListItem", "position": 2, "name": "Blog", "item": f"{config.SITE_URL}/blog"},
            {"@type": "ListItem", "position": 3, "name": post["title"], "item": url}]},
    ]
    if post["faqs"]:
        graph.append(_faq_schema([(f["q"], f["a"]) for f in post["faqs"]]))
    related = [p for p in blog.POSTS if p["slug"] != slug and p["category"] == post["category"]]
    related += [p for p in blog.POSTS if p["slug"] != slug and p not in related]
    return page(request, "blog_post.html", post=post, related=related[:3],
                schema={"@context": "https://schema.org", "@graph": graph}, og_type="article")


# ------------------------------------------------------------------ accounts

def _safe_next(target):
    return target if target and target.startswith("/") and not target.startswith("//") else "/account"


@app.get("/signin", response_class=HTMLResponse)
def signin(request: Request, next: str = "/account"):
    if current_user(request):
        return RedirectResponse(_safe_next(next), status_code=303)
    return page(request, "signin.html", next=_safe_next(next), google_enabled=auth.enabled())


@app.post("/auth/google")
async def auth_google(request: Request):
    """Receives the Google ID token from the sign-in button (same-origin fetch) and starts a session."""
    body = await request.json()
    result = auth.verify_google(body.get("credential", "")) if auth.enabled() else None
    if not result:
        raise HTTPException(400, "Sign-in failed. Please try again.")
    email, name = result
    response = JSONResponse({"next": _safe_next(body.get("next"))})
    response.set_cookie(auth.COOKIE, auth.make_cookie(email, name), max_age=auth.MAX_AGE, httponly=True,
                        secure=config.SITE_URL.startswith("https"), samesite="lax")
    return response


@app.get("/signout")
def signout():
    response = RedirectResponse("/resume", status_code=303)
    response.delete_cookie(auth.COOKIE)
    return response


@app.get("/account", response_class=HTMLResponse)
def account(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/signin?next=/account", status_code=303)
    orders = [o for o in db.orders_for_email(user["email"]) if o["status"] != "awaiting_payment" or o["user_email"]]
    for o in orders:
        o["has_preview"] = (order_dir(o["id"]) / "preview-1.png").exists()
        o["notes"] = json.loads(o["notes_json"] or "{}")
    return page(request, "account.html", orders=orders)


@app.get("/healthz")
def healthz():
    # Setup status without any secret values, so the owner can see why checkout is hidden.
    return {"ok": True, "ai_connected": config.AI_MODE == "live", "cashfree_keys_set": payments.enabled(),
            "cashfree_mode": payments.mode(), "checkout_for_everyone": payments.enabled() and config.AI_MODE == "live"
            and payments.mode() == "production",
            "emails": mailer.status() or "set up", "owner_alerts_to": "set" if config.OWNER_EMAIL else "not set",
            "emails_sent_via": mailer.method(), "last_emails": mailer.recent_results(),
            "linkedin_posts_embedded": f"{sum(1 for p in linkedin.posts() if p['embed'])} of {len(linkedin.POSTS)}"}


# ------------------------------------------------------------------ order flow

@app.get("/build", response_class=HTMLResponse)
def build_form(request: Request):
    return page(request, "build.html", error=None, form={})


@app.post("/build", response_class=HTMLResponse)
async def build_submit(
    request: Request,
    customer_name: str = Form(...),
    email: str = Form(...),
    phone: str = Form(...),
    job_description: str = Form(""),
    mode: str = Form("tailor"),
    product: str = Form("resume"),
    target_role: str = Form(""),
    consent: str = Form(None),
    template: str = Form(render.DEFAULT_TEMPLATE),
    offer_details: str = Form(""),
    resumes: list[UploadFile] = File(...),
    background: BackgroundTasks = None,
):
    if template not in render.TEMPLATES:
        template = render.DEFAULT_TEMPLATE
    mode = "improve" if mode == "improve" else "tailor"
    if product not in config.CAREER_PRODUCTS:
        product = "resume"
    if mode == "improve":
        job_description = ""
    form = {"customer_name": customer_name, "email": email, "phone": phone, "job_description": job_description,
            "template": template, "mode": mode, "target_role": target_role, "product": product,
            "offer_details": offer_details}
    resumes = [f for f in resumes if f.filename]

    def fail(msg):
        return page(request, "build.html", error=msg, form=form)

    if not consent:
        return fail("Please agree to the terms and privacy policy to continue.")
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email.strip()):
        return fail("Please enter a valid email address.")
    if len(re.sub(r"\D", "", phone)) < 10:
        return fail("Please enter a valid phone number.")
    if mode == "tailor" and len(job_description.strip()) < 150:
        return fail("Please paste the full job description (at least a few lines).")
    if mode == "improve" and len(target_role.strip()) < 3:
        return fail("Please tell us the kind of role you're aiming for.")
    if product == "salary" and len(offer_details.strip()) < 20:
        return fail("Please tell us about the offer: the company, role and the numbers you have.")
    if not resumes:
        return fail("Please upload at least one resume.")
    saved, error = await read_uploads(resumes)
    if error:
        return fail(error)

    order = db.create_order(customer_name.strip(), email.strip(), phone.strip(), job_description.strip(),
                            [], config.PRODUCTS[product]["price"] * 100)
    extra = {"offer_details": offer_details.strip()[:3000]} if product == "salary" else {}
    device = device_id(request) or secrets.token_urlsafe(18)
    db.update(order["id"], files_json=json.dumps(store_uploads(order["id"], saved)), template=template,
              target_role=target_role.strip()[:120], product=product, extra_json=json.dumps(extra),
              user_email=current_user_email(request), device_id=device, source=_source(request))
    eligible = free_trial_state(request, db.get_by_id(order["id"])) == "eligible"
    started_row(order["id"], "Free (first one)" if eligible else None)
    if eligible:
        # Their first resume is free: skip the "Almost there" payment page and start writing straight away.
        return remember_device(free_trial(order["token"], request, background), device)
    return remember_device(RedirectResponse(f"/order/{order['token']}", status_code=303), device)


async def read_uploads(files):
    """Returns ([(ext, bytes)], error message or None)."""
    if len(files) > config.MAX_RESUMES:
        return [], f"You can upload at most {config.MAX_RESUMES} resumes."
    saved = []
    for f in files:
        ext = Path(f.filename).suffix.lower()
        if ext not in ALLOWED_EXT:
            return [], f"{f.filename}: please upload PDF or Word files."
        data = await f.read()
        if len(data) > config.MAX_FILE_MB * 1024 * 1024:
            return [], f"{f.filename} is larger than {config.MAX_FILE_MB} MB."
        saved.append((ext, data))
    return saved, None


def store_uploads(order_id, saved):
    up = order_dir(order_id) / "uploads"
    up.mkdir(parents=True, exist_ok=True)
    names = []
    for i, (ext, data) in enumerate(saved, 1):
        name = f"resume_{i}{ext}"
        (up / name).write_bytes(data)
        names.append(name)
    return names


BOOKING_FIELDS = {
    "call": [("topic", "What would you like to discuss?", True), ("linkedin_url", "Your LinkedIn profile (optional)", False),
             ("preferred_times", "Days and times that suit you", False)],
    "audit": [("company", "Company or brand name", True), ("website", "Website or app link", True),
              ("stage", "Stage and size (for example: seed, 12 people, Rs 40 lakh monthly revenue)", True),
              ("goals", "What do you want marketing to achieve in the next 6 months?", True),
              ("channels", "What are you doing in marketing today? (optional)", False)],
    "claude": [("work", "Your work or business (for example: HR head at a manufacturing company)", True),
               ("goal", "What would you like Claude to help you do? A project, report, task or workflow", True),
               ("level", "Have you used ChatGPT, Claude or other AI tools before? (optional)", False),
               ("preferred_times", "Days and times that suit you", False)],
}


@app.get("/book/{product}", response_class=HTMLResponse)
def book_form(request: Request, product: str):
    if product not in BOOKING_FIELDS:
        raise HTTPException(404)
    return page(request, "book.html", key=product, product=config.PRODUCTS[product],
                fields=BOOKING_FIELDS[product], error=None, form={})


@app.post("/book/{product}", response_class=HTMLResponse)
async def book_submit(request: Request, product: str):
    if product not in BOOKING_FIELDS:
        raise HTTPException(404)
    f = await request.form()
    g = lambda k: (f.get(k) or "").strip() if isinstance(f.get(k), str) else ""  # noqa: E731
    form = {k: g(k) for k in ["customer_name", "email", "phone"] + [n for n, _, _ in BOOKING_FIELDS[product]]}

    def fail(msg):
        return page(request, "book.html", key=product, product=config.PRODUCTS[product],
                    fields=BOOKING_FIELDS[product], error=msg, form=form)

    if not g("consent"):
        return fail("Please agree to the terms and privacy policy to continue.")
    if len(form["customer_name"]) < 2:
        return fail("Please enter your name.")
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", form["email"]):
        return fail("Please enter a valid email address.")
    if len(re.sub(r"\D", "", form["phone"])) < 10:
        return fail("Please enter a valid phone number.")
    for name, label, required in BOOKING_FIELDS[product]:
        if required and len(form[name]) < 2:
            return fail(f"Please fill in: {label}")
    files = [x for x in f.getlist("resumes") if getattr(x, "filename", "")]
    saved, error = await read_uploads(files)
    if error:
        return fail(error)
    order = db.create_order(form["customer_name"], form["email"], form["phone"], "", [],
                            config.PRODUCTS[product]["price"] * 100)
    extra = {name: form[name][:2000] for name, _, _ in BOOKING_FIELDS[product]}
    db.update(order["id"], product=product, extra_json=json.dumps(extra), user_email=current_user_email(request),
              files_json=json.dumps(store_uploads(order["id"], saved)) if saved else "[]", source=_source(request))
    started_row(order["id"])
    return RedirectResponse(f"/order/{order['token']}", status_code=303)


# ------------------------------------------------------------------ free lead magnets (for 35+ professionals)

def _valid_email(email):
    return re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email or "") is not None


def _source(request):
    """Where a visitor first came from (utm_source / utm_medium), remembered in a cookie by the visit counter."""
    return request.cookies.get("rs_src", "")[:60]


def lead_alert(request, kind, name, email, phone, detail=""):
    """A new free-tool lead: email Bhargab and add a row to his Google Sheet."""
    src = _source(request)
    mailer.owner_alert(f"New lead ({kind}): {name}", [f"{kind}: {name} · {email} · {phone or 'no phone'}",
                                                       detail, f"Came from: {src or 'unknown'}"])
    sheet.append(f"Lead: {kind}", name, email, phone, detail, "Free", src)


def _name_from_email(email):
    """A friendly first name when people skip the name box: "rahul.sharma@x.com" -> "Rahul"."""
    first = re.split(r"[._\-+0-9]", email.split("@")[0])[0]
    return first.capitalize() if len(first) >= 2 else "there"


@app.get("/free/playbook", response_class=HTMLResponse)
def playbook(request: Request, t: str = "", sent: str = ""):
    reader = auth.read_cookie(t) if t else None
    if reader or not config.PLAYBOOK_GATE:
        # Open by default: people from a LinkedIn DM read it straight away; emailing a copy is optional.
        return page(request, "playbook.html", reader=reader, sent=bool(sent), error=None, form={})
    return page(request, "playbook_gate.html", error=None, form={})


@app.post("/free/playbook", response_class=HTMLResponse)
async def playbook_signup(request: Request):
    f = await request.form()
    form = {k: (f.get(k) or "").strip()[:200] for k in ("name", "email", "phone", "age_band")}
    if not _valid_email(form["email"]) or (config.PLAYBOOK_GATE and len(form["name"]) < 2):
        error = "Please enter a valid email." if not config.PLAYBOOK_GATE else "Please enter your name and a valid email."
        tpl = "playbook_gate.html" if config.PLAYBOOK_GATE else "playbook.html"
        return page(request, tpl, reader=None, sent=False, error=error, form=form)
    form["name"] = form["name"] or _name_from_email(form["email"])
    if not db.lead_for("playbook", form["email"]):
        db.add_enquiry("playbook", form["name"], form["email"], form["phone"], "", f"Age: {form['age_band'] or 'not given'}")
        lead_alert(request, "35+ playbook", form["name"], form["email"], form["phone"])
    token = auth.make_cookie(form["email"], form["name"])
    link = f"{config.SITE_URL}/free/playbook?t={urllib.parse.quote(token)}"
    mailer.send(form["email"], f"Your 35+ Career Comeback Playbook - {config.SITE_NAME}",
                f"<p>Hi {html.escape(form['name'])},</p><p>Here's your playbook: <a href=\"{link}\">{link}</a></p>"
                f"<p>Bhargab</p>")
    return RedirectResponse(f"/free/playbook?t={urllib.parse.quote(token)}&sent=1", status_code=303)


@app.post("/free/marketing-scorecard")
async def scorecard_signup(request: Request):
    """Optional 'email me my score': records the lead and emails them their score and fixes."""
    f = await request.form()
    form = {k: (f.get(k) or "").strip()[:300] for k in ("name", "email", "phone", "company", "score")}
    fixes = [x.strip()[:300] for x in (f.get("fixes") or "").split("\n") if x.strip()][:10]
    if not _valid_email(form["email"]):
        return JSONResponse({"ok": False, "error": "Please enter a valid email."}, status_code=400)
    form["name"] = form["name"] if len(form["name"]) >= 2 else _name_from_email(form["email"])
    score = re.sub(r"\D", "", form["score"])[:3] or "?"
    detail = f"Score {score}/100" + (f" · {form['company']}" if form["company"] else "")
    if not db.lead_for("scorecard", form["email"]):
        db.add_enquiry("scorecard", form["name"], form["email"], form["phone"], form["company"], detail)
        lead_alert(request, "Marketing scorecard", form["name"], form["email"], form["phone"], detail)
    items = "".join(f"<li>{html.escape(x)}</li>" for x in fixes) or "<li>No gaps found. Keep doing what works.</li>"
    mailer.send(form["email"], f"Your marketing scorecard: {score}/100 - {config.OWNER_NAME}",
                f"<p>Hi {html.escape(form['name'])},</p><p>Your startup marketing score: <strong>{score}/100</strong>.</p>"
                f"<p>Fix these first:</p><ul>{items}</ul>"
                f"<p>Want help? Book a free 30-minute call: <a href=\"{config.SITE_URL}/#contact\">{config.SITE_URL}/#contact</a></p>"
                f"<p>{config.OWNER_NAME}</p>")
    return JSONResponse({"ok": True})


# ------------------------------------------------------------------ The Hidden Gem Test (free quiz, bhargabdas.in/quiz)

def _first_name(name):
    return (name or "").strip().split(" ")[0][:30]


def _quiz_result(kind, value, vis):
    return {"key": kind, "value": value, "visibility": vis, **quiz.TYPES[kind]}


@app.get("/free/hidden-gem", response_class=HTMLResponse)
def hidden_gem(request: Request, about: str = "", ref: str = ""):
    """The quiz. With ?about=<token> a friend answers the same statements about the person who shared the link.
    ?ref=<token> marks a visitor who came from someone's colleague link and is now taking the quiz themselves."""
    subject = db.quiz_take(about) if about else None
    if subject and not BOT_UA.search(request.headers.get("user-agent", "")) \
            and f"o{about}" not in request.cookies.get("rs_qopen", ""):
        db.quiz_link_opened(about)
        _quiz_event("Quiz: colleague opened link", subject, f"Opened {subject['link_opens'] + 1}x so far")
        resp = page(request, "quiz.html", subject=subject, subject_name=_first_name(subject["name"]),
                    questions=quiz.QUESTIONS, choices=quiz.CHOICES, types=quiz.TYPES, og_type=None, ref="")
        resp.set_cookie("rs_qopen", (request.cookies.get("rs_qopen", "") + f"o{about}")[-400:],
                        max_age=60 * 60 * 24 * 90, samesite="lax")
        return resp
    return page(request, "quiz.html", subject=subject, subject_name=_first_name(subject["name"]) if subject else "",
                questions=quiz.QUESTIONS, choices=quiz.CHOICES, types=quiz.TYPES, og_type=None,
                ref=ref if ref and db.quiz_take(ref) else "")


def _quiz_event(event, take, detail):
    """A Google Sheet row about one quiz taker's colleague link. Never includes anyone's answers."""
    who = take["name"] or "Anonymous quiz taker"
    sheet.append(event, who, take["email"], "", f"{detail} · taker #{take['token'][:6]}", "Free", take["source"],
                 f"{config.SITE_URL}/free/hidden-gem/me/{take['token']}")


@app.post("/free/hidden-gem/shared/{token}")
async def hidden_gem_shared_link(request: Request, token: str):
    """The quiz taker tapped Copy link or Send on WhatsApp for their colleague link."""
    take = db.quiz_take(token)
    method = "whatsapp" if (await request.json()).get("method") == "whatsapp" else "copy"
    if take:
        n = db.quiz_shared(token, method)
        if n == 1:  # one row per method, so repeated taps don't flood the sheet
            _quiz_event("Quiz: link shared", take, "via WhatsApp" if method == "whatsapp" else "copied link")
    return JSONResponse({"ok": True})


@app.post("/free/hidden-gem/take")
async def hidden_gem_take(request: Request):
    data = await request.json()
    answers, name = data.get("answers"), (data.get("name") or "").strip()[:60]
    if not quiz.valid(answers):
        return JSONResponse({"ok": False, "error": "Please answer all 12 questions."}, status_code=400)
    value, vis, kind = quiz.score(answers)
    referrer = db.quiz_take((data.get("ref") or "")[:40]) if data.get("ref") else None
    token = db.add_quiz_take(name, answers, kind, value, vis, "colleague link" if referrer else _source(request),
                             referrer["token"] if referrer else "")
    if referrer:
        _quiz_event("Quiz: referred visitor took quiz", referrer,
                    f"{name or 'Someone'} took the quiz after answering about {_first_name(referrer['name']) or 'this person'}, "
                    f"got {quiz.TYPES[kind]['name']}")
    return JSONResponse({"ok": True, "token": token, "result": _quiz_result(kind, value, vis),
                         "friend_link": f"{config.SITE_URL}/free/hidden-gem?about={token}",
                         "my_link": f"{config.SITE_URL}/free/hidden-gem/me/{token}",
                         "share_link": f"{config.SITE_URL}/free/hidden-gem/r/{kind}"})


@app.post("/free/hidden-gem/friend/{token}")
async def hidden_gem_friend(request: Request, token: str):
    take = db.quiz_take(token)
    data = await request.json()
    answers, friend = data.get("answers"), (data.get("name") or "").strip()[:60]
    if not take or not quiz.valid(answers):
        return JSONResponse({"ok": False, "error": "Please answer all 12 questions."}, status_code=400)
    count = db.add_quiz_friend(token, friend, answers)
    value, vis, kind = quiz.score(answers)
    if take["email"]:
        link = f"{config.SITE_URL}/free/hidden-gem/me/{token}"
        mailer.send(take["email"], f"{friend or 'A friend'} just answered your Hidden Gem Test",
                    f"<p>Hi {html.escape(_first_name(take['name']) or 'there')},</p>"
                    f"<p>{html.escape(friend or 'Someone')} answered 12 questions about you. That's {count} so far.</p>"
                    f"<p>See where you and they agree, and your blind spots: <a href=\"{link}\">{link}</a></p>"
                    f"<p>{config.OWNER_NAME}</p>")
    _quiz_event("Quiz: colleague answered", take, f"{friend or 'Anonymous colleague'} (answer #{count})")
    return JSONResponse({"ok": True, "result": _quiz_result(kind, value, vis)})


@app.post("/free/hidden-gem/email/{token}")
async def hidden_gem_email(request: Request, token: str):
    """Optional, after the result is shown: email me my report and tell me when friends answer. This is the lead."""
    take = db.quiz_take(token)
    f = await request.form()
    email, name, phone = (f.get("email") or "").strip()[:200], (f.get("name") or "").strip()[:60], (f.get("phone") or "").strip()[:30]
    if not take or not _valid_email(email):
        return JSONResponse({"ok": False, "error": "Please enter a valid email."}, status_code=400)
    name = name or take["name"] or _name_from_email(email)
    db.set_quiz_contact(token, name, email)
    t = quiz.TYPES[take["result"]]
    detail = f"{t['name']} · Value {take['value_pct']}% · Visibility {take['vis_pct']}%"
    if not db.lead_for("quiz", email):
        db.add_enquiry("quiz", name, email, phone, "", detail)
        lead_alert(request, "Hidden Gem quiz", name, email, phone, detail)
    link = f"{config.SITE_URL}/free/hidden-gem/me/{token}"
    steps = "".join(f"<li>{html.escape(x)}</li>" for x in t["next"])
    mailer.send(email, f"You're {t['name']} {t['emoji']} - your Hidden Gem Test result",
                f"<p>Hi {html.escape(_first_name(name))},</p><p><strong>{t['emoji']} {t['name']}</strong>: {html.escape(t['tag'])}</p>"
                f"<p>Value: {take['value_pct']}% · Visibility: {take['vis_pct']}%</p><p>{html.escape(t['about'])}</p>"
                f"<p>Do this next:</p><ul>{steps}</ul>"
                f"<p>Your private results page: "
                f"<a href=\"{link}\">{link}</a></p><p>{config.OWNER_NAME}</p>")
    return JSONResponse({"ok": True})


@app.get("/free/hidden-gem/me/{token}", response_class=HTMLResponse)
def hidden_gem_me(request: Request, token: str):
    take = db.quiz_take(token)
    if not take:
        return RedirectResponse("/free/hidden-gem", status_code=302)
    friends = db.quiz_friends(token)
    johari = quiz.compare(take["answers"], [f["answers"] for f in friends]) if friends else None
    if friends:
        fv = round(sum(quiz.score(f["answers"])[0] for f in friends) / len(friends))
        fs = round(sum(quiz.score(f["answers"])[1] for f in friends) / len(friends))
    else:
        fv = fs = None
    return page(request, "quiz_me.html", take=take, result=_quiz_result(take["result"], take["value_pct"], take["vis_pct"]),
                friends=friends, johari=johari, friend_value=fv, friend_vis=fs, types=quiz.TYPES,
                friend_link=f"{config.SITE_URL}/free/hidden-gem?about={token}")


@app.get("/free/hidden-gem/r/{kind}", response_class=HTMLResponse)
def hidden_gem_shared(request: Request, kind: str):
    """What people see when someone shares their result: that type's card and image, and a button to take the test."""
    if kind not in quiz.TYPES:
        return RedirectResponse("/free/hidden-gem", status_code=302)
    return page(request, "quiz_type.html", t=quiz.TYPES[kind], kind=kind, types=quiz.TYPES, og_type=kind)


@app.get("/free/resume-check", response_class=HTMLResponse)
def resume_check_form(request: Request, t: str = ""):
    reader = auth.read_cookie(t) if t else None
    lead = db.lead_for("resume-check", reader["email"]) if reader else None
    if lead and lead["details"].startswith("{"):
        return page(request, "resume_check.html", result=json.loads(lead["details"]), person=lead["name"])
    return page(request, "resume_check.html", result=None, error=None, form={})


@app.post("/free/resume-check", response_class=HTMLResponse)
async def resume_check_submit(request: Request):
    f = await request.form()
    form = {k: (f.get(k) or "").strip()[:200] if isinstance(f.get(k), str) else "" for k in ("name", "email", "phone", "target_role", "consent")}

    def fail(msg):
        return page(request, "resume_check.html", result=None, error=msg, form=form)

    if not _valid_email(form["email"]):
        return fail("Please enter a valid email, so we can send you your results.")
    form["name"] = form["name"] if len(form["name"]) >= 2 else _name_from_email(form["email"])
    # Tapping the button is the consent: the notice right above it says the resume is read once and not stored.
    token = urllib.parse.quote(auth.make_cookie(form["email"], form["name"]))
    if db.lead_for("resume-check", form["email"]):
        return RedirectResponse(f"/free/resume-check?t={token}", status_code=303)  # one free check per email
    if db.leads_today("resume-check") >= config.FREE_CHECKS_PER_DAY:
        return fail("Today's free checks are all used up. Please come back tomorrow, or get your full resume rewritten now.")
    upload = f.get("resume")
    if not getattr(upload, "filename", ""):
        return fail("Please upload your resume.")
    saved, error = await read_uploads([upload])
    if error:
        return fail(error)
    ext, data = saved[0]
    tmp = Path(tempfile.mkdtemp()) / f"resume{ext}"
    tmp.write_bytes(data)
    try:
        if config.AI_MODE == "mock":
            result = ai.mock_resume_check()
        else:
            result = await run_in_threadpool(ai.resume_check, tmp, form["target_role"])
    except Exception:
        log.exception("Free resume check failed")
        return fail("Sorry, we couldn't read that file. Please try a PDF or Word version.")
    finally:
        shutil.rmtree(tmp.parent, ignore_errors=True)  # the free check keeps no copy of the resume
    db.add_enquiry("resume-check", form["name"], form["email"], form["phone"], form["target_role"], result.model_dump_json())
    lead_alert(request, "Resume check", form["name"], form["email"], form["phone"],
               f"Score {result.score}/100" + (f", aiming for {form['target_role']}" if form["target_role"] else ""))
    link = f"{config.SITE_URL}/free/resume-check?t={token}"
    mailer.send(form["email"], f"Your free resume check: {result.score}/100 - {config.SITE_NAME}",
                f"<p>Hi {html.escape(form['name'])},</p><p>Your resume scored {result.score}/100. "
                f"See your full results and fixes here: <a href=\"{link}\">{link}</a></p><p>Bhargab</p>")
    return RedirectResponse(f"/free/resume-check?t={token}", status_code=303)


@app.post("/enquiry", response_class=HTMLResponse)
async def enquiry(request: Request):
    """College, bootcamp and company enquiries for bulk plans. No payment; Bhargab follows up."""
    f = await request.form()
    g = lambda k: (f.get(k) or "").strip()[:2000]  # noqa: E731
    form = {k: g(k) for k in ("name", "email", "phone", "org", "role", "students", "details")}
    error = None
    if len(form["name"]) < 2 or len(form["org"]) < 2:
        error = "Please enter your name and your institution."
    elif not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", form["email"]):
        error = "Please enter a valid email address."
    elif len(re.sub(r"\D", "", form["phone"])) < 10:
        error = "Please enter a valid phone number."
    if error:
        return page(request, "colleges.html", error=error, form=form)
    details = f"Role: {form['role']}\nStudents per year: {form['students']}\n{form['details']}"
    db.add_enquiry("college", form["name"], form["email"], form["phone"], form["org"], details)
    mailer.owner_alert(f"College enquiry: {form['org']}",
                       [f"{form['name']} ({form['role']}) · {form['email']} · {form['phone']}", form["org"],
                        f"Students per year: {form['students']}", form["details"]])
    sheet.append("Lead: college enquiry", form["name"], form["email"], form["phone"], form["org"], "", _source(request))
    return page(request, "colleges.html", sent=True, form={})


def is_owner(request: Request):
    """True when the browser sends the admin password (it does after signing in at /admin)."""
    auth = request.headers.get("authorization", "")
    if not config.ADMIN_PASSWORD or not auth.lower().startswith("basic "):
        return False
    try:
        password = base64.b64decode(auth[6:]).decode().partition(":")[2]
    except Exception:
        return False
    return secrets.compare_digest(password, config.ADMIN_PASSWORD)


def checkout_open(request: Request):
    """Real payments for everyone in production; sandbox (test) checkout only for the owner."""
    if not payments.enabled() or config.AI_MODE != "live":
        return False
    return payments.mode() == "production" or is_owner(request)


@app.get("/order/{token}", response_class=HTMLResponse)
def order_page(request: Request, token: str):
    order = load_order(token)
    status = order["status"]
    product = product_of(order)
    if status == "awaiting_payment":
        return page(request, "pay.html", order=order, cashfree=checkout_open(request), cf_mode=payments.mode(),
                    payment_failed=request.query_params.get("payment") == "failed",
                    dev_skip=config.DEV_SKIP_PAYMENT, file_count=len(json.loads(order["files_json"])),
                    product=product, extra=extra_of(order), free_trial=free_trial_state(request, order))
    if status in ("paid", "generating"):
        return page(request, "progress.html", order=order)
    if product["service"]:
        return page(request, "booked.html", order=order, product=product, extra=extra_of(order))
    if status == "failed" and not (order["resume_json"] or order["linkedin_json"] or order["pack_json"]):
        return page(request, "failed.html", order=order)
    if not order["resume_json"]:
        if order["linkedin_json"]:
            return RedirectResponse(f"/order/{token}/linkedin", status_code=303)
        if order["pack_json"]:
            return RedirectResponse(f"/order/{token}/pack", status_code=303)
        return page(request, "failed.html", order=order, expired=True)
    resume = Resume.model_validate_json(order["resume_json"])
    notes = json.loads(order["notes_json"] or "{}")
    previews = sorted(order_dir(order["id"]).glob("preview-*.png"))
    cover = json.loads(order["cover_json"]) if order["cover_json"] else None
    return page(request, "review.html", order=order, resume=resume, notes=notes, cover=cover,
                pages=len(previews),
                can_edit=editable(order),
                regen_left=max(0, config.MAX_REGENERATIONS - order["regenerations"]),
                version=int(time.time()), last_failed=status == "failed",
                product=product, has_linkedin=bool(order["linkedin_json"]), addons=addons_for(order))


def addons_for(order):
    """Packs this customer can add without uploading again (only ones the order doesn't already include)."""
    if not order["paid_at"] or not order["files_json"] or order["files_json"] == "[]":
        return []
    own = product_of(order)
    return [(k, config.PRODUCTS[k]) for k in config.ADDONS
            if not (k == "linkedin" and own["linkedin"]) and own["pack"] != k]


@app.get("/order/{token}/pack", response_class=HTMLResponse)
def pack_page(request: Request, token: str):
    order = load_order(token)
    if not order["pack_json"] or order["status"] in ("awaiting_payment", "paid", "generating"):
        return RedirectResponse(f"/order/{token}", status_code=303)
    return page(request, "pack.html", order=order, pack=json.loads(order["pack_json"]), product=product_of(order),
                can_edit=editable(order), regen_left=max(0, config.MAX_REGENERATIONS - order["regenerations"]),
                last_failed=order["status"] == "failed", addons=addons_for(order))


@app.get("/order/{token}/linkedin", response_class=HTMLResponse)
def linkedin_page(request: Request, token: str):
    order = load_order(token)
    if not order["linkedin_json"] or order["status"] in ("awaiting_payment", "paid", "generating"):
        return RedirectResponse(f"/order/{token}", status_code=303)
    from .schemas import LinkedInProfile
    li = LinkedInProfile.model_validate_json(order["linkedin_json"])
    return page(request, "linkedin.html", order=order, li=li, product=product_of(order),
                can_edit=editable(order), regen_left=max(0, config.MAX_REGENERATIONS - order["regenerations"]),
                last_failed=order["status"] == "failed", addons=addons_for(order))


@app.post("/order/{token}/new-version")
def new_version(token: str, job_description: str = Form(...)):
    """A paid follow-up: same customer and fact bank, a new job description, a new resume and cover letter."""
    if len(job_description.strip()) < 150:
        raise HTTPException(400, "Please paste the full job description")
    return _child_order(load_order(token), "version", job_description.strip())


@app.post("/order/{token}/addon")
def addon(token: str, product: str = Form(...), offer_details: str = Form("")):
    """Adds a pack (interview prep, outreach, ...) built from the same resumes and target job."""
    parent = load_order(token)
    if product not in dict(addons_for(parent)):
        raise HTTPException(400, "This add-on isn't available for this order")
    extra = {"offer_details": offer_details.strip()[:3000]} if product == "salary" else {}
    return _child_order(parent, product, parent["job_description"], extra)


def _child_order(parent, product, job_description, extra=None):
    """Same customer and fact bank as a paid order; nothing to upload again."""
    if not parent["paid_at"] or parent["files_json"] in (None, "", "[]"):
        raise HTTPException(400, "This order can't be used for that")
    child = db.create_order(parent["customer_name"], parent["email"], parent["phone"], job_description,
                            [], config.PRODUCTS[product]["price"] * 100)
    src, dst = order_dir(parent["id"]) / "uploads", order_dir(child["id"]) / "uploads"
    if src.exists():
        shutil.copytree(src, dst)
    db.update(child["id"], files_json=parent["files_json"], profile_json=parent["profile_json"],
              template=parent["template"], target_role=parent["target_role"], user_email=parent["user_email"],
              product=product, parent_id=parent["id"], extra_json=json.dumps(extra or {}))
    return RedirectResponse(f"/order/{child['token']}", status_code=303)


@app.get("/order/{token}/status")
def order_status(token: str):
    order = load_order(token)
    return {"status": order["status"], "progress": order["progress"]}


@app.post("/order/{token}/checkout")
def checkout(token: str, request: Request):
    order = load_order(token)
    if order["status"] != "awaiting_payment":
        return JSONResponse({"paid": True})
    if not checkout_open(request):
        # Never take money while the AI is not connected, and keep test checkout to the owner.
        raise HTTPException(400, "Payments are not configured")
    cf_order_id, session_id = payments.session_for(order)
    db.update(order["id"], rzp_order_id=cf_order_id)
    return {"payment_session_id": session_id, "mode": payments.mode()}


def _confirm_payment(order, background):
    """Checks with Cashfree and starts generation once. Returns True if the order is paid."""
    if order["status"] != "awaiting_payment":
        return True
    payment_id = payments.confirmed_payment(order)
    if not payment_id:
        return False
    if db.mark_paid(order["id"], payment_id):
        start_generation(background, order["id"])
    return True


@app.get("/order/{token}/payment-return")
def payment_return(token: str, background: BackgroundTasks):
    order = load_order(token)
    try:
        paid = _confirm_payment(order, background)
    except Exception:
        log.exception("Payment check failed for %s", order["id"])
        paid = False
    return RedirectResponse(f"/order/{token}" + ("" if paid else "?payment=failed"), status_code=303)


_free_lock = threading.Lock()


@app.post("/order/{token}/free")
def free_trial(token: str, request: Request, background: BackgroundTasks):
    """Each person's first resume + cover letter is free. Later ones are paid as usual."""
    with _free_lock:  # so two tabs can't both claim the free resume
        order = load_order(token)
        state = free_trial_state(request, order)
        if state != "eligible":
            return RedirectResponse(f"/order/{token}" + (f"?free={state}" if state else ""), status_code=303)
        # A free resume gets no AI rewrites; editing and design changes still work.
        db.update(order["id"], amount_paise=0, regenerations=config.MAX_REGENERATIONS,
                  user_email=order["user_email"] or current_user_email(request),
                  device_id=device_id(request) or order["device_id"])
        if db.mark_paid(order["id"], db.FREE_PREFIX + secrets.token_hex(4)):
            start_generation(background, order["id"])
    response = RedirectResponse(f"/order/{token}", status_code=303)
    device = device_id(request) or order["device_id"]
    return remember_device(response, device) if device else response


@app.post("/order/{token}/dev-pay")
def dev_pay(token: str, background: BackgroundTasks):
    if not config.DEV_SKIP_PAYMENT:
        raise HTTPException(404)
    order = load_order(token)
    if db.mark_paid(order["id"], "dev_" + secrets.token_hex(4)):
        start_generation(background, order["id"])
    return RedirectResponse(f"/order/{token}", status_code=303)


@app.post("/order/{token}/owner-pay")
def owner_pay(token: str, background: BackgroundTasks, creds: HTTPBasicCredentials = Depends(HTTPBasic())):
    """Lets the site owner run an order without payment (tests, or clients who paid directly)."""
    admin_auth(creds)
    order = load_order(token)
    if db.mark_paid(order["id"], "owner_" + secrets.token_hex(4)):
        start_generation(background, order["id"])
    return RedirectResponse(f"/order/{token}", status_code=303)


@app.post("/webhooks/cashfree")
async def cashfree_webhook(request: Request, background: BackgroundTasks):
    raw = await request.body()
    if not payments.verify_webhook(raw, request.headers.get("x-webhook-timestamp", ""),
                                   request.headers.get("x-webhook-signature", "")):
        raise HTTPException(400, "Bad signature")
    event = json.loads(raw)
    cf_order_id = ((event.get("data") or {}).get("order") or {}).get("order_id")
    order = db.get_by_rzp_order(cf_order_id) if cf_order_id else None
    if order:
        # Confirm with Cashfree's API rather than trusting the payload.
        _confirm_payment(order, background)
    return {"ok": True}


@app.post("/order/{token}/retry")
def retry(token: str, background: BackgroundTasks):
    order = load_order(token)
    if order["status"] == "failed":
        start_generation(background, order["id"])
    return RedirectResponse(f"/order/{token}", status_code=303)


def _lines(text):
    return [ln.strip(" \t-•▪*") for ln in (text or "").splitlines() if ln.strip(" \t-•▪*")]


@app.post("/order/{token}/save")
async def save(token: str, request: Request):
    order = load_order(token)
    if order["status"] not in ("ready", "failed") or not order["resume_json"] or not editable(order):
        raise HTTPException(400, "This resume can no longer be edited")
    f = await request.form()
    g = lambda k: (f.get(k) or "").strip()  # noqa: E731

    jobs, edus = [], []
    i = 0
    while f"job-{i}-company" in f:
        if g(f"job-{i}-company") and not g(f"job-{i}-delete"):
            jobs.append({
                "company": g(f"job-{i}-company"), "location": g(f"job-{i}-location"),
                "title": g(f"job-{i}-title"), "dates": g(f"job-{i}-dates"),
                "context": g(f"job-{i}-context"), "bullets": _lines(f.get(f"job-{i}-bullets")),
            })
        i += 1
    i = 0
    while f"edu-{i}-degree" in f:
        if g(f"edu-{i}-degree") and not g(f"edu-{i}-delete"):
            edus.append({
                "degree": g(f"edu-{i}-degree"), "institution": g(f"edu-{i}-institution"),
                "dates": g(f"edu-{i}-dates"), "grade": g(f"edu-{i}-grade"),
            })
        i += 1

    resume = Resume.model_validate({
        "header": {k: g(f"h-{k}") for k in ("name", "headline", "email", "phone", "linkedin", "location")},
        "summary": g("summary"),
        "competencies": _lines(f.get("competencies")),
        "experience": jobs,
        "education": edus,
        "certifications": _lines(f.get("certifications")),
        "achievements": _lines(f.get("achievements")),
    })
    if order["cover_json"] and "cover-body" in f:
        paragraphs = [x.strip() for x in re.split(r"\n\s*\n", f.get("cover-body") or "") if x.strip()]
        if paragraphs:
            order["cover_json"] = json.dumps({"greeting": g("cover-greeting") or "Dear Hiring Manager,",
                                              "paragraphs": paragraphs, "closing": g("cover-closing") or "Sincerely,"})
            db.update(order["id"], cover_json=order["cover_json"])
    render_files(order, resume)
    db.update(order["id"], resume_json=resume.model_dump_json(), status="ready")
    return RedirectResponse(f"/order/{token}?saved=1", status_code=303)


@app.post("/order/{token}/template")
def change_template(token: str, template: str = Form(...)):
    """Re-renders the same content in another design; no AI call, so it doesn't use a regeneration."""
    order = load_order(token)
    if not editable(order) or not order["resume_json"] or template not in render.TEMPLATES:
        raise HTTPException(400, "Cannot change the design now")
    db.update(order["id"], template=template)
    order["template"] = template
    render_files(order, Resume.model_validate_json(order["resume_json"]))
    return RedirectResponse(f"/order/{token}?saved=1", status_code=303)


@app.post("/order/{token}/regenerate")
def regenerate(token: str, background: BackgroundTasks, instructions: str = Form(""), part: str = Form("resume")):
    order = load_order(token)
    if not editable(order) or order["regenerations"] >= config.MAX_REGENERATIONS:
        raise HTTPException(400, "No regenerations left for this order")
    if order["status"] not in ("ready", "failed"):
        return RedirectResponse(f"/order/{token}", status_code=303)
    db.update(order["id"], regenerations=order["regenerations"] + 1)
    part = part if part in ("linkedin", "pack") else "resume"
    start_generation(background, order["id"], instructions.strip()[:1000], part)
    return RedirectResponse(f"/order/{token}" + ("" if part == "resume" else "/" + part), status_code=303)


def _track_download(order, kind, inline):
    """Logs every download; the order's first one also emails Bhargab who downloaded what."""
    if inline:
        return  # a preview in the browser, not a download
    try:
        if db.add_download(order["id"], kind):
            threading.Thread(target=owner_alert, args=(order, f"Downloaded ({kind})"), daemon=True).start()
    except Exception:
        log.exception("Could not record download")


@app.get("/order/{token}/download/{kind}")
def download(token: str, kind: str, inline: int = 0):
    order = load_order(token)
    _track_download(order, kind, inline)
    docx_path, pdf_path = output_paths(order)
    cover_docx, cover_pdf = cover_paths(order)
    if kind == "pack-docx" and order["pack_json"]:
        pack = json.loads(order["pack_json"])
        safe = re.sub(r"[^A-Za-z0-9]+", "_", f"{order['customer_name']} {product_of(order)['label']}").strip("_")
        out = order_dir(order["id"]) / f"{safe}.docx"
        render.build_pack(pack, out, order["customer_name"])
        return FileResponse(out, filename=out.name, headers={"Cache-Control": "no-store"},
                            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    path = {"docx": docx_path, "pdf": pdf_path, "cover-docx": cover_docx, "cover-pdf": cover_pdf}.get(kind)
    if not path or not path.exists():
        raise HTTPException(404, "File not found")
    is_pdf = kind.endswith("pdf")
    media = "application/pdf" if is_pdf else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    disposition = "inline" if inline and is_pdf else "attachment"
    return FileResponse(path, media_type=media, filename=path.name, content_disposition_type=disposition,
                        headers={"Cache-Control": "no-store"})


@app.get("/order/{token}/preview/{n}.png")
def preview(token: str, n: int):
    order = load_order(token)
    pages = sorted(order_dir(order["id"]).glob("preview-*.png"))
    if not 1 <= n <= len(pages):
        raise HTTPException(404)
    return FileResponse(pages[n - 1], media_type="image/png", headers={"Cache-Control": "no-store"})


# ------------------------------------------------------------------ admin

security = HTTPBasic()


def admin_auth(creds: HTTPBasicCredentials = Depends(security)):
    if not config.ADMIN_PASSWORD or not secrets.compare_digest(creds.password, config.ADMIN_PASSWORD):
        raise HTTPException(401, headers={"WWW-Authenticate": "Basic"})


@app.get("/admin", response_class=HTMLResponse, dependencies=[Depends(admin_auth)])
def admin(request: Request):
    orders = db.recent()
    for o in orders:
        o["label"] = product_of(o)["label"]
        o["extra"] = json.loads(o["extra_json"] or "{}")
    leads = db.enquiries(500)
    for e in leads:
        e["score"] = json.loads(e["details"]).get("score") if e["details"].startswith("{") else None
    visits, lead_counts = db.visit_summary(30)
    quiz_stats = db.quiz_stats(30)
    quiz_rows = db.quiz_tracking(200)
    counts = db.download_counts()
    for o in orders:
        o["downloads"], o["last_download"] = counts.get(o["id"], (0, ""))
        o["free"] = (o["rzp_payment_id"] or "").startswith(db.FREE_PREFIX)
    return page(request, "admin.html", orders=orders, enquiries=leads, visits=visits, lead_counts=lead_counts, quiz_stats=quiz_stats, quiz_types=quiz.TYPES, quiz_rows=quiz_rows,
                downloads=db.recent_downloads(100), emails=db.recent_emails(30), email_problem=mailer.status(),
                owner_email=", ".join(mailer.owner_addresses()), sent=request.query_params.get("sent"))


@app.post("/admin/test-email", dependencies=[Depends(admin_auth)])
def admin_test_email():
    ok = mailer.send(mailer.owner_addresses() or [config.CONTACT_EMAIL], f"Test email from {config.SITE_NAME}",
                     "<p>Emails from your site are working. You'll get an alert like this for every new resume and first download.</p>")
    return RedirectResponse(f"/admin?sent={'ok' if ok else 'failed'}", status_code=303)


@app.get("/admin/leads.csv", dependencies=[Depends(admin_auth)])
def leads_csv():
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["received_utc", "type", "name", "email", "phone", "institution_or_target", "details"])
    for e in db.enquiries(100000):
        details = f"score {json.loads(e['details']).get('score')}" if e["details"].startswith("{") else e["details"]
        w.writerow([e["created_at"], e["kind"], e["name"], e["email"], e["phone"], e["org"], details])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=leads.csv"})
