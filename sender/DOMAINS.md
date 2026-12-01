# Spare sending-domain ideas for M&M Websites

Checked 2026-11-23 ~3 AM ET. Main domain mnmwebsitesforyou.com is NOT used for cold email.

## How availability was checked
- Verisign's official .com RDAP (`https://rdap.verisign.com/com/v1/domain/<name>`): 404 = no registration record.
  Control check: mnmwebsitesforyou.com returned 200 (registered), so the lookup works.
- DNS: every name below returned NXDOMAIN (dns.google).
- "Unregistered" can still change before purchase, and a registrar may flag a name as premium; the checkout page is final.

| # | Domain | RDAP | DNS | Notes |
|---|---|---|---|---|
| 1 | getmnmwebsites.com | not registered | NXDOMAIN | recommended |
| 2 | trymnmwebsites.com | not registered | NXDOMAIN | recommended |
| 3 | mnmwebsiteshq.com | not registered | NXDOMAIN | recommended |
| 4 | hellomnmwebsites.com | not registered | NXDOMAIN | |
| 5 | meetmnmwebsites.com | not registered | NXDOMAIN | |
| 6 | mnmwebsitesteam.com | not registered | NXDOMAIN | |
| 7 | usemnmwebsites.com | not registered | NXDOMAIN | |
| 8 | mnmwebstudio.com | not registered | NXDOMAIN | brand drifts a little |
| 9 | mnmsites.com | not registered | NXDOMAIN | short; could be worth keeping as a brand domain instead of burning it on cold email |
| 10 | mnmwebsites.com | not registered | NXDOMAIN | closest to the brand. Better to buy it defensively and NOT send cold email from it |

## .com price (from live registrar data, 2026-11-23)
| Registrar | Register | Renew | Source |
|---|---|---|---|
| Porkbun | $11.81/yr | $11.81/yr | Porkbun's official pricing API (api.porkbun.com/api/json/v3/pricing/get); first-year coupon AWESOMENESS = $1 off, one per user |
| Cloudflare Registrar | $10.46/yr | $10.46/yr | cfdomainpricing.com (third-party tracker of Cloudflare's at-cost price, updated 2026-11-22; Cloudflare's own price only shows inside the dashboard). Our notes say legendarydetailingmemphis.com cost $11.17/yr there on 2026-11-18, so expect roughly $10.50–11.20 |
| Namecheap | not checked | | namecheap.com blocked the automated fetch (403) |

Suggestion: register at Cloudflare. M&M already has a Cloudflare account (signed in with
mnmwebsitesforyou@gmail.com), it is at-cost, and DNS for SPF/DKIM/DMARC lives in the same place.
3 domains ≈ $31–34/yr.

## Inbox cost (Google Workspace Business Starter, workspace.google.com/pricing, 2026-11-23)
- $7.00 per user per month listed (page also shows 50% off for the first 3 months, plus tax).
  The page may show the annual-commitment price; month-to-month can be higher, so confirm at checkout.
- 9 users ≈ $63/mo (≈ $31.50/mo during the 3-month promo).
