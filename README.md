# Mockup Catalog connector

A small server that gives Claude, and the Mockup Studio page, four things from S&S Activewear and SanMar:
search for a blank style, the flat front/back photo in any color, and the size chart (flat chest width,
body length, sleeve length in inches), and your wholesale price per size for quoting.

Your supplier credentials stay in this server's environment. They are never sent to Claude or to the page.

## What you need

| Supplier | Credentials | Where to get them |
|---|---|---|
| S&S Activewear | account number + API key | your S&S account page (API key section) |
| SanMar | customer number, SanMar.com username, password | web services access has to be turned on by SanMar's integration team first (see "Web Services Integration Guide" on sanmar.com) |

You can configure just one supplier. The other is skipped.

## Run it

```bash
cp .env.example .env        # fill it in; never commit this file
python3 -c "import secrets; print(secrets.token_urlsafe(32))"   # paste as CONNECTOR_SECRET
set -a; . ./.env; set +a
python3 catalog_connector.py
```

No packages to install. For SanMar size charts also install `poppler-utils` (the `pdftotext` command),
which the Dockerfile already does.

Docker: `docker build -t mockup-catalog . && docker run --env-file .env -p 8787:8787 mockup-catalog`

## Put it on the internet

Claude connects from Anthropic's cloud, so `localhost` will not work. You need a public **https** address:

- any host that runs a Dockerfile (Fly.io, Render, Railway, a small VPS behind Caddy or nginx), or
- for a quick trial, a tunnel such as `cloudflared tunnel --url http://localhost:8787`.

SanMar's web service listens on port **8080**, so the machine running this connector must be allowed to
make outbound connections to `ws.sanmar.com:8080`.

## Add it to Claude

Settings → Connectors → Add custom connector

- **Name:** `Mockup Catalog` (the Mockup Studio page looks for exactly this name)
- **URL:** `https://YOUR-HOST/mcp/YOUR-CONNECTOR-SECRET`

No sign-in is needed. The secret in the URL is the password: anyone who has the full URL can search the
catalog using your supplier accounts. To rotate it, change `CONNECTOR_SECRET`, restart, and update the URL.

## Tools

| Tool | What it does |
|---|---|
| `status` | which suppliers are configured |
| `search_styles` | find a style, e.g. `Gildan 64000`. S&S takes free text. SanMar needs the exact style number (`PC61`). A trailing color word (`Gildan 64000 black`) is returned as `color_hint` |
| `get_colors` | colors (with hex for S&S) and sizes of a style |
| `get_photo` | the flat front/back photo for a color, returned as an image |
| `get_size_chart` | inches per size, plus `source` saying where the numbers came from |
| `get_inventory` | units in stock per size for each color (S&S: products endpoint; SanMar: PromoStandards inventory, falling back to SanMar's own inventory service) |
| `get_pricing` | your blank cost per size for one color (S&S: customer / sale / piece price; SanMar: your price / sale / piece price from the product info service) |

## Where the size chart comes from

1. **S&S:** the specs API. Spec names are matched by keyword (chest/width, length, sleeve). Anything it
   did not use is listed in `spec_names_not_used` so you can see what S&S called things.
2. **SanMar:** its API has no measurements, only a link to a spec sheet PDF. The connector reads that PDF's
   text and returns the numbers with a note to double check them.
3. **Fallbacks:** `size_overrides.json` (add your own styles, key is `"brand style"` in lower case), then,
   for SanMar styles, S&S's numbers for the same brand and style number if S&S is configured.

If none of these work, `sizes` comes back empty. It never guesses.

## Good to know

- Photos: S&S returns flat-lay photos. SanMar returns flat photos when it has them, otherwise a model photo
  (flagged `flat: false`), where true-to-scale placement is not reliable.
- Results are cached in memory (15 min to a day) to stay inside SanMar's request guidance and S&S's rate limit.
- Images are only fetched from `ssactivewear.com`, `sanmar.com` and `apparelvideos.com`, and redirects to
  other hosts are refused.

## Customer portal

The same server also hosts a customer portal at `/portal` (see `portal.py`). Customers sign in with an emailed
one-time link, see their quotes, orders and approval sheets, approve art or request changes, change quantities,
and pay by card through Stripe Checkout. BP Shop sends orders with `portal_publish` and pulls customer actions back
with `portal_updates`.

| Setting | What it is |
|---|---|
| `DATABASE_URL` | Render Postgres Internal Database URL |
| `STRIPE_SECRET_KEY` | `sk_test_…` while testing, `sk_live_…` for real payments |
| `GMAIL_ADDRESS` / `GMAIL_APP_PASSWORD` | the Gmail account and app password that send sign-in links |
| `PORTAL_URL` | optional, e.g. `https://portal.bpprintingmo.com`; otherwise the request's host is used |


## Shop tools (v0.5.0)
- `ss_order`: sends a purchase order's blanks to S&S Activewear. Test mode is the default (S&S creates the order and cancels it right away, so stock and prices are checked but nothing ships). Your S&S account must be allowed to order through the API; ask your S&S rep if the test returns a 401/403.
- `portal_publish` now takes `notify_kind`: `review` (default), `ready` (ready for pickup), `reminder` (balance due) or `approval` (proof still waiting). The email goes out from the Gmail address already set up for the portal.
