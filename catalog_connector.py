#!/usr/bin/env python3
"""
Mockup Catalog connector
========================
A small MCP server (Streamable HTTP, stateless, JSON responses) that lets Claude and the
Mockup Studio page search S&S Activewear and SanMar, pull flat product photos by color,
and read garment size charts.

Python 3.9+ standard library only. `pdftotext` (poppler-utils) is optional; it is used
only to read SanMar spec-sheet PDFs.

Credentials live in environment variables on the machine that runs this file. They are
never sent to Claude or to the page. See README.md.
"""
import base64
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape as xml_escape

try:
    import portal
except Exception:  # noqa: BLE001 - the catalog keeps working without the portal
    traceback.print_exc()
    portal = None

VERSION = "0.5.0"
HERE = os.path.dirname(os.path.abspath(__file__))
UA = "MockupCatalog/" + VERSION


# --------------------------------------------------------------------------- config
def _env(name, default=""):
    return os.environ.get(name, default).strip()


def load_config():
    ss_region = _env("SS_REGION", "us").lower()
    sm_env = _env("SANMAR_ENV", "prod").lower()
    sm_host = "edev-ws.sanmar.com" if sm_env == "edev" else "ws.sanmar.com"
    return {
        "secret": _env("CONNECTOR_SECRET"),
        "host": _env("HOST", "0.0.0.0"),
        "port": int(_env("PORT", "8787")),
        "ss_account": _env("SS_ACCOUNT"),
        "ss_key": _env("SS_API_KEY"),
        "ss_base": _env("SS_API_BASE", "https://api-ca.ssactivewear.com/v2" if ss_region == "ca"
                        else "https://api.ssactivewear.com/v2").rstrip("/"),
        "ss_images": _env("SS_IMAGE_BASE", "https://www.ssactivewear.com").rstrip("/"),
        "sm_customer": _env("SANMAR_CUSTOMER_NUMBER"),
        "sm_user": _env("SANMAR_USERNAME"),
        "sm_pass": _env("SANMAR_PASSWORD"),
        "sm_inv_ps": _env("SANMAR_INVENTORY_ENDPOINT",
                          "https://%s:8080/promostandards/InventoryServiceBindingV2final" % sm_host),
        "sm_inv_ws": _env("SANMAR_INVENTORY_WS_ENDPOINT",
                          "https://%s:8080/SanMarWebService/SanMarWebServicePort" % sm_host),
        "sm_endpoint": _env("SANMAR_ENDPOINT",
                            "https://%s:8080/SanMarWebService/SanMarProductInfoServicePort" % sm_host),
        # Only for tests / private mirrors. Comma separated host names that image fetches may use.
        "extra_hosts": [h.strip().lower() for h in _env("EXTRA_IMAGE_HOSTS").split(",") if h.strip()],
        "overrides": _env("SIZE_OVERRIDES", os.path.join(HERE, "size_overrides.json")),
    }


CFG = load_config()
IMAGE_HOST_SUFFIXES = ("ssactivewear.com", "sanmar.com", "apparelvideos.com")


def ss_configured():
    return bool(CFG["ss_account"] and CFG["ss_key"])


def sm_configured():
    return bool(CFG["sm_customer"] and CFG["sm_user"] and CFG["sm_pass"])


# --------------------------------------------------------------------------- errors / cache
class ToolError(Exception):
    """Message is safe to show to the person using the tool."""


class NotFound(ToolError):
    pass


class UpstreamStatus(ToolError):
    def __init__(self, msg, status):
        super().__init__(msg)
        self.status = status


_cache = {}
_cache_lock = threading.Lock()


def cached(key, ttl, fn):
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
    val = fn()
    with _cache_lock:
        _cache[key] = (now + ttl, val)
        if len(_cache) > 300:
            for k in [k for k, v in _cache.items() if v[0] <= now]:
                _cache.pop(k, None)
            while len(_cache) > 300:
                _cache.pop(min(_cache, key=lambda k: _cache[k][0]), None)
    return val


# --------------------------------------------------------------------------- http helpers
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # Never follow redirects automatically: it could carry credentials to another host.
    def redirect_request(self, *a, **k):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def http(url, method="GET", headers=None, data=None, timeout=25, max_bytes=8_000_000):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with _opener.open(req, timeout=timeout) as r:
            body = r.read(max_bytes + 1)
            status, hdrs = r.status, r.headers
    except urllib.error.HTTPError as e:
        body = e.read(max_bytes + 1)
        status, hdrs = e.code, e.headers
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ToolError("Could not reach %s (%s)." % (urllib.parse.urlsplit(url).netloc,
                                                       getattr(e, "reason", e)))
    if len(body) > max_bytes:
        raise ToolError("Response from %s was too large." % urllib.parse.urlsplit(url).netloc)
    return status, hdrs, body


def host_allowed(url):
    p = urllib.parse.urlsplit(url)
    h = (p.hostname or "").lower()
    if h in CFG["extra_hosts"]:
        return p.scheme in ("http", "https")
    if p.scheme != "https":
        return False
    return any(h == s or h.endswith("." + s) for s in IMAGE_HOST_SUFFIXES)


def sniff_image(b):
    if b[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    if b[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return None


def fetch_allowed(url, max_bytes):
    """GET a supplier asset, following at most 3 redirects, only to allow-listed hosts."""
    for _ in range(4):
        if not host_allowed(url):
            raise ToolError("Refusing to download from an unexpected host.")
        status, hdrs, body = http(url, headers={"User-Agent": UA}, max_bytes=max_bytes)
        if status in (301, 302, 303, 307, 308):
            loc = hdrs.get("Location")
            if not loc:
                raise ToolError("Supplier redirected without a location.")
            url = urllib.parse.urljoin(url, loc)
            continue
        if status != 200:
            raise ToolError("The supplier file is not available (HTTP %d)." % status)
        return body
    raise ToolError("Too many redirects.")


def fetch_image(url):
    def go():
        body = fetch_allowed(url, 6_000_000)
        mime = sniff_image(body)
        if not mime:
            raise ToolError("The supplier did not return an image for that color and view.")
        return body, mime
    return cached(("img", url), 1800, go)


# --------------------------------------------------------------------------- number / text helpers
def norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def parse_inches(v):
    """'17 7/8' -> 17.875, '20' -> 20.0, '38-40' (a range) -> None."""
    if v is None:
        return None
    s = str(v).replace('"', "").replace("″", "").strip()
    if not s:
        return None
    if re.search(r"\d\s*-\s*\d", s) and not re.fullmatch(r"\d+\s*-\s*\d+/\d+", s):
        return None
    m = re.fullmatch(r"(\d+(?:\.\d+)?)(?:[\s-]+(\d+)/(\d+))?", s)
    if m:
        x = float(m.group(1))
        if m.group(2):
            if int(m.group(3)) == 0:
                return None
            x += int(m.group(2)) / int(m.group(3))
    else:
        m = re.fullmatch(r"(\d+)/(\d+)", s)
        if not m or int(m.group(2)) == 0:
            return None
        x = int(m.group(1)) / int(m.group(2))
    return round(x, 3) if 0 < x < 80 else None


def classify_label(name):
    n = (name or "").lower()
    if any(w in n for w in ("toler", "circumf", "neck", "waist", "inseam", "hip", "cuff", "opening",
                            "pocket", "armhole", "hood", "drop", "shoulder")):
        return None
    if "sleeve" in n:
        return "sleeve"
    if "length" in n:
        return "length"
    if "chest" in n or "width" in n:
        return "chest"
    return None


def assemble_chart(entries, order):
    """entries: [(size, kind, inches)] -> list of size dicts in `order`."""
    by = {}
    for size, kind, val in entries:
        by.setdefault(size, {}).setdefault(kind, val)
    out = []
    for s in order:
        if s in by:
            d = by[s]
            out.append({"size": s, "chest_flat_in": d.get("chest"),
                        "body_length_in": d.get("length"), "sleeve_in": d.get("sleeve")})
    return out


def chart_usable(chart):
    return bool(chart) and any(s.get("chest_flat_in") for s in chart.get("sizes", []))


# --------------------------------------------------------------------------- S&S Activewear
def ss_get(path, params=None):
    if not ss_configured():
        raise ToolError("S&S Activewear is not configured on the connector (SS_ACCOUNT / SS_API_KEY).")
    url = CFG["ss_base"] + path
    if params:
        url += "?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    token = base64.b64encode(("%s:%s" % (CFG["ss_account"], CFG["ss_key"])).encode()).decode()
    status, _, body = http(url, headers={"Authorization": "Basic " + token, "Accept": "application/json",
                                         "User-Agent": UA})
    if status in (401, 403):
        raise UpstreamStatus("S&S rejected the credentials (HTTP %d). Check SS_ACCOUNT and SS_API_KEY." % status, status)
    if status == 404:
        return []
    if status == 429:
        raise UpstreamStatus("S&S rate limit reached. Wait a minute and try again.", status)
    if status != 200:
        raise UpstreamStatus("S&S returned HTTP %d." % status, status)
    try:
        data = json.loads(body)
    except ValueError:
        raise ToolError("S&S returned something that is not JSON.")
    return data if isinstance(data, list) else [data]


def ss_search(query, limit):
    toks = query.split()
    for k in range(len(toks), max(len(toks) - 3, 0), -1):
        q = " ".join(toks[:k])
        rows = cached(("ss-search", q.lower()), 900, lambda q=q: ss_get("/styles/", {"search": q}))
        if rows:
            hint = " ".join(toks[k:])
            out = [{"supplier": "ssactivewear", "style_id": str(r.get("styleID")), "brand": r.get("brandName"),
                    "style": r.get("styleName"), "title": r.get("title"), "category": r.get("baseCategory")}
                   for r in rows[:limit]]
            return out, hint
    return [], ""


def ss_products(style_id):
    def go():
        fields = ("styleID,colorName,colorCode,color1,colorFrontImage,colorBackImage,colorDirectSideImage,"
                  "sizeName,sizeOrder,brandName,styleName")
        try:
            rows = ss_get("/products/", {"styleid": style_id, "fields": fields})
        except UpstreamStatus as e:
            if e.status != 400:
                raise
            rows = ss_get("/products/", {"styleid": style_id})
        if not rows:
            raise NotFound("S&S has no style with id %s." % style_id)
        return rows
    return cached(("ss-products", str(style_id)), 900, go)


def ss_colors(style_id):
    rows = ss_products(style_id)
    colors, seen, sizes = [], set(), {}
    for r in rows:
        name = r.get("colorName") or ""
        if name and name not in seen:
            seen.add(name)
            hexv = r.get("color1") or ""
            colors.append({"name": name,
                           "hex": hexv if re.fullmatch(r"#[0-9A-Fa-f]{6}", hexv) else None,
                           "views": {"front": bool(r.get("colorFrontImage")), "back": bool(r.get("colorBackImage"))}})
        if r.get("sizeName"):
            sizes.setdefault(r["sizeName"], str(r.get("sizeOrder") or ""))
    ordered = [s for s, _ in sorted(sizes.items(), key=lambda kv: kv[1])]
    first = rows[0]
    return {"supplier": "ssactivewear", "style_id": str(style_id), "brand": first.get("brandName"),
            "style": first.get("styleName"), "colors": colors, "sizes": ordered}


def pick_color(names, wanted):
    w = norm(wanted)
    for n in names:
        if norm(n) == w:
            return n
    starts = [n for n in names if norm(n).startswith(w)] if w else []
    if len(starts) == 1:
        return starts[0]
    contains = [n for n in names if w and w in norm(n)]
    if len(contains) == 1:
        return contains[0]
    return None


def ss_image_url(path, size):
    if not path:
        return None
    if size == "large":
        path = re.sub(r"_fm(\.\w+)$", r"_fl\1", path)
    return path if re.match(r"https?://", path) else CFG["ss_images"] + "/" + path.lstrip("/")


def ss_photo(style_id, color, view, size):
    rows = ss_products(style_id)
    names = []
    for r in rows:
        if r.get("colorName") and r["colorName"] not in names:
            names.append(r["colorName"])
    name = pick_color(names, color)
    if not name:
        raise NotFound("No color matching '%s'. Available: %s" % (color, ", ".join(names[:30])))
    row = next(r for r in rows if r.get("colorName") == name)
    key = {"front": "colorFrontImage", "back": "colorBackImage", "side": "colorDirectSideImage"}[view]
    url = ss_image_url(row.get(key), size)
    if not url:
        raise NotFound("S&S has no %s photo for %s." % (view, name))
    body, mime = fetch_image(url)
    return body, mime, {"supplier": "ssactivewear", "style_id": str(style_id), "color": name, "view": view,
                        "flat": True, "source_url": url}


def ss_chart(style_id):
    specs = cached(("ss-specs", str(style_id)), 3600, lambda: ss_get("/specs/", {"style": style_id}))
    entries, order, seen_names, unrecognized = [], [], [], []
    for s in sorted(specs, key=lambda s: str(s.get("sizeOrder") or "")):
        size = s.get("sizeName")
        if size and size not in order:
            order.append(size)
        name = s.get("specName") or ""
        if name not in seen_names:
            seen_names.append(name)
        kind = classify_label(name)
        val = parse_inches(s.get("value"))
        if kind and val is not None and size:
            entries.append((size, kind, val))
        elif name and name not in unrecognized:
            unrecognized.append(name)
    sizes = assemble_chart(entries, order)
    return {"supplier": "ssactivewear", "style_id": str(style_id), "source": "S&S specs API",
            "sizes": sizes, "spec_names_seen": seen_names,
            "spec_names_not_used": [n for n in unrecognized if n],
            "notes": [] if sizes else ["S&S returned no usable chest/length specs for this style."]}


# --------------------------------------------------------------------------- SanMar
def sm_envelope(style):
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
            'xmlns:impl="http://impl.webservice.integration.sanmar.com/"><soapenv:Header/><soapenv:Body>'
            '<impl:getProductInfoByStyleColorSize><arg0><style>%s</style></arg0><arg1>'
            '<sanMarCustomerNumber>%s</sanMarCustomerNumber><sanMarUserName>%s</sanMarUserName>'
            '<sanMarUserPassword>%s</sanMarUserPassword></arg1></impl:getProductInfoByStyleColorSize>'
            '</soapenv:Body></soapenv:Envelope>') % (
        xml_escape(style), xml_escape(CFG["sm_customer"]), xml_escape(CFG["sm_user"]), xml_escape(CFG["sm_pass"]))


def _ln(tag):
    return tag.rsplit("}", 1)[-1]


def sm_parse(body):
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        raise ToolError("SanMar returned something that is not XML.")
    for el in root.iter():
        if _ln(el.tag) == "faultstring":
            raise ToolError("SanMar SOAP fault: %s" % (el.text or "").strip()[:200])
    err, msg = False, ""
    for el in root.iter():
        t = _ln(el.tag)
        if t in ("errorOccured", "errorOccurred"):
            err = (el.text or "").strip().lower() == "true"
        elif t == "message":
            msg = (el.text or "").strip()
    if err:
        low = msg.lower()
        if "authentication" in low:
            raise ToolError("SanMar rejected the credentials (%s). Check SANMAR_CUSTOMER_NUMBER, "
                            "SANMAR_USERNAME and SANMAR_PASSWORD." % msg)
        if "invalid" in low:
            raise NotFound(msg)
        raise ToolError("SanMar: %s" % (msg or "request failed"))
    rows = []
    for el in root.iter():
        if _ln(el.tag) == "listResponse":
            rows.append({_ln(sec.tag): {_ln(c.tag): (c.text or "").strip() for c in sec} for sec in el})
    return rows


def sm_rows(style):
    if not sm_configured():
        raise ToolError("SanMar is not configured on the connector "
                        "(SANMAR_CUSTOMER_NUMBER / SANMAR_USERNAME / SANMAR_PASSWORD).")
    style = style.strip().upper()
    if not re.fullmatch(r"[A-Z0-9_.\-/]{1,30}", style):
        raise NotFound("That does not look like a SanMar style number.")

    def go():
        status, _, body = http(CFG["sm_endpoint"], method="POST", data=sm_envelope(style).encode("utf-8"),
                               headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": '""',
                                        "User-Agent": UA}, timeout=40, max_bytes=20_000_000)
        if status not in (200, 500):
            raise ToolError("SanMar returned HTTP %d." % status)
        try:
            rows = sm_parse(body)
        except NotFound:
            raise NotFound("SanMar has no style '%s'. SanMar needs the exact style number, e.g. PC61." % style)
        if not rows:
            raise NotFound("SanMar has no style '%s'." % style)
        return rows
    return cached(("sm-rows", style), 1200, go)


def sm_search(query, limit):
    toks = [t for t in re.split(r"\s+", query.strip()) if t]
    cands = [t for t in toks if re.search(r"\d", t)][:2] or toks[:1]
    for t in cands:
        try:
            rows = sm_rows(t)
        except NotFound:
            continue
        b = rows[0].get("productBasicInfo", {})
        hint = " ".join(x for x in toks if x != t and not re.fullmatch(re.escape(b.get("brandName", "")), x, re.I))
        return [{"supplier": "sanmar", "style_id": b.get("style") or t.upper(), "brand": b.get("brandName"),
                 "style": b.get("style") or t.upper(), "title": b.get("productTitle"),
                 "category": b.get("category")}][:limit], hint
    return [], ""


def sm_colors(style):
    rows = sm_rows(style)
    colors, seen, sizes = [], set(), []
    for r in rows:
        b, im = r.get("productBasicInfo", {}), r.get("productImageInfo", {})
        key = b.get("catalogColor") or b.get("color")
        if key and key not in seen:
            seen.add(key)
            colors.append({"name": b.get("color") or key, "catalog_color": key, "hex": None,
                           "views": {"front": bool(im.get("frontFlat") or im.get("frontModel") or im.get("colorProductImage")),
                                     "back": bool(im.get("backFlat") or im.get("backModel"))}})
        if b.get("size") and b["size"] not in sizes:
            sizes.append(b["size"])
    b0 = rows[0].get("productBasicInfo", {})
    return {"supplier": "sanmar", "style_id": b0.get("style") or style.upper(), "brand": b0.get("brandName"),
            "style": b0.get("style") or style.upper(), "colors": colors, "sizes": sizes}


def sm_photo(style, color, view, size):
    rows = sm_rows(style)
    names = []
    for r in rows:
        b = r.get("productBasicInfo", {})
        for n in (b.get("color"), b.get("catalogColor")):
            if n and n not in names:
                names.append(n)
    name = pick_color(names, color)
    if not name:
        raise NotFound("No color matching '%s'. Available: %s" % (color, ", ".join(names[:30])))
    row = next(r for r in rows if name in (r.get("productBasicInfo", {}).get("color"),
                                           r.get("productBasicInfo", {}).get("catalogColor")))
    im, b = row.get("productImageInfo", {}), row.get("productBasicInfo", {})
    if view == "front":
        order = [("frontFlat", True), ("frontModel", False), ("colorProductImage", False)]
    elif view == "back":
        order = [("backFlat", True), ("backModel", False)]
    else:
        order = [("sideModel", False)]
    for key, flat in order:
        if im.get(key):
            body, mime = fetch_image(im[key])
            return body, mime, {"supplier": "sanmar", "style_id": b.get("style") or style.upper(),
                                "color": b.get("color") or name, "view": view, "flat": flat,
                                "source_url": im[key],
                                "warning": None if flat else "SanMar has no flat photo for this view; this is a "
                                                             "model or marketing photo, so scale will be approximate."}
    raise NotFound("SanMar has no %s photo for %s." % (view, name))


SIZE_WORD = re.compile(r"^(?:XXS|XS|S|M|L|XL|XXL|XXXL|[2-6]XL|XS/S|S/M|M/L|L/XL|LT|XLT|[2-6]XLT|YXS|YS|YM|YL|YXL|OSFA)$", re.I)
ROW_RE = re.compile(r"^\s*(?P<label>[A-Za-z][A-Za-z .()/'-]*?)\s+(?P<vals>\d[\d\s/.]*)$")


def parse_value_run(s):
    out, frac = [], []
    for t in s.split():
        if "/" in t:
            m = re.fullmatch(r"(\d+)/(\d+)", t)
            if not m or not out or frac[-1] or int(m.group(2)) == 0:
                return None
            out[-1] += int(m.group(1)) / int(m.group(2))
            frac[-1] = True
        else:
            try:
                out.append(float(t))
            except ValueError:
                return None
            frac.append(False)
    return out if len(out) >= 3 else None


def parse_spec_text(text):
    lines = text.splitlines()
    headers, rows = [], []
    for i, line in enumerate(lines):
        toks = line.split()
        if not toks:
            continue
        t2 = toks[1:] if toks[0].lower() in ("size", "sizes") else toks
        if len(t2) >= 3 and all(SIZE_WORD.match(t) for t in t2):
            headers.append((i, [t.upper() for t in t2]))
            continue
        m = ROW_RE.match(line)
        if m:
            kind = classify_label(m.group("label"))
            vals = parse_value_run(m.group("vals"))
            if kind and vals:
                rows.append((i, kind, vals))
    entries, order = [], []
    for i, kind, vals in rows:
        cands = [h for h in headers if len(h[1]) == len(vals)]
        if not cands:
            continue
        before = [h for h in cands if h[0] <= i]
        h = max(before, key=lambda h: h[0]) if before else min(cands, key=lambda h: h[0] - i)
        for size, v in zip(h[1], vals):
            if 0 < v < 80:
                entries.append((size, kind, round(v, 3)))
            if size not in order:
                order.append(size)
    return assemble_chart(entries, order)


def pdf_to_text(data):
    exe = shutil.which("pdftotext")
    if not exe:
        raise ToolError("pdftotext is not installed on the connector host (apt install poppler-utils).")
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "spec.pdf")
        with open(path, "wb") as f:
            f.write(data)
        try:
            out = subprocess.run([exe, "-layout", "-enc", "UTF-8", path, "-"], capture_output=True, timeout=20)
        except subprocess.TimeoutExpired:
            raise ToolError("Reading the spec sheet PDF timed out.")
    return out.stdout.decode("utf-8", "replace")


def load_overrides():
    try:
        with open(CFG["overrides"], encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def override_chart(brand, style):
    key = ("%s %s" % (brand or "", style or "")).strip().lower()
    data = load_overrides().get(key)
    if not data:
        return None
    return {"sizes": data["sizes"], "source": "built-in table: " + data.get("source", "size_overrides.json"),
            "notes": [data["note"]] if data.get("note") else []}


def sm_chart(style):
    rows = sm_rows(style)
    b = rows[0].get("productBasicInfo", {})
    brand, sty = b.get("brandName"), b.get("style") or style.upper()
    sheet = next((r.get("productImageInfo", {}).get("specSheet") for r in rows
                  if r.get("productImageInfo", {}).get("specSheet")), None)
    attempts = []
    chart = None
    if sheet:
        try:
            text = cached(("sm-sheet", sheet), 86400, lambda: pdf_to_text(fetch_allowed(sheet, 8_000_000)))
            sizes = parse_spec_text(text)
            if sizes:
                chart = {"sizes": sizes, "source": "SanMar spec sheet PDF (parsed automatically)",
                         "notes": ["Parsed from the PDF text. Check it against the spec sheet before relying on it."]}
            else:
                attempts.append("The SanMar spec sheet PDF had no measurement table the connector could read.")
        except ToolError as e:
            attempts.append(str(e))
    else:
        attempts.append("SanMar returned no spec sheet link for this style.")
    if not chart_usable(chart):
        ov = override_chart(brand, sty)
        if ov:
            chart = ov
    if not chart_usable(chart) and ss_configured():
        try:
            res, _ = ss_search("%s %s" % (brand or "", sty), 10)
            match = next((r for r in res if norm(r["brand"]) == norm(brand) and norm(r["style"]) == norm(sty)), None)
            if match:
                c = ss_chart(match["style_id"])
                if chart_usable(c):
                    chart = {"sizes": c["sizes"], "source": "S&S specs API (same brand and style number)",
                             "notes": ["SanMar publishes no machine-readable measurements; these are S&S's numbers "
                                       "for the same style and may differ slightly."]}
        except ToolError as e:
            attempts.append("S&S lookup failed: %s" % e)
    if not chart_usable(chart):
        chart = {"sizes": [], "source": None, "notes": []}
    chart.update({"supplier": "sanmar", "style_id": sty, "spec_sheet_url": sheet, "attempts": attempts})
    return chart


# --------------------------------------------------------------------------- pricing
SIZE_ORDER = ["XXS", "XS", "S", "M", "L", "XL", "2XL", "3XL", "4XL", "5XL", "6XL"]


def _price(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return round(f, 2) if f > 0 else None


def _size_key(s):
    t = str(s or "").upper().replace(" ", "")
    t = {"XXL": "2XL", "XXXL": "3XL", "XXXXL": "4XL", "XXXXXL": "5XL"}.get(t, t)
    return SIZE_ORDER.index(t) if t in SIZE_ORDER else 99


def _sale_active(end):
    end = str(end or "")[:10]
    return not end or end >= time.strftime("%Y-%m-%d")


def ss_pricing(style_id, color):
    def go():
        fields = ("colorName,sizeName,sizeOrder,piecePrice,dozenPrice,casePrice,customerPrice,"
                  "salePrice,saleExpiration")
        try:
            return ss_get("/products/", {"styleid": style_id, "fields": fields})
        except UpstreamStatus as e:
            if e.status != 400:
                raise
            return ss_get("/products/", {"styleid": style_id})
    rows = cached(("ss-pricing", str(style_id)), 1800, go)
    if not rows:
        raise NotFound("S&S has no style with id %s." % style_id)
    name = pick_color(sorted({r.get("colorName") or "" for r in rows}), color)
    if not name:
        raise NotFound("S&S has no color '%s' for this style." % color)
    sizes = {}
    for r in rows:
        if r.get("colorName") != name or not r.get("sizeName"):
            continue
        piece, cust = _price(r.get("piecePrice")), _price(r.get("customerPrice"))
        sale = _price(r.get("salePrice")) if _sale_active(r.get("saleExpiration")) else None
        cands = [x for x in (cust, sale, piece) if x]
        sizes[r["sizeName"]] = {"size": r["sizeName"], "price": min(cands) if cands else None, "piece": piece,
                                "dozen": _price(r.get("dozenPrice")), "case": _price(r.get("casePrice")),
                                "customer": cust, "sale": sale, "_o": str(r.get("sizeOrder") or "")}
    out = sorted(sizes.values(), key=lambda x: (x["_o"] or "zz", _size_key(x["size"])))
    for x in out:
        x.pop("_o", None)
    return name, out, "your price (lowest of your customer price, an active sale price, or the piece price)"


def sm_pricing(style, color):
    rows = sm_rows(style)
    names = []
    for r in rows:
        b = r.get("productBasicInfo", {})
        for n in (b.get("color"), b.get("catalogColor")):
            if n and n not in names:
                names.append(n)
    name = pick_color(names, color)
    if not name:
        raise NotFound("SanMar has no color '%s' for this style." % color)
    sizes, seen_fields = {}, set()
    for r in rows:
        b, pr = r.get("productBasicInfo", {}), r.get("productPriceInfo", {})
        if name not in (b.get("color"), b.get("catalogColor")) or not b.get("size"):
            continue
        seen_fields.update(pr.keys())
        piece, mine = _price(pr.get("piecePrice")), _price(pr.get("myPrice"))
        sale = _price(pr.get("salePrice") or pr.get("pieceSalePrice")) if _sale_active(pr.get("saleEndDate")) else None
        cands = [x for x in (mine, sale, piece) if x]
        sizes[b["size"]] = {"size": b["size"], "price": min(cands) if cands else None, "piece": piece,
                            "dozen": _price(pr.get("dozenPrice")), "case": _price(pr.get("casePrice")),
                            "customer": mine, "sale": sale}
    out = sorted(sizes.values(), key=lambda x: _size_key(x["size"]))
    notes = []
    if out and not seen_fields:
        notes.append("SanMar sent no price fields for this style.")
    return name, out, "your price (lowest of your SanMar price, an active sale price, or the piece price)", notes


# --------------------------------------------------------------------------- inventory
def _qty(v):
    try:
        return max(0, int(float(v)))
    except (TypeError, ValueError):
        return 0


def _inv_out(by_color, wanted, source):
    colors = []
    for name, sizes in by_color.items():
        lst = sorted(sizes.values(), key=lambda x: _size_key(x["size"]))
        colors.append({"color": name, "total": sum(x["qty"] for x in lst), "sizes": lst})
    if wanted:
        name = pick_color([c["color"] for c in colors], wanted)
        if not name:
            raise NotFound("No color '%s' for this style." % wanted)
        colors = [c for c in colors if c["color"] == name]
    return {"source": source, "as_of": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "colors": colors}


def ss_inventory(style_id, color):
    def go():
        try:
            return ss_get("/products/", {"styleid": style_id, "fields": "colorName,sizeName,qty,warehouses"})
        except UpstreamStatus as e:
            if e.status != 400:
                raise
            return ss_get("/products/", {"styleid": style_id})
    rows = cached(("ss-inv", str(style_id)), 300, go)
    if not rows:
        raise NotFound("S&S has no style with id %s." % style_id)
    by = {}
    for r in rows:
        c, z = r.get("colorName"), r.get("sizeName")
        if not c or not z:
            continue
        wh = [{"code": w.get("warehouseAbbr") or w.get("warehouseName") or "", "qty": _qty(w.get("qty"))}
              for w in (r.get("warehouses") or []) if isinstance(w, dict)]
        q = _qty(r.get("qty")) if r.get("qty") is not None else sum(w["qty"] for w in wh)
        by.setdefault(c, {})[z] = {"size": z, "qty": q, "warehouses": [w for w in wh if w["qty"]]}
    return _inv_out(by, color, "S&S Activewear")


def _sm_post(url, envelope, action='""'):
    status, _, body = http(url, method="POST", data=envelope.encode("utf-8"),
                           headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": action, "User-Agent": UA},
                           timeout=40, max_bytes=20_000_000)
    if status not in (200, 500):
        raise ToolError("SanMar inventory returned HTTP %d." % status)
    try:
        return ET.fromstring(body)
    except ET.ParseError:
        raise ToolError("SanMar inventory returned something that is not XML.")


def _sm_inv_promostandards(style):
    env = ('<?xml version="1.0" encoding="UTF-8"?><soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
           'xmlns:ns="http://www.promostandards.org/WSDL/Inventory/2.0.0/" '
           'xmlns:shar="http://www.promostandards.org/WSDL/Inventory/2.0.0/SharedObjects/"><soapenv:Header/><soapenv:Body>'
           '<ns:GetInventoryLevelsRequest><shar:wsVersion>2.0.0</shar:wsVersion><shar:id>%s</shar:id>'
           '<shar:password>%s</shar:password><shar:productId>%s</shar:productId></ns:GetInventoryLevelsRequest>'
           '</soapenv:Body></soapenv:Envelope>') % (xml_escape(CFG["sm_user"]), xml_escape(CFG["sm_pass"]), xml_escape(style))
    root = _sm_post(CFG["sm_inv_ps"], env, '"getInventoryLevels"')
    for el in root.iter():
        if _ln(el.tag) == "faultstring" and (el.text or "").strip():
            raise ToolError("SanMar: %s" % el.text.strip()[:200])
    by = {}
    for part in root.iter():
        if _ln(part.tag) != "PartInventory":
            continue
        f = {}
        for ch in part:
            f[_ln(ch.tag)] = ch
        color = (f.get("partColor").text if f.get("partColor") is not None else "") or ""
        size = (f.get("labelSize").text if f.get("labelSize") is not None else "") or ""
        q = 0
        qa = f.get("quantityAvailable")
        if qa is not None:
            for v in qa.iter():
                if _ln(v.tag) == "value" and v.text:
                    q = _qty(v.text)
        wh = []
        la = f.get("InventoryLocationArray")
        if la is not None:
            for loc in la:
                name, lid, lq = "", "", 0
                for v in loc.iter():
                    t = _ln(v.tag)
                    if t == "inventoryLocationName" and v.text:
                        name = v.text.strip()
                    elif t == "inventoryLocationId" and v.text:
                        lid = v.text.strip()
                    elif t == "value" and v.text:
                        lq = _qty(v.text)
                code = name or lid
                if lq:
                    wh.append({"code": code, "qty": lq})
        if color.strip() and size.strip():
            by.setdefault(color.strip(), {})[size.strip()] = {"size": size.strip(), "qty": q, "warehouses": wh}
    return by


def _sm_inv_classic(style, colors_sizes):
    by = {}
    for color, size in colors_sizes:
        env = ('<?xml version="1.0" encoding="UTF-8"?><soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
               'xmlns:impl="http://impl.webservice.integration.sanmar.com/"><soapenv:Header/><soapenv:Body>'
               '<impl:getInventoryQtyForStyleColorSize><arg0>%s</arg0><arg1>%s</arg1><arg2>%s</arg2><arg3>%s</arg3>'
               '<arg4>%s</arg4><arg5>%s</arg5></impl:getInventoryQtyForStyleColorSize></soapenv:Body></soapenv:Envelope>') % (
            xml_escape(CFG["sm_customer"]), xml_escape(CFG["sm_user"]), xml_escape(CFG["sm_pass"]),
            xml_escape(style), xml_escape(color), xml_escape(size))
        root = _sm_post(CFG["sm_inv_ws"], env)
        nums = [_qty(el.text) for el in root.iter() if _ln(el.tag) in ("int", "qty", "quantity", "listResponse") and el.text and el.text.strip().lstrip("-").isdigit()]
        by.setdefault(color, {})[size] = {"size": size, "qty": sum(nums), "warehouses": []}
    return by


def sm_inventory(style, color):
    style = style.strip().upper()

    def go():
        errs = []
        try:
            by = _sm_inv_promostandards(style)
            if by:
                return by, "SanMar (PromoStandards)"
        except ToolError as e:
            errs.append(str(e))
        rows = sm_rows(style)
        pairs = []
        for r in rows:
            b = r.get("productBasicInfo", {})
            c, z = b.get("catalogColor") or b.get("color"), b.get("size")
            if c and z and (c, z) not in pairs:
                pairs.append((c, z))
        if color:
            names = sorted({p[0] for p in pairs})
            pick = pick_color(names, color)
            pairs = [p for p in pairs if p[0] == pick][:12]
        else:
            pairs = pairs[:40]
        try:
            return _sm_inv_classic(style, pairs), "SanMar"
        except ToolError as e:
            errs.append(str(e))
        raise ToolError("SanMar inventory is not available: " + " / ".join(errs))
    by, src = cached(("sm-inv", style, (color or "").lower()), 300, go)
    return _inv_out(by, color, src)


def tool_inventory(args):
    sup, sid = _supplier(args), _need(args, "style_id")
    color = (args.get("color") or "").strip()
    return ss_inventory(sid, color) if sup == "ssactivewear" else sm_inventory(sid, color)


# --------------------------------------------------------------------------- customer portal tools
_REQ_BASE = {"url": ""}


def _portal():
    if portal is None:
        raise ToolError("The customer portal module did not load. Check the connector log.")
    return portal


def _portal_call(fn):
    try:
        return fn()
    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001
        if portal is not None and isinstance(e, portal.PortalError):
            raise ToolError(str(e))
        raise


def tool_portal_status(args):
    return _portal_call(lambda: _portal().tool_status())


def tool_portal_publish(args):
    p = _portal()
    base = p.PORTAL_URL or _REQ_BASE["url"]
    return _portal_call(lambda: p.tool_publish(args, base))


def tool_portal_updates(args):
    return _portal_call(lambda: _portal().tool_updates(args))


def tool_pricing(args):
    sup, sid, color = _supplier(args), _need(args, "style_id"), _need(args, "color")
    notes = []
    if sup == "ssactivewear":
        name, sizes, basis = ss_pricing(sid, color)
    else:
        name, sizes, basis, notes = sm_pricing(sid, color)
    if not any(s.get("price") for s in sizes):
        notes.append("No prices came back for '%s'." % name)
    return {"supplier": sup, "style_id": sid, "color": name, "currency": "USD", "price_basis": basis,
            "sizes": sizes, "notes": notes}


# --------------------------------------------------------------------------- tool implementations
def _supplier(args):
    s = (args.get("supplier") or "").lower()
    if s in ("ss", "s&s", "ssactivewear", "s&s activewear"):
        return "ssactivewear"
    if s == "sanmar":
        return "sanmar"
    raise ToolError("supplier must be 'ssactivewear' or 'sanmar'.")


def _need(args, key):
    v = args.get(key)
    if v is None or str(v).strip() == "":
        raise ToolError("Missing required argument '%s'." % key)
    return str(v).strip()


# --------------------------------------------------------------------------- S&S ordering
SS_SHIP_METHODS = {"1", "2", "3", "6", "8", "14", "16", "17", "19", "20", "21", "22", "26", "27", "40", "48", "54"}


def _ss_style_id(brand, style):
    q = ("%s %s" % (brand or "", style or "")).strip()
    rows = cached(("ss-search", q.lower()), 900, lambda: ss_get("/styles/", {"search": q})) if q else []
    want = norm(style)
    for r in rows:
        if norm(r.get("styleName")) == want and (not brand or norm(r.get("brandName")) == norm(brand)):
            return str(r.get("styleID"))
    for r in rows:
        if norm(r.get("styleName")) == want:
            return str(r.get("styleID"))
    return None


def _ss_skus(style_id):
    def go():
        try:
            return ss_get("/products/", {"styleid": style_id, "fields": "sku,colorName,sizeName"})
        except UpstreamStatus as e:
            if e.status != 400:
                raise
            return ss_get("/products/", {"styleid": style_id})
    return cached(("ss-skus", str(style_id)), 900, go)


def _size_norm(z):
    z = norm(z).replace("xxxl", "3xl").replace("xxl", "2xl")
    return z


def tool_ss_order(args):
    """Place (or test) an S&S order for a purchase order's lines."""
    lines = args.get("lines") or []
    if not isinstance(lines, list) or not lines:
        raise ToolError("No lines to order.")
    if len(lines) > 200:
        raise ToolError("Too many lines for one order (200 max).")
    ship = args.get("ship_to") or {}
    zip5 = re.sub(r"\D", "", str(ship.get("zip") or ""))[:5]
    for k in ("address", "city", "state"):
        if not str(ship.get(k) or "").strip():
            raise ToolError("The ship-to address needs a %s." % k)
    if len(zip5) != 5:
        raise ToolError("The ship-to address needs a 5-digit ZIP code.")
    method = str(args.get("shipping_method") or "1")
    if method not in SS_SHIP_METHODS:
        raise ToolError("Unknown S&S shipping method %s." % method)
    test = args.get("test", True) is not False
    out_lines, unresolved, merged = [], [], {}
    for l in lines:
        qty = int(l.get("qty") or 0)
        if qty <= 0:
            continue
        sid = str(l.get("style_id") or "").strip() or _ss_style_id(l.get("brand"), l.get("style"))
        label = " ".join(str(x) for x in (l.get("brand"), l.get("style"), l.get("color"), l.get("size")) if x)
        if not sid:
            unresolved.append(label + " (style not found at S&S)")
            continue
        rows = _ss_skus(sid)
        c, z = norm(l.get("color")), _size_norm(l.get("size"))
        hit = next((r for r in rows if norm(r.get("colorName")) == c and _size_norm(r.get("sizeName")) == z and r.get("sku")), None)
        if not hit:
            unresolved.append(label + " (color or size not found)")
            continue
        merged[hit["sku"]] = merged.get(hit["sku"], 0) + qty
    if unresolved:
        raise ToolError("Nothing was ordered. These lines could not be matched at S&S: " + "; ".join(unresolved[:20]))
    if not merged:
        raise ToolError("All lines have a quantity of 0.")
    out_lines = [{"identifier": k, "qty": v} for k, v in merged.items()]
    body = {
        "shippingAddress": {"customer": str(ship.get("customer") or "")[:60], "attn": str(ship.get("attn") or "")[:60],
                            "address": str(ship["address"]).strip()[:120], "city": str(ship["city"]).strip()[:60],
                            "state": str(ship["state"]).strip()[:20], "zip": zip5,
                            "residential": bool(ship.get("residential", False))},
        "shippingMethod": method,
        "poNumber": str(args.get("po_number") or "")[:30],
        "emailConfirmation": str(args.get("email") or "")[:120],
        "testOrder": test,
        "autoselectWarehouse": True,
        "AutoSelectWarehouse_Preference": "fastest" if args.get("fastest") else "fewest",
        "rejectLineErrors": True,
        "lines": out_lines,
    }
    if not ss_configured():
        raise ToolError("S&S Activewear is not configured on the connector (SS_ACCOUNT / SS_API_KEY).")
    token = base64.b64encode(("%s:%s" % (CFG["ss_account"], CFG["ss_key"])).encode()).decode()
    status, _, raw = http(CFG["ss_base"] + "/orders/", method="POST", data=json.dumps(body).encode(), timeout=60,
                          headers={"Authorization": "Basic " + token, "Accept": "application/json",
                                   "Content-Type": "application/json", "User-Agent": UA})
    try:
        data = json.loads(raw or b"null")
    except ValueError:
        data = None
    if status in (401, 403):
        raise UpstreamStatus("S&S rejected the credentials (HTTP %d). Your account may not be enabled for API "
                             "ordering yet; ask your S&S rep." % status, status)
    if status != 200:
        errs = []
        if isinstance(data, dict):
            errs = ["%s: %s" % (e.get("field", ""), e.get("message", "")) for e in data.get("errors") or []]
        raise UpstreamStatus("S&S did not accept the order (HTTP %d)%s" % (status, (": " + "; ".join(errs[:8])) if errs else "."), status)
    orders = data if isinstance(data, list) else (data.get("orders") or data.get("Orders") or [data]) if isinstance(data, dict) else []
    keep = ("orderNumber", "warehouseAbbr", "orderStatus", "orderDate", "expectedDeliveryDate", "subtotal", "shipping",
            "tax", "smallOrderFee", "total", "totalPieces", "shippingMethod", "shippingCarrier")
    return {"test": test, "orders": [{k: o.get(k) for k in keep} for o in orders if isinstance(o, dict)],
            "lines_sent": len(out_lines)}


def tool_status(args):
    return {"version": VERSION,
            "suppliers": {"ssactivewear": {"configured": ss_configured()}, "sanmar": {"configured": sm_configured()}},
            "can_read_sanmar_spec_sheets": bool(shutil.which("pdftotext"))}


def tool_search(args):
    q = _need(args, "query")[:80]
    which = (args.get("supplier") or "any").lower()
    limit = max(1, min(int(args.get("limit") or 12), 25))
    results, errors, hint = [], {}, ""
    plan = []
    if which in ("any", "ssactivewear", "ss"):
        plan.append(("ssactivewear", ss_search, ss_configured()))
    if which in ("any", "sanmar"):
        plan.append(("sanmar", sm_search, sm_configured()))
    if not plan:
        raise ToolError("supplier must be 'any', 'ssactivewear' or 'sanmar'.")
    for name, fn, ok in plan:
        if not ok:
            if which != "any":
                raise ToolError("%s is not configured on the connector." % name)
            continue
        try:
            res, h = fn(q, limit)
            results += res
            hint = hint or h
        except ToolError as e:
            errors[name] = str(e)
    if not results and not errors and which == "any" and not (ss_configured() or sm_configured()):
        raise ToolError("No suppliers are configured on the connector. Set the credentials in its environment.")
    return {"query": q, "results": results, "color_hint": hint or None, "errors": errors or None}


def tool_colors(args):
    sup, sid = _supplier(args), _need(args, "style_id")
    return ss_colors(sid) if sup == "ssactivewear" else sm_colors(sid)


def tool_chart(args):
    sup, sid = _supplier(args), _need(args, "style_id")
    if sup == "ssactivewear":
        c = ss_chart(sid)
        if not chart_usable(c):
            try:
                cols = ss_colors(sid)
                ov = override_chart(cols["brand"], cols["style"])
            except ToolError:
                ov = None
            if ov:
                c.update(ov)
        return c
    return sm_chart(sid)


def tool_photo(args):
    sup, sid = _supplier(args), _need(args, "style_id")
    color = _need(args, "color")
    view = (args.get("view") or "front").lower()
    if view not in ("front", "back", "side"):
        raise ToolError("view must be 'front', 'back' or 'side'.")
    size = (args.get("size") or "large").lower()
    if size not in ("large", "medium"):
        raise ToolError("size must be 'large' or 'medium'.")
    body, mime, meta = (ss_photo if sup == "ssactivewear" else sm_photo)(sid, color, view, size)
    meta["bytes"] = len(body)
    meta["mime"] = mime
    return meta, {"type": "image", "data": base64.b64encode(body).decode("ascii"), "mimeType": mime}


SUPPLIER_PROP = {"type": "string", "enum": ["ssactivewear", "sanmar"],
                 "description": "Which supplier the style_id belongs to."}
TOOLS = [
    {"name": "status", "description": "Which suppliers this connector has credentials for.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}, "fn": tool_status},
    {"name": "search_styles",
     "description": "Search blank garment styles by brand and style number, e.g. 'Gildan 64000'. S&S supports free text; "
                    "SanMar needs the exact style number (e.g. 'PC61'). Trailing words such as a color are returned "
                    "as color_hint.",
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string"},
         "supplier": {"type": "string", "enum": ["any", "ssactivewear", "sanmar"], "default": "any"},
         "limit": {"type": "integer", "minimum": 1, "maximum": 25}}, "required": ["query"]},
     "fn": tool_search},
    {"name": "get_colors", "description": "List the colors and sizes of a style, with which photo views exist.",
     "inputSchema": {"type": "object", "properties": {"supplier": SUPPLIER_PROP, "style_id": {"type": "string"}},
                     "required": ["supplier", "style_id"]}, "fn": tool_colors},
    {"name": "get_photo",
     "description": "Return the flat product photo (front or back) for one color as an image. The result also carries "
                    "a text block with JSON: color, view, flat (true if it is a flat-lay photo, false for a model "
                    "photo), source_url.",
     "inputSchema": {"type": "object", "properties": {
         "supplier": SUPPLIER_PROP, "style_id": {"type": "string"}, "color": {"type": "string"},
         "view": {"type": "string", "enum": ["front", "back", "side"], "default": "front"},
         "size": {"type": "string", "enum": ["large", "medium"], "default": "large"}},
         "required": ["supplier", "style_id", "color"]}, "fn": tool_photo},
    {"name": "get_size_chart",
     "description": "Garment measurements in inches per size: flat chest width, body length, sleeve length. "
                    "`source` says where the numbers came from; empty `sizes` means none were found.",
     "inputSchema": {"type": "object", "properties": {"supplier": SUPPLIER_PROP, "style_id": {"type": "string"}},
                     "required": ["supplier", "style_id"]}, "fn": tool_chart},
    {"name": "get_pricing",
     "description": "Your wholesale blank cost for each size of one style in one color, in USD. `price` is the "
                    "lowest of your account price, an active sale price, or the piece price; the other fields "
                    "show each of those.",
     "inputSchema": {"type": "object", "properties": {
         "supplier": SUPPLIER_PROP, "style_id": {"type": "string"}, "color": {"type": "string"}},
         "required": ["supplier", "style_id", "color"]}, "fn": tool_pricing},
    {"name": "get_inventory",
     "description": "Units in stock at the supplier for each size, per color, with a warehouse breakdown when the "
                    "supplier gives one. Leave out color to get every color of the style (one supplier call).",
     "inputSchema": {"type": "object", "properties": {
         "supplier": SUPPLIER_PROP, "style_id": {"type": "string"}, "color": {"type": "string"}},
         "required": ["supplier", "style_id"]}, "fn": tool_inventory},
    {"name": "ss_order",
     "description": "Send a purchase order's blanks to S&S Activewear. test defaults to true (S&S creates and cancels "
                    "the order, so prices and stock are checked but nothing ships). Set test false to place it for real.",
     "inputSchema": {"type": "object", "properties": {
         "po_number": {"type": "string"},
         "lines": {"type": "array", "items": {"type": "object", "properties": {
             "style_id": {"type": "string"}, "brand": {"type": "string"}, "style": {"type": "string"},
             "color": {"type": "string"}, "size": {"type": "string"}, "qty": {"type": "integer"}}}},
         "ship_to": {"type": "object"}, "shipping_method": {"type": "string"}, "email": {"type": "string"},
         "test": {"type": "boolean"}, "fastest": {"type": "boolean"}}, "required": ["lines", "ship_to"]},
     "fn": tool_ss_order, "write": True},
    {"name": "portal_status", "description": "Whether the customer portal's database, Stripe and email are set up.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}, "fn": tool_portal_status},
    {"name": "portal_publish",
     "description": "Send or update one order in the customer portal, with its approval sheets (JPEG/PNG, base64). "
                    "With notify=true the customer gets an email with a link; notify_kind picks the email (review, ready for pickup, "
                    "balance reminder, approval nudge).",
     "inputSchema": {"type": "object", "properties": {
         "order": {"type": "object"},
         "sheets": {"type": "array", "items": {"type": "object", "properties": {
             "mime": {"type": "string"}, "b64": {"type": "string"}}}},
         "notify": {"type": "boolean"}, "message": {"type": "string"},
         "notify_kind": {"type": "string", "enum": ["review", "ready", "reminder", "approval"]}}, "required": ["order"]},
     "fn": tool_portal_publish, "write": True},
    {"name": "portal_updates",
     "description": "Approvals, change requests, quantity changes and payments from the customer portal after event id `after`.",
     "inputSchema": {"type": "object", "properties": {"after": {"type": "integer"}}}, "fn": tool_portal_updates, "write": True},
]
for _t in TOOLS:
    _t["annotations"] = {"readOnlyHint": not _t.pop("write", False), "openWorldHint": True}
TOOL_INDEX = {t["name"]: t for t in TOOLS}
PUBLIC_TOOLS = [{k: v for k, v in t.items() if k != "fn"} for t in TOOLS]


def call_tool(params):
    name = params.get("name")
    tool = TOOL_INDEX.get(name)
    if not tool:
        return {"content": [{"type": "text", "text": "Unknown tool '%s'." % name}], "isError": True}
    args = params.get("arguments") or {}
    t0 = time.time()
    try:
        out = tool["fn"](args)
        extra = []
        if isinstance(out, tuple):
            out, img = out
            extra = [img]
        res = {"content": [{"type": "text", "text": json.dumps(out)}] + extra, "isError": False}
        status = "ok"
    except ToolError as e:
        res = {"content": [{"type": "text", "text": str(e)}], "isError": True}
        status = "error: " + type(e).__name__
    except Exception:  # noqa: BLE001 - never leak internals or credentials to the client
        traceback.print_exc(file=sys.stderr)
        res = {"content": [{"type": "text", "text": "Unexpected error in the connector. Check its log."}],
               "isError": True}
        status = "crash"
    sys.stderr.write("tool=%s %s %dms\n" % (name, status, (time.time() - t0) * 1000))
    return res


# --------------------------------------------------------------------------- MCP / JSON-RPC
SUPPORTED_PROTOCOLS = ["2025-06-18", "2025-03-26", "2024-11-05"]
INSTRUCTIONS = ("Search S&S Activewear and SanMar blank garments, fetch flat color photos, and read size charts "
                "(flat chest width, body length) so artwork can be placed true to scale.")


def handle_rpc(msg):
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
    method, mid = msg.get("method"), msg.get("id")
    if method is None:  # a response from the client; nothing to do
        return None
    params = msg.get("params") or {}
    if "id" not in msg:  # notification
        return None
    try:
        if method == "initialize":
            want = params.get("protocolVersion")
            result = {"protocolVersion": want if want in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0],
                      "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": "mockup-catalog", "version": VERSION},
                      "instructions": INSTRUCTIONS}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": PUBLIC_TOOLS}
        elif method == "tools/call":
            result = call_tool(params)
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "Method not found"}}
    except Exception:  # noqa: BLE001
        traceback.print_exc(file=sys.stderr)
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": "Internal error"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "MockupCatalog/" + VERSION

    def log_message(self, *a):  # the request line contains the secret path; never log it
        pass

    def _send(self, code, body=b"", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _authorized(self):
        path = self.path.split("?", 1)[0]
        parts = path.strip("/").split("/")
        return (len(parts) == 2 and parts[0] == "mcp"
                and hmac.compare_digest(urllib.parse.unquote(parts[1]).encode(), CFG["secret"].encode()))

    def do_HEAD(self):
        if portal is not None and portal.handle(self):
            return
        self._send(404)

    def do_GET(self):
        if portal is not None and portal.handle(self):
            return
        if self.path == "/health":
            return self._send(200, b'{"ok":true}')
        if self._authorized():
            return self._send(405, b'{"error":"POST only"}', {"Allow": "POST"})
        self._send(404)

    def do_DELETE(self):
        self._send(405 if self._authorized() else 404, b"", {"Allow": "POST"})

    def do_POST(self):
        if portal is not None and portal.handle(self):
            return
        if not self._authorized():
            return self._send(404)
        _REQ_BASE["url"] = portal.base_url(self) if portal is not None else ""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > 16_000_000:
            return self._send(400, b'{"error":"bad length"}')
        raw = self.rfile.read(n)
        try:
            msg = json.loads(raw)
        except ValueError:
            return self._send(400, json.dumps({"jsonrpc": "2.0", "id": None,
                                               "error": {"code": -32700, "message": "Parse error"}}).encode())
        batch = isinstance(msg, list)
        out = [r for r in (handle_rpc(m) for m in (msg if batch else [msg])) if r is not None]
        if not out:
            return self._send(202)
        self._send(200, json.dumps(out if batch else out[0]).encode())


def main():
    if len(CFG["secret"]) < 24:
        sys.exit("CONNECTOR_SECRET must be set to a random string of at least 24 characters.\n"
                 "Make one with:  python3 -c \"import secrets; print(secrets.token_urlsafe(32))\"")
    srv = ThreadingHTTPServer((CFG["host"], CFG["port"]), Handler)
    srv.daemon_threads = True
    sys.stderr.write("Mockup Catalog %s listening on %s:%d\n  S&S: %s   SanMar: %s   SanMar spec sheets (pdftotext): %s\n"
                     "  MCP endpoint path: /mcp/<CONNECTOR_SECRET>\n" % (
                         VERSION, CFG["host"], CFG["port"], "configured" if ss_configured() else "not configured",
                         "configured" if sm_configured() else "not configured",
                         "yes" if shutil.which("pdftotext") else "no"))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
