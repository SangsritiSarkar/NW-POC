"""
CMP checker for yellow-highlighted URLs.

Reads column A of the workbook. Only rows where the column A cell is
highlighted yellow (#FFFF00) are checked. Each URL is opened in a real
Chromium browser, and the script looks for:

  OneTrust  : otSDKStub.js / otBannerSdk.js / cdn.cookielaw.org / cookiepro,
              window.OneTrust, #onetrust-consent-sdk, OptanonConsent cookie
  TrustArc  : consent.trustarc.com / consent.truste.com,
              window.truste, #teconsent / #truste-consent-track, notice_* cookies
  CookieYes : cdn-cookieyes.com / cookieyes script,
              window.getCkyConsent, .cky-consent-container, cookieyes-consent cookie

Both the page HTML <script> tags and all network requests are checked, so
CMP scripts loaded later through GTM are also caught.

Setup (one time):
    pip install playwright openpyxl
    python -m playwright install chromium

Run:
    python cmp_check.py "latest client 340 domains - CMP and GTM rechecked.xlsx"

Output: a new file "<input name> - CMP script check.xlsx" with new columns
added after the last used column. The original file is not changed.
"""

import asyncio
import sys
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.styles import Font, PatternFill, Alignment
from playwright.async_api import async_playwright

# ---------------- Settings you can change ----------------
SHEET_NAME = None          # None = first sheet
URL_COLUMN = 1             # Column A
HEADER_ROW = 3             # Row with the "URL" header
YELLOW = "FFFF00"
PAGE_TIMEOUT_MS = 45000    # max time to load a page
EXTRA_WAIT_MS = 6000       # wait after load so GTM can inject CMP scripts
PARALLEL_TABS = 4          # how many sites to check at the same time
HEADLESS = True            # set False to watch the browser
# ---------------------------------------------------------

SIGNATURES = {
    "OneTrust": ["otsdkstub", "otbannersdk", "cdn.cookielaw.org",
                 "optanon.blob.core.windows.net", "cookiepro.com", "otautoblock"],
    "TrustArc": ["consent.trustarc.com", "consent.truste.com",
                 "consent-pref.trustarc.com", "trustarc.mgr.consensu.org"],
    "CookieYes": ["cdn-cookieyes.com", "cookieyes.com", "cookie-law-info"],
}

JS_CHECK = """
() => ({
  OneTrust: {
    global: typeof window.OneTrust !== 'undefined' || typeof window.Optanon !== 'undefined',
    dom: !!document.querySelector('#onetrust-consent-sdk, #onetrust-banner-sdk, .optanon-alert-box-wrapper')
  },
  TrustArc: {
    global: typeof window.truste !== 'undefined',
    dom: !!document.querySelector('#teconsent, #truste-consent-track, #consent_blackbar, .truste_box_overlay')
  },
  CookieYes: {
    global: typeof window.getCkyConsent === 'function' || typeof window.cookieyes !== 'undefined',
    dom: !!document.querySelector('.cky-consent-container, #cookie-law-info-bar')
  },
  scripts: Array.from(document.scripts).map(s => s.src || '').filter(Boolean)
})
"""

COOKIE_SIGNS = {
    "OneTrust": ["optanonconsent", "optanonalertboxclosed"],
    "TrustArc": ["notice_behavior", "notice_gdpr_prefs", "taconsentid", "notice_preferences"],
    "CookieYes": ["cookieyes-consent"],
}


def is_yellow(cell):
    fill = cell.fill
    if fill is None or fill.fill_type != "solid":
        return False
    rgb = fill.fgColor.rgb if fill.fgColor is not None else None
    return isinstance(rgb, str) and rgb.upper().endswith(YELLOW)


def normalize(url):
    url = str(url).strip()
    if not url:
        return None
    if not url.lower().startswith(("http://", "https://")):
        url = "https://" + url
    return url


async def check_site(context, url):
    result = {"final_url": "", "status": "", "error": "",
              "OneTrust": [], "TrustArc": [], "CookieYes": []}
    requests_seen = []
    page = await context.new_page()
    page.on("request", lambda r: requests_seen.append(r.url))
    try:
        resp = await page.goto(url, timeout=PAGE_TIMEOUT_MS, wait_until="domcontentloaded")
        result["status"] = resp.status if resp else ""
        try:
            await page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        await page.wait_for_timeout(EXTRA_WAIT_MS)
        result["final_url"] = page.url

        js = await page.evaluate(JS_CHECK)
        all_urls = [u.lower() for u in requests_seen + js["scripts"]]
        cookies = [c["name"].lower() for c in await context.cookies()]

        for cmp_name, sigs in SIGNATURES.items():
            hits = sorted({s for s in sigs for u in all_urls if s in u})
            if hits:
                result[cmp_name].append("script: " + ", ".join(hits))
            if js[cmp_name]["global"]:
                result[cmp_name].append("JS object")
            if js[cmp_name]["dom"]:
                result[cmp_name].append("banner element")
            ck = [c for c in COOKIE_SIGNS[cmp_name] if c in cookies]
            if ck:
                result[cmp_name].append("cookie: " + ", ".join(ck))
    except Exception as e:
        result["error"] = str(e).splitlines()[0][:200]
    finally:
        await page.close()
    return result


async def run(rows):
    results = {}
    sem = asyncio.Semaphore(PARALLEL_TABS)
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=HEADLESS)

        async def worker(row, url):
            async with sem:
                # fresh context per site so cookies do not leak between sites
                ctx = await browser.new_context(
                    user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                "AppleWebKit/537.36 (KHTML, like Gecko) "
                                "Chrome/124.0 Safari/537.36"),
                    ignore_https_errors=True)
                res = await check_site(ctx, url)
                await ctx.close()
                found = [c for c in ("OneTrust", "TrustArc", "CookieYes") if res[c]]
                print(f"Row {row}: {url} -> {', '.join(found) or res['error'] or 'None'}")
                results[row] = res

        await asyncio.gather(*(worker(r, u) for r, u in rows))
        await browser.close()
    return results


def main():
    if len(sys.argv) < 2:
        print('Usage: python cmp_check.py "your workbook.xlsx"')
        sys.exit(1)
    src = Path(sys.argv[1])
    wb = load_workbook(src)
    ws = wb[SHEET_NAME] if SHEET_NAME else wb.worksheets[0]

    rows = []
    for r in range(HEADER_ROW + 1, ws.max_row + 1):
        cell = ws.cell(row=r, column=URL_COLUMN)
        if cell.value and is_yellow(cell):
            url = normalize(cell.value)
            if url:
                rows.append((r, url))
    print(f"Found {len(rows)} yellow-highlighted URLs to check.\n")
    if not rows:
        return

    results = asyncio.run(run(rows))

    # Write results into new columns after the last used column
    start = ws.max_column + 1
    headers = ["OneTrust (otSDKStub etc.)", "TrustArc", "CookieYes",
               "CMP Detected (Script Check)", "Evidence", "Final URL",
               "HTTP Status", "Error"]
    head_fill = PatternFill("solid", fgColor="4472C4")
    for i, h in enumerate(headers):
        c = ws.cell(row=HEADER_ROW, column=start + i, value=h)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = head_fill
        c.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")

    for row, res in results.items():
        found = [c for c in ("OneTrust", "TrustArc", "CookieYes") if res[c]]
        if res["error"]:
            cmp_text = "Could not load"
        else:
            cmp_text = "; ".join(found) if found else "None detected"
        evidence = " | ".join(f"{c}: {', '.join(res[c])}" for c in found)
        values = ["Yes" if res["OneTrust"] else "No",
                  "Yes" if res["TrustArc"] else "No",
                  "Yes" if res["CookieYes"] else "No",
                  cmp_text, evidence, res["final_url"], res["status"], res["error"]]
        if res["error"]:
            values[:3] = ["", "", ""]
        for i, v in enumerate(values):
            c = ws.cell(row=row, column=start + i, value=v)
            c.alignment = Alignment(wrap_text=True, vertical="top")

    for i in range(len(headers)):
        ws.column_dimensions[ws.cell(row=HEADER_ROW, column=start + i).column_letter].width = 28

    out = src.with_name(src.stem + " - CMP script check.xlsx")
    wb.save(out)
    print(f"\nDone. Saved: {out}")


if __name__ == "__main__":
    main()
