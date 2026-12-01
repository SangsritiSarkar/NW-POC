"""
GTM Container Checker
---------------------
Reads every URL from column A of the Excel sheet, opens each site in a real
(headless) Chromium browser, and records which Google Tag Manager container(s)
the page loads.

How GTM is detected (strongest evidence first):
  1. Network  - a request to gtm.js?id=GTM-XXXX (any host, so server-side /
                first-party GTM hosts are also caught)
  2. JS object - keys of window.google_tag_manager that start with "GTM-"
  3. HTML      - "GTM-XXXX" text in the final page source (e.g. noscript iframe)

It also records Google tag / GA4 / Ads IDs (G-, AW-, DC-) loaded via gtag.js,
the host that served gtm.js, whether the site redirects and to which URL
(with the full redirect chain), and the HTTP status.

Output: a NEW Excel file (the original is not changed) with extra columns
added to the right of the existing data.

Setup (one time):
    pip install playwright openpyxl
    python -m playwright install chromium

Run:
    python gtm_container_check.py
"""

import asyncio
import re
from urllib.parse import urlparse, parse_qs

from openpyxl import load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from playwright.async_api import async_playwright

# ======================= SETTINGS (edit if needed) =======================
INPUT_FILE = "latest client 340 domains - CMP and GTM rechecked_2- CMP script check.xlsx"
OUTPUT_FILE = "latest client 340 domains - GTM container check.xlsx"
SHEET_NAME = "List of Scanned Domains (2)"
URL_COLUMN = "A"
HEADER_ROW = 3            # row that holds the column headings
FIRST_DATA_ROW = 4        # first row with a URL

CONCURRENCY = 5           # how many sites to check at the same time
PAGE_TIMEOUT_MS = 45000   # max time to wait for a page to load
EXTRA_WAIT_MS = 6000      # extra wait after load so GTM can fire
SAVE_EVERY = 25           # save progress to the output file every N sites
# =========================================================================

GTM_ID_RE = re.compile(r"\bGTM-[A-Z0-9]{4,10}\b")
GTAG_ID_RE = re.compile(r"\b(?:G|AW|DC)-[A-Z0-9]{6,12}\b")

NEW_HEADERS = [
    "GTM Container(s) (Script Check)",
    "GTM Evidence",
    "GTM Served From (Host)",
    "Google Tag / GA4 / Ads IDs",
    "Redirected?",
    "Redirects To (Final URL)",
    "Redirect Type",
    "Redirect Chain",
    "GTM Check - HTTP Status",
    "GTM Check - Error",
]


def normalize_url(raw):
    """Clean the cell value and add https:// if it is missing."""
    if raw is None:
        return None
    url = str(raw).strip()
    if not url or "." not in url:          # skips blanks / junk like "a"
        return None
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    return url


def same_url(a, b):
    """Compare URLs ignoring host case and a trailing slash."""
    pa, pb = urlparse(a), urlparse(b)
    return (pa.scheme, pa.netloc.lower(), pa.path.rstrip("/"), pa.query) == \
           (pb.scheme, pb.netloc.lower(), pb.path.rstrip("/"), pb.query)


def redirect_info(r):
    """Return (Redirected?, Redirects To, Redirect Type, Redirect Chain)."""
    final = r["final_url"]
    if not final:
        return ("Could not verify", "", "", "")
    if same_url(r["start_url"], final):
        return ("No", "", "", "")
    chain = r["chain"] or [r["start_url"], final]
    js = not same_url(chain[-1], final) or (len(chain) >= 2 and not r["http_redirect"]) \
        or (r["http_redirect"] and len(chain) > 1 and not same_url(chain[-1], final))
    if r["http_redirect"] and not js:
        rtype = "HTTP (3xx)"
    elif r["http_redirect"]:
        rtype = "HTTP (3xx) + JavaScript/meta"
    else:
        rtype = "JavaScript/meta refresh"
    if not same_url(chain[-1], final):
        chain = chain + [final]
    return ("Yes", final, rtype, "  ->  ".join(chain))


def ids_from_request_url(req_url):
    """Return (gtm_ids, gtag_ids, host) found in a single network request URL."""
    gtm, gtag = set(), set()
    parsed = urlparse(req_url)
    path = parsed.path.lower()
    query = parse_qs(parsed.query)
    ids = query.get("id", []) + query.get("tid", [])
    if path.endswith("/gtm.js") or path.endswith("/ns.html"):
        gtm.update(i for i in ids if i.upper().startswith("GTM-"))
    if path.endswith("/gtag/js"):
        for i in ids:
            if i.upper().startswith("GTM-"):
                gtm.add(i)
            elif GTAG_ID_RE.fullmatch(i.upper()):
                gtag.add(i)
    return gtm, gtag, parsed.netloc


async def check_one(browser, url):
    result = {
        "gtm": set(), "gtag": set(), "hosts": set(), "evidence": [],
        "final_url": "", "status": "", "error": "",
        "start_url": url, "chain": [], "http_redirect": False,
    }
    net_gtm = set()

    context = await browser.new_context(
        ignore_https_errors=True,
        user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    )
    page = await context.new_page()

    def on_request(request):
        gtm, gtag, host = ids_from_request_url(request.url)
        if gtm:
            net_gtm.update(gtm)
            result["hosts"].add(host)
        result["gtag"].update(gtag)

    page.on("request", on_request)

    try:
        response = None
        try:
            response = await page.goto(url, wait_until="load", timeout=PAGE_TIMEOUT_MS)
        except Exception as first_err:
            # retry once with a lighter wait condition
            try:
                response = await page.goto(url, wait_until="domcontentloaded",
                                           timeout=PAGE_TIMEOUT_MS)
            except Exception:
                raise first_err

        # HTTP (3xx) redirect chain
        if response is not None:
            hops, req = [], response.request
            while req is not None:
                hops.append(req.url)
                req = req.redirected_from
            hops.reverse()
            result["chain"] = hops
            result["http_redirect"] = len(hops) > 1

        await page.wait_for_timeout(EXTRA_WAIT_MS)
        result["final_url"] = page.url
        # JavaScript / meta-refresh redirect that happened after load
        if result["chain"] and same_url(result["chain"][-1], page.url) is False:
            result["chain"].append(page.url)
        result["status"] = response.status if response else ""

        # 2. JS object
        try:
            js_keys = await page.evaluate(
                "() => Object.keys(window.google_tag_manager || {})")
        except Exception:
            js_keys = []
        js_gtm = {k for k in js_keys if k.upper().startswith("GTM-")}
        result["gtag"].update(k for k in js_keys if GTAG_ID_RE.fullmatch(k.upper()))

        # 3. HTML source
        try:
            html = await page.content()
        except Exception:
            html = ""
        html_gtm = set(GTM_ID_RE.findall(html))

        result["gtm"] = net_gtm | js_gtm | html_gtm
        if net_gtm:
            result["evidence"].append("Network: gtm.js loaded (" + ", ".join(sorted(net_gtm)) + ")")
        if js_gtm:
            result["evidence"].append("JS object: google_tag_manager (" + ", ".join(sorted(js_gtm)) + ")")
        if html_gtm:
            result["evidence"].append("HTML source (" + ", ".join(sorted(html_gtm)) + ")")

    except Exception as e:
        result["error"] = str(e).splitlines()[0][:300]
        try:
            result["final_url"] = page.url if page.url != "about:blank" else ""
        except Exception:
            pass
    finally:
        await context.close()

    return result


def format_result(r):
    if r["error"] and not r["gtm"]:
        gtm_text = "Could not load"
    elif r["gtm"]:
        gtm_text = ", ".join(sorted(r["gtm"]))
    else:
        gtm_text = "No GTM detected"
    return [
        gtm_text,
        " | ".join(r["evidence"]),
        ", ".join(sorted(r["hosts"])),
        ", ".join(sorted(r["gtag"])),
        *redirect_info(r),
        r["status"],
        r["error"],
    ]


async def main():
    wb = load_workbook(INPUT_FILE)
    ws = wb[SHEET_NAME]

    # Put new columns right after the last used column in the header row
    last_col = max(c.column for c in ws[HEADER_ROW] if c.value not in (None, ""))
    start_col = last_col + 1
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="4472C4")
    for i, name in enumerate(NEW_HEADERS):
        cell = ws.cell(row=HEADER_ROW, column=start_col + i, value=name)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[cell.column_letter].width = 35

    # Collect rows to check
    jobs = []
    for row in range(FIRST_DATA_ROW, ws.max_row + 1):
        url = normalize_url(ws[f"{URL_COLUMN}{row}"].value)
        if url:
            jobs.append((row, url))
    print(f"Found {len(jobs)} URLs to check.\n")

    sem = asyncio.Semaphore(CONCURRENCY)
    done = 0

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)

        async def worker(row, url):
            nonlocal done
            async with sem:
                r = await check_one(browser, url)
            values = format_result(r)
            for i, v in enumerate(values):
                c = ws.cell(row=row, column=start_col + i, value=v)
                c.alignment = Alignment(vertical="top", wrap_text=True)
            done += 1
            redir = f" | redirects to {values[5]}" if values[4] == "Yes" else ""
            print(f"[{done}/{len(jobs)}] Row {row}: {url} -> {values[0]}{redir}")
            if done % SAVE_EVERY == 0:
                wb.save(OUTPUT_FILE)

        await asyncio.gather(*(worker(row, url) for row, url in jobs))
        await browser.close()

    wb.save(OUTPUT_FILE)
    print(f"\nDone. Results saved to: {OUTPUT_FILE}")


if __name__ == "__main__":
    asyncio.run(main())
