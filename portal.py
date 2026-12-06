"""
Customer portal for BP Shop
===========================
Served by the same process as the Mockup Catalog connector, under /portal.

Customers sign in with a one-time email link (sent from Gmail), then can:
  * see their quotes, orders and approval sheets
  * approve artwork or ask for changes
  * change quantities on a quote (the shop confirms)
  * pay a deposit or the balance by card through Stripe Checkout

The shop side (BP Shop in Claude) talks to the portal through two connector tools:
  * portal_publish  - send or update one order, with its approval sheets
  * portal_updates  - collect approvals, change requests, quantity changes and payments

Environment:
  DATABASE_URL        postgres://... (Render Internal Database URL). sqlite:/path also works for local tests.
  STRIPE_SECRET_KEY   sk_test_... or sk_live_...
  GMAIL_ADDRESS       bpprintingmo@gmail.com
  GMAIL_APP_PASSWORD  16-character Google app password
  PORTAL_URL          optional, e.g. https://portal.bpprintingmo.com (otherwise taken from the request)
  CONNECTOR_SECRET    already set; also used to sign portal forms
"""
import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import smtplib
import ssl
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage

E = lambda s: html.escape(str(s if s is not None else ""), quote=True)


def _env(n, d=""):
    return os.environ.get(n, d).strip()


DB_URL = _env("DATABASE_URL")
STRIPE_KEY = _env("STRIPE_SECRET_KEY")
GMAIL = _env("GMAIL_ADDRESS")
GMAIL_PW = _env("GMAIL_APP_PASSWORD").replace(" ", "")
PORTAL_URL = _env("PORTAL_URL").rstrip("/")
SECRET = (_env("CONNECTOR_SECRET") or "dev-secret").encode()
SESSION_DAYS = 30
LOGIN_MINUTES = 30
SZO = ["XXS", "XS", "S", "M", "L", "XL", "2XL", "3XL", "4XL", "5XL", "6XL"]


class PortalError(Exception):
    pass


def configured():
    return {"database": bool(DB_URL), "stripe": bool(STRIPE_KEY), "email": bool(GMAIL and GMAIL_PW),
            "stripe_mode": "live" if STRIPE_KEY.startswith(("sk_live", "rk_live")) else "test" if STRIPE_KEY else None}


# ------------------------------------------------------------------ database (Postgres, or sqlite for tests)
_SQLITE = DB_URL.startswith("sqlite:")
_lock = threading.Lock()
_ready = False


def _connect():
    if not DB_URL:
        raise PortalError("The portal database is not set up (DATABASE_URL).")
    if _SQLITE:
        import sqlite3
        c = sqlite3.connect(DB_URL[len("sqlite:"):], timeout=10, check_same_thread=False)
        c.isolation_level = None
        return c
    import psycopg  # installed in the Docker image
    return psycopg.connect(DB_URL, autocommit=True, connect_timeout=10)


def q(sql, params=(), one=False):
    """Run one statement. Use ? for parameters. Returns rows (list of tuples), one row, or None."""
    _init()
    if not _SQLITE:
        sql = sql.replace("?", "%s")
    c = _connect()
    try:
        cur = c.cursor()
        cur.execute(sql, params)
        try:
            rows = cur.fetchall()
        except Exception:  # statements without results
            rows = []
        return (rows[0] if rows else None) if one else rows
    finally:
        c.close()


def _init():
    global _ready
    if _ready:
        return
    with _lock:
        if _ready:
            return
        blob = "BLOB" if _SQLITE else "BYTEA"
        stmts = [
            "CREATE TABLE IF NOT EXISTS p_orders (id TEXT PRIMARY KEY, email TEXT NOT NULL, num INTEGER, data TEXT NOT NULL, published BIGINT NOT NULL)",
            "CREATE INDEX IF NOT EXISTS p_orders_email ON p_orders (email)",
            "CREATE TABLE IF NOT EXISTS p_sheets (order_id TEXT NOT NULL, idx INTEGER NOT NULL, mime TEXT NOT NULL, data %s NOT NULL, PRIMARY KEY (order_id, idx))" % blob,
            "CREATE TABLE IF NOT EXISTS p_tokens (token TEXT PRIMARY KEY, email TEXT NOT NULL, kind TEXT NOT NULL, next TEXT, expires BIGINT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS p_events (id BIGINT PRIMARY KEY, order_id TEXT NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL, created BIGINT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS p_checkouts (session_id TEXT PRIMARY KEY, order_id TEXT NOT NULL, amount_cents INTEGER NOT NULL, fee_cents INTEGER NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL, created BIGINT NOT NULL)",
        ]
        c = _connect()
        try:
            cur = c.cursor()
            for s in stmts:
                cur.execute(s)
        finally:
            c.close()
        _ready = True


_last_event = [0]


def _event_id():
    with _lock:
        t = time.time_ns() // 1000
        _last_event[0] = max(t, _last_event[0] + 1)
        return _last_event[0]


def add_event(order_id, kind, data):
    eid = _event_id()
    q("INSERT INTO p_events (id, order_id, kind, data, created) VALUES (?,?,?,?,?)",
      (eid, order_id, kind, json.dumps(data), int(time.time())))
    return eid


# ------------------------------------------------------------------ money
def r2(x):
    return round(float(x or 0) + 1e-9, 2)


def szk(s):
    t = str(s).upper().replace("XXXL", "3XL").replace("XXL", "2XL")
    return SZO.index(t) if t in SZO else 50


def calc(d, published, events):
    goods, qty = 0.0, 0
    for l in d.get("lines") or []:
        for z, n in (l.get("sizes") or {}).items():
            n = int(n or 0)
            qty += n
            goods += n * float((l.get("each") or {}).get(z) or 0)
    fees = sum(float(f.get("qty") or 0) * float(f.get("price") or 0) for f in d.get("fees") or [])
    sub = r2(goods + fees)
    disc = r2(sub * float(d.get("discPct") or 0) / 100)
    tax = r2((sub - disc) * float(d.get("taxPct") or 0) / 100)
    total = r2(sub - disc + tax)
    paid = float(d.get("paid") or 0)
    for e in events:
        if e["kind"] == "paid" and e["created"] > published:
            paid += float(e["data"].get("amount") or 0)
    paid = r2(paid)
    return {"qty": qty, "goods": r2(goods), "fees": r2(fees), "sub": sub, "disc": disc, "tax": tax,
            "total": total, "paid": paid, "bal": r2(total - paid)}


def money(x):
    return "${:,.2f}".format(float(x or 0))


# ------------------------------------------------------------------ email
def send_email(to, subject, text, html_body):
    if not (GMAIL and GMAIL_PW):
        raise PortalError("Email is not set up (GMAIL_ADDRESS / GMAIL_APP_PASSWORD).")
    m = EmailMessage()
    m["From"] = GMAIL
    m["To"] = to
    m["Subject"] = subject
    m.set_content(text)
    m.add_alternative(html_body, subtype="html")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=20) as s:
        s.login(GMAIL, GMAIL_PW)
        s.send_message(m)


def send_email_bg(*a):
    def go():
        try:
            send_email(*a)
        except Exception:
            traceback.print_exc(file=sys.stderr)
    threading.Thread(target=go, daemon=True).start()


def email_html(shop, title, body_lines, button_text, link):
    rows = "".join("<p style='margin:0 0 12px'>%s</p>" % E(x) for x in body_lines)
    return ("<div style='font-family:Arial,sans-serif;max-width:520px;margin:auto;color:#1d1e1f'>"
            "<h2 style='margin:0 0 6px'>%s</h2><p style='color:#666;margin:0 0 18px'>%s</p>%s"
            "<p><a href='%s' style='display:inline-block;background:#1f7a3a;color:#fff;padding:12px 20px;border-radius:8px;"
            "text-decoration:none;font-weight:bold'>%s</a></p><p style='color:#888;font-size:12px'>%s</p></div>") % (
        E(shop), E(title), rows, E(link), E(button_text), E(link))


# ------------------------------------------------------------------ stripe
def stripe(method, path, form=None):
    if not STRIPE_KEY:
        raise PortalError("Online payments are not set up yet.")
    data = urllib.parse.urlencode(form or {}).encode() if form is not None else None
    req = urllib.request.Request("https://api.stripe.com/v1" + path, data=data, method=method,
                                 headers={"Authorization": "Bearer " + STRIPE_KEY,
                                          "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error", {}).get("message")
        except Exception:
            msg = None
        raise PortalError("Stripe: %s" % (msg or "HTTP %d" % e.code))
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise PortalError("Could not reach Stripe (%s)." % getattr(e, "reason", e))


def settle_checkout(session_id):
    """Check a Checkout Session with Stripe; record the payment once. Returns True when paid."""
    row = q("SELECT order_id, amount_cents, fee_cents, kind, status FROM p_checkouts WHERE session_id=?", (session_id,), one=True)
    if not row:
        return False
    order_id, amount, fee, kind, status = row
    if status == "paid":
        return True
    s = stripe("GET", "/checkout/sessions/" + urllib.parse.quote(session_id))
    if s.get("payment_status") == "paid":
        cur = q("UPDATE p_checkouts SET status='paid' WHERE session_id=? AND status<>'paid' RETURNING session_id", (session_id,))
        if cur:
            add_event(order_id, "paid", {"amount": r2(amount / 100), "fee": r2(fee / 100), "kind": kind,
                                         "method": "Card (online)", "stripe_session": session_id,
                                         "payment_intent": s.get("payment_intent")})
        return True
    if s.get("status") == "expired":
        q("UPDATE p_checkouts SET status='expired' WHERE session_id=?", (session_id,))
    return False


# ------------------------------------------------------------------ connector tools (called by BP Shop)
def _email_ok(s):
    return bool(re.fullmatch(r"[^@\s]{1,64}@[^@\s]{1,190}\.[A-Za-z]{2,24}", s or ""))


def tool_publish(args, base_url):
    o = args.get("order") or {}
    oid = str(o.get("id") or "").strip()
    email = str((o.get("customer") or {}).get("email") or "").strip().lower()
    if not oid or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", oid):
        raise PortalError("order.id is missing or invalid.")
    if not _email_ok(email):
        raise PortalError("This customer needs a valid email address before sending.")
    o.pop("portal_events", None)
    now = int(time.time())
    data = json.dumps(o)
    if len(data) > 400_000:
        raise PortalError("The order is too large to publish.")
    q("INSERT INTO p_orders (id, email, num, data, published) VALUES (?,?,?,?,?) "
      "ON CONFLICT (id) DO UPDATE SET email=excluded.email, num=excluded.num, data=excluded.data, published=excluded.published",
      (oid, email, int(o.get("num") or 0), data, now))
    sheets = args.get("sheets")
    if isinstance(sheets, list):
        q("DELETE FROM p_sheets WHERE order_id=?", (oid,))
        for i, s in enumerate(sheets[:12]):
            mime = str(s.get("mime") or "image/jpeg")
            if mime not in ("image/jpeg", "image/png"):
                continue
            raw = base64.b64decode(s.get("b64") or "")
            if len(raw) > 4_000_000:
                raise PortalError("Approval sheet %d is too large." % (i + 1))
            q("INSERT INTO p_sheets (order_id, idx, mime, data) VALUES (?,?,?,?)", (oid, i, mime, raw))
    link = base_url + "/portal/o/" + oid
    emailed = False
    if args.get("notify"):
        shop = (o.get("shop") or {}).get("name") or "Your print shop"
        what = "quote" if o.get("status") == "quote" else "order"
        kind = str(args.get("notify_kind") or "review")
        hi = "Hi %s," % (((o.get("customer") or {}).get("name") or "").split(" ")[0] or "there")
        job = (" for " + o["title"]) if o.get("title") else ""
        k = calc(o, now, [])
        if kind == "ready":
            title = "Order #%s is ready for pickup" % o.get("num")
            lines = [hi, "Good news: your order%s is finished and ready for pickup." % job]
            if k["bal"] > 0.004:
                lines.append("The balance due is %s%s." % (money(k["bal"]), ". You can pay online before you come in" if STRIPE_KEY else ""))
            button = "View your order"
        elif kind == "reminder":
            title = "Balance due on order #%s" % o.get("num")
            lines = [hi, "This is a friendly reminder that order #%s%s has a balance of %s." % (o.get("num"), job, money(k["bal"]))]
            if STRIPE_KEY:
                lines.append("You can pay online with the button below.")
            button = "Pay or view your order"
        elif kind == "approval":
            title = "Your proof for #%s is waiting" % o.get("num")
            lines = [hi, "Just checking in: the artwork proof for your %s%s is still waiting for your approval. "
                         "We start once it is approved." % (what, job)]
            button = "Review your proof"
        else:
            title = "%s #%s is ready to review" % (what.capitalize(), o.get("num"))
            lines = [hi, "Your %s%s is ready. You can look over the artwork proofs, approve them or ask for changes%s." % (
                what, job, ", and pay online" if STRIPE_KEY else "")]
            button = "View your %s" % what
        if args.get("message"):
            lines.append(str(args["message"])[:1000])
        send_email(email, "%s: %s" % (shop, title), "\n\n".join(lines + [link]),
                   email_html(shop, title, lines, button, link))
        emailed = True
    return {"published": True, "order_id": oid, "link": link, "emailed": emailed, "customer_email": email}


def tool_updates(args):
    after = int(args.get("after") or 0)
    # settle any checkouts the customer may have closed before returning to the portal
    for (sid,) in q("SELECT session_id FROM p_checkouts WHERE status='open' AND created > ?", (int(time.time()) - 86400 * 2,)):
        try:
            settle_checkout(sid)
        except Exception:
            pass
    rows = q("SELECT id, order_id, kind, data, created FROM p_events WHERE id > ? ORDER BY id LIMIT 200", (after,))
    ev = [{"id": r[0], "order_id": r[1], "kind": r[2], "data": json.loads(r[3]), "created": r[4]} for r in rows]
    return {"events": ev, "last": ev[-1]["id"] if ev else after}


def tool_status():
    out = configured()
    try:
        q("SELECT 1")
        out["database_ok"] = True
        out["orders"] = (q("SELECT COUNT(*) FROM p_orders", one=True) or [0])[0]
    except Exception as e:
        out["database_ok"] = False
        out["database_error"] = str(e)[:200]
    return out


# ------------------------------------------------------------------ sessions
def _sign(v):
    return hmac.new(SECRET, v.encode(), hashlib.sha256).hexdigest()[:32]


def new_token(email, kind, ttl, nxt=None):
    t = secrets.token_urlsafe(32)
    q("INSERT INTO p_tokens (token, email, kind, next, expires) VALUES (?,?,?,?,?)",
      (t, email, kind, nxt, int(time.time()) + ttl))
    return t


def session_email(h):
    ck = h.headers.get("Cookie") or ""
    m = re.search(r"(?:^|;\s*)bp_s=([A-Za-z0-9_-]{20,80})", ck)
    if not m:
        return None, None
    row = q("SELECT email, expires FROM p_tokens WHERE token=? AND kind='session'", (m.group(1),), one=True)
    if not row or row[1] < time.time():
        return None, None
    return row[0], m.group(1)


# ------------------------------------------------------------------ pages
CSS = """
:root{color-scheme:light;--ink:#1d1e1f;--mut:#5b5d60;--line:#d9d4c8;--bg:#f4f1ea;--card:#fff;--acc:#1f7a3a;--warn:#b3541e}
*{box-sizing:border-box;min-width:0}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,-apple-system,Segoe UI,sans-serif}
header{background:#2b2c2d;color:#f4f1ea;padding:14px max(4vw,16px);display:flex;align-items:center;gap:12px}header b{font-size:18px;letter-spacing:.04em;flex:1}
header a{color:#cfe9c6;font-size:14px}
main{max-width:920px;margin:0 auto;padding:20px max(4vw,16px) 60px}h1{font-size:clamp(24px,4vw,32px);line-height:1.1;margin:8px 0 6px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px 18px;margin:14px 0;box-shadow:0 1px 2px rgba(0,0,0,.04)}
.mut{color:var(--mut);font-size:14px}.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.btn{display:inline-block;border:0;border-radius:10px;padding:12px 18px;min-height:44px;font:600 16px system-ui,sans-serif;cursor:pointer;background:#2b2c2d;color:#fff;text-decoration:none}
.btn.go{background:var(--acc)}.btn.ghost{background:#fff;color:var(--ink);border:1px solid var(--line)}
input,textarea{font:16px system-ui,sans-serif;border:1px solid #bdb7a9;border-radius:10px;padding:10px 12px;width:100%;background:#fff;color:var(--ink)}
input:focus-visible,textarea:focus-visible,.btn:focus-visible{outline:3px solid #8fc98f;outline-offset:2px}
.list a{display:grid;grid-template-columns:auto minmax(0,1fr) auto;gap:12px;align-items:center;padding:14px 16px;border-bottom:1px solid var(--line);color:inherit;text-decoration:none}
.list a:last-child{border:0}.num{font-family:ui-monospace,monospace;background:#eef6ea;border-radius:6px;padding:3px 8px}
.pill{font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:.05em;padding:3px 8px;border-radius:999px;background:#ece8dd;white-space:nowrap}
.pill.ok{background:#dff3d8;color:#1f5c2c}.pill.wait{background:#fff1cf;color:#7a5200}.pill.chg{background:#fde3d8;color:#8a2c0c}
.sheets img{width:100%;border:1px solid var(--line);border-radius:10px;margin:8px 0;background:#fff}
table{width:100%;border-collapse:collapse;font-size:15px}th,td{padding:7px 6px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}th:first-child,td:first-child{text-align:left;white-space:normal}
td input{width:70px;text-align:center;padding:6px}.tot div{display:flex;justify-content:space-between;padding:3px 0}.tot .big{font-weight:800;font-size:19px;border-top:1px solid var(--line);margin-top:4px;padding-top:8px}
.note{background:#fff8e6;border:1px solid #f0d58c;border-radius:10px;padding:10px 12px;font-size:15px}.okn{background:#eef8ea;border-color:#b9dfaa}
.scroll{overflow-x:auto}
"""


def page(title, body, shop="", signed_in=False):
    return ("<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>%s</title><style>%s</style></head><body><header><b>%s</b>%s</header><main>%s</main></body></html>") % (
        E(title), CSS, E(shop or "Customer portal"),
        "<a href='/portal/orders'>My orders</a><a href='/portal/logout'>Sign out</a>" if signed_in else "", body)


def shop_name():
    row = q("SELECT data FROM p_orders ORDER BY published DESC LIMIT 1", one=True)
    try:
        return (json.loads(row[0]).get("shop") or {}).get("name") or "Customer portal"
    except Exception:
        return "Customer portal"


def load_order(oid, email):
    row = q("SELECT data, published FROM p_orders WHERE id=? AND email=?", (oid, email), one=True)
    if not row:
        return None, None, []
    d, pub = json.loads(row[0]), row[1]
    ev = [{"kind": r[0], "data": json.loads(r[1]), "created": r[2]}
          for r in q("SELECT kind, data, created FROM p_events WHERE order_id=? ORDER BY id", (oid,))]
    return d, pub, ev


def approval_state(d, pub, ev):
    st = (d.get("approval") or {}).get("status") or "none"
    note = ""
    for e in ev:
        if e["created"] > pub and e["kind"] in ("approved", "changes"):
            st, note = e["kind"], e["data"].get("note") or ""
    return st, note


def pending_qty(pub, ev):
    for e in reversed(ev):
        if e["kind"] == "qty" and e["created"] > pub:
            return e["data"]
    return None


STATUS = {"quote": "Quote", "approved": "Approved", "ordered": "In progress", "received": "In progress",
          "production": "In production", "ready": "Ready", "done": "Completed", "cancelled": "Cancelled"}


def view_orders(email):
    rows = q("SELECT id, num, data, published FROM p_orders WHERE email=? ORDER BY num DESC", (email,))
    items = []
    for oid, num, data, pub in rows:
        d = json.loads(data)
        ev = [{"kind": r[0], "data": json.loads(r[1]), "created": r[2]}
              for r in q("SELECT kind, data, created FROM p_events WHERE order_id=?", (oid,))]
        k = calc(d, pub, ev)
        ap, _ = approval_state(d, pub, ev)
        pill = ("<span class='pill wait'>Needs your approval</span>" if ap in ("none", "sent") and d.get("sheets_count")
                else "<span class='pill chg'>Changes requested</span>" if ap == "changes"
                else "<span class='pill ok'>%s</span>" % E(STATUS.get(d.get("status"), "Order")))
        items.append("<a href='/portal/o/%s'><span class='num'>#%s</span><span><b>%s</b><br><span class='mut'>%s pcs · %s%s</span></span>%s</a>" % (
            E(oid), E(num), E(d.get("title") or "Your order"), k["qty"], money(k["total"]),
            (" · owes " + money(k["bal"])) if k["bal"] > 0.004 and d.get("status") != "quote" else "", pill))
    body = "<h1>Your orders</h1><p class='mut'>Signed in as %s</p>" % E(email)
    body += "<div class='card list' style='padding:0'>%s</div>" % ("".join(items) or "<p style='padding:16px'>No orders yet.</p>")
    return body


def view_order(oid, email, csrf, msg=""):
    d, pub, ev = load_order(oid, email)
    if d is None:
        return None
    k = calc(d, pub, ev)
    ap, ap_note = approval_state(d, pub, ev)
    pq = pending_qty(pub, ev)
    nsheets = (q("SELECT COUNT(*) FROM p_sheets WHERE order_id=?", (oid,), one=True) or [0])[0]
    out = ["<p><a href='/portal/orders'>← All orders</a></p><h1>%s #%s%s</h1>" % (
        "Quote" if d.get("status") == "quote" else "Order", E(d.get("num")), (" · " + E(d["title"])) if d.get("title") else "")]
    out.append("<p class='mut'>%s%s</p>" % (E(STATUS.get(d.get("status"), "")), (" · ready by " + E(d["due"])) if d.get("due") else ""))
    if msg:
        out.append("<div class='note okn'>%s</div>" % E(msg))
    # approvals
    if nsheets:
        out.append("<div class='card'><h2 style='margin-top:0'>Artwork proofs</h2>")
        if ap == "approved":
            out.append("<div class='note okn'>You approved this artwork. Thank you!</div>")
        elif ap == "changes":
            out.append("<div class='note'>You asked for changes%s. We’ll send a new proof.</div>" % (": “" + E(ap_note) + "”" if ap_note else ""))
        out.append("<div class='sheets'>%s</div>" % "".join(
            "<a href='/portal/sheet/%s/%d' target='_blank' rel='noopener'><img src='/portal/sheet/%s/%d' alt='Proof %d' loading='lazy'></a>" % (E(oid), i, E(oid), i, i + 1)
            for i in range(nsheets)))
        if ap != "approved":
            out.append("<form method='post' action='/portal/o/%s/approve' class='row' style='margin-top:10px'><input type='hidden' name='csrf' value='%s'>"
                       "<button class='btn go' name='v' value='approved'>Approve artwork</button></form>"
                       "<form method='post' action='/portal/o/%s/approve' style='margin-top:12px'><input type='hidden' name='csrf' value='%s'>"
                       "<label class='mut' for='chg'>Need something changed?</label><textarea id='chg' name='note' rows='3' placeholder='e.g. make the logo 1 inch bigger' required></textarea>"
                       "<div class='row' style='margin-top:8px'><button class='btn ghost' name='v' value='changes'>Request changes</button></div></form>" % (E(oid), E(csrf), E(oid), E(csrf)))
        out.append("</div>")
    # items
    allow_qty = d.get("allow_qty", True) and d.get("status") in ("quote", "approved") and not pq
    rows = []
    for li, l in enumerate(d.get("lines") or []):
        sizes = sorted([z for z in (l.get("sizes") or {})], key=szk)
        if not sizes:
            continue
        head = " · ".join(x for x in [l.get("desc"), l.get("color")] if x) or "Item"
        rows.append("<tr><th colspan='4' style='text-align:left;padding-top:12px'>%s</th></tr>" % E(head))
        for z in sizes:
            n = int((l.get("sizes") or {}).get(z) or 0)
            if not n and not allow_qty:
                continue
            each = float((l.get("each") or {}).get(z) or 0)
            cell = ("<input type='number' min='0' inputmode='numeric' name='q_%d_%s' value='%d' aria-label='%s %s quantity'>" % (li, E(z), n, E(head), E(z))
                    if allow_qty and each else str(n))
            rows.append("<tr><td style='padding-left:14px'>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (E(z), cell, money(each), money(n * each)))
    for f in d.get("fees") or []:
        if f.get("label") or f.get("price"):
            rows.append("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
                E(f.get("label") or "Fee"), E(f.get("qty") or 1), money(f.get("price")), money(float(f.get("qty") or 0) * float(f.get("price") or 0))))
    tbl = "<div class='scroll'><table><tr><th>Item</th><th>Qty</th><th>Each</th><th>Total</th></tr>%s</table></div>" % "".join(rows)
    out.append("<div class='card'><h2 style='margin-top:0'>Items</h2>")
    if pq:
        out.append("<div class='note'>You changed quantities to %s pieces. We’ll confirm the new total shortly.</div>" % E(pq.get("qty_total")))
    if allow_qty:
        out.append("<form method='post' action='/portal/o/%s/qty'><input type='hidden' name='csrf' value='%s'>%s"
                   "<div class='row' style='margin-top:10px'><button class='btn ghost'>Update quantities</button><span class='mut'>Prices are per piece as quoted; we’ll confirm if totals change.</span></div></form>" % (E(oid), E(csrf), tbl))
    else:
        out.append(tbl)
    if d.get("decos"):
        out.append("<p class='mut' style='margin-top:12px'>Includes: %s</p>" % E("; ".join(
            "%s (%s)" % (x.get("label"), x.get("tech")) for x in d["decos"])))
    tot = ["<div><span>Subtotal</span><span>%s</span></div>" % money(k["sub"])]
    if k["disc"]:
        tot.append("<div><span>Discount</span><span>−%s</span></div>" % money(k["disc"]))
    if k["tax"]:
        tot.append("<div><span>Tax</span><span>%s</span></div>" % money(k["tax"]))
    tot.append("<div class='big'><span>Total</span><span>%s</span></div>" % money(k["total"]))
    if k["paid"]:
        tot.append("<div><span>Paid</span><span>%s</span></div><div class='big'><span>Balance due</span><span>%s</span></div>" % (money(k["paid"]), money(k["bal"])))
    out.append("<div class='tot' style='margin-top:12px'>%s</div></div>" % "".join(tot))
    # pay
    if STRIPE_KEY and k["bal"] > 0.5 and d.get("status") != "cancelled":
        fee = d.get("card_fee") or {}
        dep = float(d.get("deposit_pct") or 0)
        opts = []
        if dep and not k["paid"] and dep < 100:
            opts.append(("deposit", "Pay %d%% deposit · %s" % (dep, money(r2(k["total"] * dep / 100)))))
        opts.append(("balance", "Pay %s" % ("balance" if k["paid"] else "in full") + " · " + money(k["bal"])))
        out.append("<div class='card'><h2 style='margin-top:0'>Pay online</h2>%s<form method='post' action='/portal/o/%s/pay' class='row'>"
                   "<input type='hidden' name='csrf' value='%s'>%s</form></div>" % (
                       ("<p class='mut'>Credit card payments include a %s%% processing fee.</p>" % E(fee.get("pct"))) if fee.get("on") else "",
                       E(oid), E(csrf), "".join("<button class='btn go' name='which' value='%s'>%s</button>" % (E(v), E(t)) for v, t in opts)))
    shop = d.get("shop") or {}
    contact = " · ".join(x for x in [shop.get("phone"), shop.get("email")] if x)
    if contact:
        out.append("<p class='mut'>Questions? %s</p>" % E(contact))
    if d.get("terms"):
        out.append("<p class='mut' style='font-size:13px'>%s</p>" % E(d["terms"]))
    return "".join(out)


# ------------------------------------------------------------------ request handling
def base_url(h):
    if PORTAL_URL:
        return PORTAL_URL
    proto = h.headers.get("X-Forwarded-Proto") or "https"
    host = h.headers.get("X-Forwarded-Host") or h.headers.get("Host") or "localhost"
    return "%s://%s" % (proto.split(",")[0].strip(), host.split(",")[0].strip())


def _send(h, code, body, ctype="text/html; charset=utf-8", extra=None):
    b = body.encode() if isinstance(body, str) else body
    h.send_response(code)
    h.send_header("Content-Type", ctype)
    h.send_header("Content-Length", str(len(b)))
    h.send_header("Cache-Control", "no-store")
    h.send_header("X-Frame-Options", "DENY")
    h.send_header("Referrer-Policy", "same-origin")
    h.send_header("X-Content-Type-Options", "nosniff")
    for k, v in (extra or {}).items():
        h.send_header(k, v)
    h.end_headers()
    if h.command != "HEAD":
        h.wfile.write(b)


def _redirect(h, to, extra=None):
    x = {"Location": to}
    x.update(extra or {})
    _send(h, 303, "", extra=x)


def _form(h):
    try:
        n = int(h.headers.get("Content-Length") or 0)
    except ValueError:
        n = 0
    if n > 200_000:
        raise PortalError("Form too large.")
    raw = h.rfile.read(n).decode("utf-8", "replace") if n > 0 else ""
    return {k: v[-1] for k, v in urllib.parse.parse_qs(raw, keep_blank_values=True).items()}


def login_page(msg="", nxt=""):
    return page("Sign in", "<h1>Sign in</h1><p class='mut'>Enter the email address you gave us. We’ll email you a sign-in link; no password needed.</p>"
                + ("<div class='note okn'>%s</div>" % E(msg) if msg else "")
                + "<form method='post' action='/portal/login' class='card'><input type='hidden' name='next' value='%s'>"
                  "<label for='em'>Email</label><input id='em' type='email' name='email' autocomplete='email' required>"
                  "<div class='row' style='margin-top:12px'><button class='btn go'>Email me a sign-in link</button></div></form>" % E(nxt),
                shop_name())


def handle(h):
    """Returns True if the request was a portal request (and has been answered)."""
    path = h.path.split("?", 1)[0]
    if not (path == "/portal" or path.startswith("/portal/")):
        return False
    try:
        _route(h, path)
    except PortalError as e:
        _send(h, 400, page("Problem", "<h1>Something went wrong</h1><p>%s</p><p><a href='/portal'>Back</a></p>" % E(e)))
    except Exception:
        traceback.print_exc(file=sys.stderr)
        _send(h, 500, page("Problem", "<h1>Something went wrong</h1><p>Please try again in a minute.</p>"))
    return True


def _route(h, path):
    qs = urllib.parse.parse_qs(h.path.split("?", 1)[1]) if "?" in h.path else {}
    get = lambda k: (qs.get(k) or [""])[0]
    post = h.command == "POST"
    email, stok = session_email(h)
    csrf = _sign("csrf:" + stok) if stok else ""

    if path in ("/portal", "/portal/"):
        return _redirect(h, "/portal/orders" if email else "/portal/login")
    if path == "/portal/login":
        if not post:
            return _send(h, 200, login_page(nxt=get("next")))
        f = _form(h)
        em = (f.get("email") or "").strip().lower()
        nxt = f.get("next") or ""
        if not re.fullmatch(r"/portal/o/[A-Za-z0-9_-]{1,64}", nxt):
            nxt = ""
        msg = "If we have orders for %s, a sign-in link is on its way. Check your inbox (and spam folder)." % em
        if _email_ok(em) and q("SELECT 1 FROM p_orders WHERE email=? LIMIT 1", (em,), one=True):
            recent = (q("SELECT COUNT(*) FROM p_tokens WHERE email=? AND kind='login' AND expires > ?",
                        (em, int(time.time()) + LOGIN_MINUTES * 60 - 900), one=True) or [0])[0]
            if recent < 3:
                t = new_token(em, "login", LOGIN_MINUTES * 60, nxt)
                link = base_url(h) + "/portal/auth?t=" + t
                shop = shop_name()
                send_email_bg(em, "Your sign-in link for %s" % shop,
                              "Tap this link to sign in (it works once, for %d minutes):\n\n%s" % (LOGIN_MINUTES, link),
                              email_html(shop, "Sign in to see your orders", ["This link works once, for %d minutes." % LOGIN_MINUTES], "Sign in", link))
        return _send(h, 200, login_page(msg))
    if path == "/portal/auth":
        t = get("t")
        row = q("SELECT email, next, expires FROM p_tokens WHERE token=? AND kind='login'", (t,), one=True) if t else None
        if not row or row[2] < time.time():
            return _send(h, 200, login_page("That sign-in link has expired or was already used. Enter your email to get a new one."))
        q("DELETE FROM p_tokens WHERE token=?", (t,))
        st = new_token(row[0], "session", SESSION_DAYS * 86400)
        return _redirect(h, row[1] or "/portal/orders", {
            "Set-Cookie": "bp_s=%s; Path=/portal; Max-Age=%d; HttpOnly; Secure; SameSite=Lax" % (st, SESSION_DAYS * 86400)})
    if path == "/portal/logout":
        if stok:
            q("DELETE FROM p_tokens WHERE token=?", (stok,))
        return _redirect(h, "/portal/login", {"Set-Cookie": "bp_s=; Path=/portal; Max-Age=0; HttpOnly; Secure; SameSite=Lax"})

    if not email:
        nxt = path if re.fullmatch(r"/portal/o/[A-Za-z0-9_-]{1,64}", path) else ""
        return _redirect(h, "/portal/login" + ("?next=" + urllib.parse.quote(nxt) if nxt else ""))
    if post:
        f = _form(h)
        if not hmac.compare_digest(f.get("csrf") or "", csrf):
            raise PortalError("Your session changed. Go back, reload the page and try again.")
    else:
        f = {}

    if path == "/portal/orders":
        return _send(h, 200, page("Your orders", view_orders(email), shop_name(), True))
    m = re.fullmatch(r"/portal/sheet/([A-Za-z0-9_-]{1,64})/(\d{1,2})", path)
    if m:
        if not q("SELECT 1 FROM p_orders WHERE id=? AND email=?", (m.group(1), email), one=True):
            return _send(h, 404, "Not found", "text/plain")
        row = q("SELECT mime, data FROM p_sheets WHERE order_id=? AND idx=?", (m.group(1), int(m.group(2))), one=True)
        if not row:
            return _send(h, 404, "Not found", "text/plain")
        return _send(h, 200, bytes(row[1]), row[0])
    m = re.fullmatch(r"/portal/o/([A-Za-z0-9_-]{1,64})(/approve|/qty|/pay)?", path)
    if not m:
        return _send(h, 404, page("Not found", "<h1>Not found</h1><p><a href='/portal/orders'>Your orders</a></p>", shop_name(), True))
    oid, act = m.group(1), m.group(2)
    d, pub, ev = load_order(oid, email)
    if d is None:
        return _send(h, 404, page("Not found", "<h1>We couldn’t find that order</h1><p>It may belong to a different email address. <a href='/portal/orders'>Your orders</a></p>", shop_name(), True))
    shop = (d.get("shop") or {}).get("name") or shop_name()
    if not act:
        msg = ""
        if get("cs"):
            try:
                msg = "Payment received. Thank you!" if settle_checkout(get("cs")) else "Your payment is still processing."
            except PortalError as e:
                msg = str(e)
        elif get("m") == "approved":
            msg = "Thanks! Your approval was sent to us."
        elif get("m") == "changes":
            msg = "Thanks! We got your change request."
        elif get("m") == "qty":
            msg = "Thanks! We got your new quantities."
        elif get("m") == "cancel":
            msg = "Payment cancelled. Nothing was charged."
        return _send(h, 200, page(shop, view_order(oid, email, csrf, msg), shop, True))
    if not post:
        return _redirect(h, "/portal/o/" + oid)
    if act == "/approve":
        v = f.get("v")
        if v not in ("approved", "changes"):
            raise PortalError("Unknown choice.")
        note = (f.get("note") or "").strip()[:2000]
        if v == "changes" and not note:
            raise PortalError("Please tell us what to change.")
        add_event(oid, v, {"note": note, "email": email})
        _notify_shop(d, "%s %s #%s" % ("Approved:" if v == "approved" else "Changes requested:", d.get("customer", {}).get("name") or email, d.get("num")), note)
        return _redirect(h, "/portal/o/%s?m=%s" % (oid, v))
    if act == "/qty":
        lines = d.get("lines") or []
        new, total = [], 0
        for li, l in enumerate(lines):
            sz = {}
            for z, n in (l.get("sizes") or {}).items():
                key = "q_%d_%s" % (li, z)
                v = f.get(key)
                try:
                    v = max(0, min(100000, int(v))) if v not in (None, "") else int(n or 0)
                except ValueError:
                    v = int(n or 0)
                sz[z] = v
                total += v
            new.append({"index": li, "desc": l.get("desc"), "color": l.get("color"), "sizes": sz})
        add_event(oid, "qty", {"lines": new, "qty_total": total, "email": email})
        _notify_shop(d, "New quantities from %s for #%s: %d pcs" % (d.get("customer", {}).get("name") or email, d.get("num"), total), "")
        return _redirect(h, "/portal/o/%s?m=qty" % oid)
    if act == "/pay":
        k = calc(d, pub, ev)
        which = f.get("which")
        dep = float(d.get("deposit_pct") or 0)
        amount = r2(k["total"] * dep / 100) if which == "deposit" and dep and not k["paid"] else k["bal"]
        amount = min(amount, k["bal"])
        if amount < 0.5:
            raise PortalError("Nothing to pay on this order.")
        fee_cfg = d.get("card_fee") or {}
        fee = r2(amount * float(fee_cfg.get("pct") or 0) / 100) if fee_cfg.get("on") else 0
        b = base_url(h)
        form = {"mode": "payment", "payment_method_types[0]": "card",
                "success_url": "%s/portal/o/%s?cs={CHECKOUT_SESSION_ID}" % (b, oid),
                "cancel_url": "%s/portal/o/%s?m=cancel" % (b, oid),
                "customer_email": email, "client_reference_id": oid, "metadata[order_id]": oid,
                "metadata[order_num]": str(d.get("num")), "metadata[kind]": which or "balance",
                "line_items[0][quantity]": "1", "line_items[0][price_data][currency]": "usd",
                "line_items[0][price_data][unit_amount]": str(int(round(amount * 100))),
                "line_items[0][price_data][product_data][name]": "%s #%s %s" % (
                    "Order", d.get("num"), "deposit" if which == "deposit" else "payment")}
        if fee:
            form.update({"line_items[1][quantity]": "1", "line_items[1][price_data][currency]": "usd",
                         "line_items[1][price_data][unit_amount]": str(int(round(fee * 100))),
                         "line_items[1][price_data][product_data][name]": "Credit card processing fee (%s%%)" % fee_cfg.get("pct")})
        s = stripe("POST", "/checkout/sessions", form)
        q("INSERT INTO p_checkouts (session_id, order_id, amount_cents, fee_cents, kind, status, created) VALUES (?,?,?,?,?,?,?)",
          (s["id"], oid, int(round(amount * 100)), int(round(fee * 100)), which or "balance", "open", int(time.time())))
        return _redirect(h, s["url"])
    return _send(h, 404, "Not found", "text/plain")


def _notify_shop(d, subject, note):
    to = (d.get("shop") or {}).get("email") or GMAIL
    if not (to and GMAIL and GMAIL_PW):
        return
    send_email_bg(to, subject, (note or "") + "\n\nOpen BP Shop to see it; it syncs when you open Orders.",
                  email_html((d.get("shop") or {}).get("name") or "BP Shop", subject, [note] if note else [], "Open BP Shop", "https://claude.ai"))
