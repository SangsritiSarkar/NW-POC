"""
Site Privacy Audit
------------------
Reads the URL list from "URL List.xlsx" (sheet "OT.Priv Cross Reference") and, for every row,
opens the site in a real (headless) Chrome browser and records:

  - HTTP status (first response + final response)
  - Redirects (whether redirected, full redirect chain, final URL)
  - OneTrust script(s) in use + OneTrust domain-script ID
  - GTM container ID(s)  (checked on the FINAL page, i.e. after any redirect)
  - Privacy links in the footer
  - Privacy links in the cookie banner / preference center

Output: Site_Privacy_Audit_<date>.xlsx  (same row order as the input sheet)

Setup (one time):
    pip install playwright openpyxl
    python -m playwright install --with-deps chromium

Run:
    python site_privacy_audit.py
"""

import re
import sys
import time
from datetime import datetime
from urllib.parse import urlparse

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

# ------------------------------------------------------------------ SETTINGS
INPUT_FILE = "URL List.xlsx"
SHEET_NAME = "OT.Priv Cross Reference"
HOST_COL = "Normalized Host"      # column A
URL_COL = "Privado URL"           # column B (used first if filled, otherwise https://<host>)
OUTPUT_FILE = f"Site_Privacy_Audit_{datetime.now():%Y-%m-%d_%H%M}.xlsx"

PAGE_TIMEOUT_MS = 45000   # max time to load a page
SETTLE_WAIT_MS = 6000     # extra wait so the cookie banner / GTM can load
# ---------------------------------------------------------------------------

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# Words that identify a "privacy" type link (several languages, since some sites are JP/KR)
PRIVACY_KEYWORDS = [
    "privacy", "cookie", "do not sell", "do-not-sell", "your choices", "opt-out", "opt out",
    "data protection", "personal information", "consumer health",
    "datenschutz", "privacidad", "confidentialit", "privacità",
    "プライバシー", "個人情報", "クッキー", "개인정보", "쿠키", "隐私", "私隱", "隱私",
]

OT_PATTERN = re.compile(r"(cookielaw\.org|onetrust\.com|otSDKStub|otBannerSdk|optanon)", re.I)
GTM_PATTERN = re.compile(r"\bGTM-[A-Z0-9]{4,10}\b")

# JavaScript run inside the page to collect everything from the DOM
PAGE_JS = r"""
(keywords) => {
  const isPrivacy = (a) => {
    const t = ((a.innerText || a.textContent || '') + ' ' + (a.getAttribute('href') || '') +
               ' ' + (a.getAttribute('aria-label') || '')).toLowerCase();
    return keywords.some(k => t.includes(k));
  };
  const linkInfo = (a) => {
    const raw = (a.getAttribute('href') || '').trim();
    const noUrl = !raw || raw === '#' || raw.toLowerCase().startsWith('javascript');
    return {
      text: (a.innerText || a.textContent || a.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim(),
      href: noUrl ? '(no URL - button/link opens settings)' : a.href
    };
  };

  // ---- OneTrust scripts
  const otScripts = [];
  let domainScript = '';
  document.querySelectorAll('script').forEach(s => {
    const src = s.src || '';
    if (/cookielaw\.org|onetrust|otSDKStub|otBannerSdk|optanon/i.test(src)) {
      otScripts.push(src);
      const ds = s.getAttribute('data-domain-script');
      if (ds && !domainScript) domainScript = ds;
    }
  });

  // ---- GTM containers from the page itself
  const gtm = new Set();
  try { Object.keys(window.google_tag_manager || {}).forEach(k => { if (/^GTM-/.test(k)) gtm.add(k); }); } catch (e) {}
  const html = document.documentElement.outerHTML;
  (html.match(/GTM-[A-Z0-9]{4,10}/g) || []).forEach(g => gtm.add(g));

  // ---- Cookie banner / preference center links
  const bannerSelectors = [
    '#onetrust-banner-sdk', '#onetrust-pc-sdk', '#onetrust-consent-sdk', '.otFlat', '.otPcCenter',
    '#ot-sdk-cookie-policy',
    '[id*="cookie-banner" i]', '[class*="cookie-banner" i]', '[id*="cookieconsent" i]',
    '[class*="cookieconsent" i]', '[id*="consent-banner" i]', '[class*="consent-banner" i]',
    '#CybotCookiebotDialog', '#truste-consent-track', '#usercentrics-root'
  ];
  const bannerEls = [];
  bannerSelectors.forEach(sel => { try { document.querySelectorAll(sel).forEach(e => bannerEls.push(e)); } catch (e) {} });
  const inBanner = (el) => bannerEls.some(b => b.contains(el));

  const bannerLinks = [];
  bannerEls.forEach(b => b.querySelectorAll('a[href]').forEach(a => {
    const h = (a.getAttribute('href') || '').trim();
    if (!h || h === '#' || h.startsWith('javascript')) return;
    if (/onetrust\.com\/(products|privacy)|cookiepro\.com/i.test(h)) return; // "Powered by OneTrust" link
    bannerLinks.push(linkInfo(a));
  }));
  const bannerFound = bannerEls.length > 0;

  // ---- Footer links
  const footerSel = 'footer, [role="contentinfo"], #footer, .footer, [id*="footer" i], [class*="footer" i]';
  const footers = Array.from(document.querySelectorAll(footerSel)).filter(f => !inBanner(f));
  let footerLinks = [];
  let footerSource = 'footer';
  footers.forEach(f => f.querySelectorAll('a').forEach(a => { if (!inBanner(a) && isPrivacy(a)) footerLinks.push(linkInfo(a)); }));

  // Fallback: no footer element found -> privacy links anywhere on the page (outside banner)
  if (footerLinks.length === 0) {
    footerSource = footers.length ? 'footer (no privacy link) -> page' : 'no footer element -> page';
    document.querySelectorAll('a').forEach(a => { if (!inBanner(a) && isPrivacy(a)) footerLinks.push(linkInfo(a)); });
  }

  return {
    otScripts, domainScript, gtm: Array.from(gtm), bannerLinks, bannerFound,
    footerLinks, footerSource, footerFound: footers.length > 0, title: document.title
  };
}
"""


def read_input():
    wb = load_workbook(INPUT_FILE, read_only=True, data_only=True)
    ws = wb[SHEET_NAME] if SHEET_NAME in wb.sheetnames else wb.worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    header = [str(h).strip() if h else "" for h in rows[0]]
    host_i = header.index(HOST_COL) if HOST_COL in header else 0
    url_i = header.index(URL_COL) if URL_COL in header else None

    items = []
    for r in rows[1:]:
        host = str(r[host_i]).strip() if r[host_i] else ""
        url = str(r[url_i]).strip() if (url_i is not None and r[url_i]) else ""
        if not host and not url:
            continue
        if not url:
            url = "https://" + host
        elif not url.lower().startswith("http"):
            url = "https://" + url
        items.append({"host": host, "url": url})
    return items


def dedupe_links(links):
    seen, out = set(), []
    for l in links:
        key = (l["text"] + "|" + l["href"].rstrip("/")).lower()
        if key and key not in seen:
            seen.add(key)
            out.append(f'{l["text"] or "(no text)"} | {l["href"]}')
    return "\n".join(out)


def audit_site(context, url):
    result = {
        "Initial HTTP Status": "", "Final HTTP Status": "", "Redirected?": "", "Redirect Chain": "",
        "Final URL": "", "OneTrust Present?": "", "OT Script URL(s)": "", "OT Domain Script ID": "",
        "GTM Container(s)": "", "Footer Privacy Links": "", "Footer Link Source": "",
        "Cookie Banner Found?": "", "Cookie Banner Privacy Links": "", "Error / Notes": "",
    }
    page = context.new_page()
    network_urls = []
    page.on("request", lambda req: network_urls.append(req.url))
    nav_responses = []  # main-frame page loads (to catch status after JS/meta redirects)
    page.on("response", lambda r: nav_responses.append(r)
            if r.request.is_navigation_request() and r.frame == page.main_frame else None)

    try:
        response = None
        tried = [url]
        try:
            response = page.goto(url, timeout=PAGE_TIMEOUT_MS, wait_until="domcontentloaded")
        except Exception as e:
            # If https fails, try http://
            if url.startswith("https://"):
                alt = "http://" + url[len("https://"):]
                tried.append(alt)
                response = page.goto(alt, timeout=PAGE_TIMEOUT_MS, wait_until="domcontentloaded")
                result["Error / Notes"] = f"https failed ({type(e).__name__}); loaded via http"
            else:
                raise

        # let banner, GTM etc. load
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except PWTimeout:
            pass
        page.wait_for_timeout(SETTLE_WAIT_MS)

        # ---- HTTP status + redirect chain (server-side redirects)
        chain = []
        if response:
            req = response.request
            hops = []
            while req is not None:
                hops.append(req)
                req = req.redirected_from
            hops.reverse()
            for h in hops:
                r = h.response()
                chain.append(f"{r.status if r else '?'} {h.url}")
            first = hops[0].response()
            result["Initial HTTP Status"] = first.status if first else ""
            result["Final HTTP Status"] = nav_responses[-1].status if nav_responses else response.status

        final_url = page.url  # includes JS / meta-refresh redirects
        if chain and chain[-1].split(" ", 1)[1].rstrip("/") != final_url.rstrip("/"):
            last = nav_responses[-1].status if nav_responses else "?"
            chain.append(f"{last} (JS/meta redirect) {final_url}")
        result["Redirect Chain"] = "\n".join(chain)
        result["Final URL"] = final_url

        def norm(u):
            p = urlparse(u)
            return (p.netloc.lower().removeprefix("www."), p.path.rstrip("/"))
        result["Redirected?"] = "Yes" if norm(final_url) != norm(tried[-1]) else "No"

        # ---- DOM checks
        data = page.evaluate(PAGE_JS, PRIVACY_KEYWORDS)

        # OneTrust (DOM scripts + network requests)
        ot_urls = list(dict.fromkeys(data["otScripts"] +
                                     [u for u in network_urls if OT_PATTERN.search(u) and u.endswith(".js")]))
        domain_id = data["domainScript"]
        if not domain_id:  # try to read ID from network URL e.g. /consent/<id>/...
            for u in network_urls:
                m = re.search(r"cookielaw\.org/consent/([0-9a-f\-]{36}(?:-test)?)", u, re.I)
                if m:
                    domain_id = m.group(1)
                    break
        result["OneTrust Present?"] = "Yes" if (ot_urls or domain_id) else "No"
        result["OT Script URL(s)"] = "\n".join(ot_urls)
        result["OT Domain Script ID"] = domain_id

        # GTM (DOM + network)
        gtm = set(data["gtm"])
        for u in network_urls:
            if "googletagmanager.com" in u:
                gtm.update(GTM_PATTERN.findall(u))
        result["GTM Container(s)"] = ", ".join(sorted(gtm))

        # Links
        result["Footer Privacy Links"] = dedupe_links(data["footerLinks"])
        result["Footer Link Source"] = data["footerSource"]
        result["Cookie Banner Found?"] = "Yes" if data["bannerFound"] else "No"
        result["Cookie Banner Privacy Links"] = dedupe_links(data["bannerLinks"])

    except Exception as e:
        msg = str(e).splitlines()[0][:250]
        result["Error / Notes"] = (result["Error / Notes"] + " | " if result["Error / Notes"] else "") + \
            f"Did not load: {type(e).__name__}: {msg}"
    finally:
        page.close()
    return result


def write_output(items, results):
    wb = Workbook()
    ws = wb.active
    ws.title = "Site Audit"
    cols = ["#", "Normalized Host", "URL Checked"] + list(results[0].keys())
    ws.append(cols)
    for i, (it, res) in enumerate(zip(items, results), start=1):
        ws.append([i, it["host"], it["url"]] + [res[c] for c in cols[3:]])

    head_fill = PatternFill("solid", fgColor="002060")
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = head_fill
        c.alignment = Alignment(wrap_text=True, vertical="center")
    widths = {"#": 5, "Normalized Host": 32, "URL Checked": 40, "Redirect Chain": 55, "Final URL": 45,
              "OT Script URL(s)": 60, "OT Domain Script ID": 40, "GTM Container(s)": 22,
              "Footer Privacy Links": 60, "Cookie Banner Privacy Links": 60, "Error / Notes": 45,
              "Footer Link Source": 22}
    for idx, name in enumerate(cols, start=1):
        ws.column_dimensions[ws.cell(1, idx).column_letter].width = widths.get(name, 16)
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")
    ws.freeze_panes = "C2"
    ws.auto_filter.ref = ws.dimensions
    wb.save(OUTPUT_FILE)


def main():
    items = read_input()
    print(f"Loaded {len(items)} URLs from '{INPUT_FILE}'")
    results = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        for i, it in enumerate(items, start=1):
            # fresh context per site = no cookies/consent carried over between sites
            context = browser.new_context(user_agent=USER_AGENT, ignore_https_errors=True,
                                          locale="en-US", viewport={"width": 1366, "height": 900})
            start = time.time()
            res = audit_site(context, it["url"])
            context.close()
            results.append(res)
            print(f"[{i}/{len(items)}] {it['url']} -> {res['Final HTTP Status'] or 'ERR'} | "
                  f"OT: {res['OneTrust Present?'] or '-'} | GTM: {res['GTM Container(s)'] or '-'} "
                  f"({time.time() - start:.0f}s)")
        browser.close()
    write_output(items, results)
    print(f"\nDone. Saved: {OUTPUT_FILE}")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        INPUT_FILE = sys.argv[1]
    main()
