"""
Privacy URL Checker (footer only)
---------------------------------
For each site, this script:
  1. Opens the site and follows redirects (records the final URL + HTTP status)
  2. Finds the page footer (<footer>, role="contentinfo", or id/class containing "footer")
  3. Lists the privacy-related links in the footer (e.g., "Privacy Policy", "Privacy Notice",
     "Online Privacy Statement", "Privacidad")
  4. If no privacy link is in the footer, it checks the rest of the page and marks it
     clearly as "NOT in footer" so you know it's not a footer match

Output: privacy_urls_results.xlsx (and the same results printed in the terminal)

Setup (one time):
    pip install requests beautifulsoup4 openpyxl
Optional (for sites whose footer is built by JavaScript):
    pip install playwright
    playwright install chromium

Run:
    python privacy_url_checker.py
"""

import re
import time
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment

SITES = """
https://828attheyard.com
https://arenacrossinggaragevalidations.com
https://arenadistrictapartments.com
https://arenadistrictdora.com
https://arenadistrictparking.com
https://azsmartsave.com
https://centennialonhigh.com
https://centennialonhighapartments.com
https://cityofgoldenrp.com
https://cityofseattledeferredcomp.com
https://cityofvancouverdcp.com
https://clappetitedirectory.com
https://columbusdowntownapartments.com
https://deferredcompensation.com
https://farmagentresource.com
https://fresno457transition.com
https://grandviewyardapartments.com
https://jeromevillagemarket.com
https://marylanddc.com
https://masshousingdc.info
https://merced457.com
https://myannexus401k.com
https://mylosscontrolservicesmembers.com
https://mynsightonline.com
https://mynsightonlinemembers.com
https://nationaldeferred.com
https://nationwide.insurance
https://nationwideaap.com
https://nationwidearena.com
https://nationwidecommercialcenter.com
https://nationwidefunds.com
https://nationwidepensiontransfer.com
https://neilavenuegaragevalidations.com
https://newtonma457.com
https://nfs.com
https://nrsespanol.com
https://nrsretire.com
https://nrsservicecenter.com
https://nwfarmsignup.com
https://nwsignup.com
https://retireinbmore.com
https://sbcity457.com
https://solanocountydcp.com
https://southshore-commons.com
https://sppforu.com
https://thecentennialonhigh.com
https://theclc.org
https://upfrontincbus.com
https://utahcountyretirement.com
https://waynecountydc.com
""".split()

OUTPUT_FILE = "privacy_urls_results.xlsx"
TIMEOUT = 25
USE_BROWSER_FALLBACK = True   # uses Playwright (if installed) when the plain request finds nothing

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept-Language": "en-US,en;q=0.9",
}

# Words that identify a privacy link (text or URL). Includes Spanish for nrsespanol etc.
PRIVACY_PATTERN = re.compile(r"privacy|privacidad|privacy-policy|privacy-notice", re.I)
# Links that mention privacy but are NOT the privacy policy itself (kept, but ranked lower)
SECONDARY_PATTERN = re.compile(r"choices|do not sell|opt[- ]?out|cookie|settings|preferences|california|ccpa", re.I)


# ---------- helpers ----------
def find_footers(soup):
    """Return all footer-like elements on the page."""
    footers = list(soup.find_all("footer"))
    footers += soup.find_all(attrs={"role": "contentinfo"})
    for el in soup.find_all(True):
        attrs = " ".join([el.get("id") or ""] + (el.get("class") or []))
        if "footer" in attrs.lower():
            footers.append(el)
    # remove duplicates / nested duplicates
    unique = []
    for f in footers:
        if f not in unique and not any(f in u.descendants for u in unique if u is not f):
            unique.append(f)
    return unique


def privacy_links(container, base_url):
    """Return a list of (text, absolute_url) for privacy-related links inside container."""
    found = []
    for a in container.find_all("a", href=True):
        text = " ".join(a.get_text(" ", strip=True).split()) or (a.get("aria-label") or a.get("title") or "")
        href = a["href"].strip()
        if href.startswith(("javascript:", "mailto:", "tel:")) and not PRIVACY_PATTERN.search(text):
            continue
        if PRIVACY_PATTERN.search(text) or PRIVACY_PATTERN.search(href):
            url = urljoin(base_url, href) if not href.startswith("javascript:") else "(javascript link - no URL)"
            if (text, url) not in found:
                found.append((text, url))
    return found


def pick_primary(links):
    """Choose the main privacy policy link (prefer 'privacy policy/notice/statement')."""
    if not links:
        return "", ""
    main = [l for l in links if not SECONDARY_PATTERN.search(l[0])]
    return (main or links)[0]


def analyse_html(html, base_url):
    soup = BeautifulSoup(html, "html.parser")
    footers = find_footers(soup)
    footer_links = []
    for f in footers:
        for l in privacy_links(f, base_url):
            if l not in footer_links:
                footer_links.append(l)
    if footer_links:
        return "Footer", footer_links, bool(footers)
    page_links = privacy_links(soup, base_url)
    if page_links:
        return "NOT in footer (found elsewhere on page)", page_links, bool(footers)
    return "Not found", [], bool(footers)


def fetch_with_browser(url):
    """Render the page with a real browser (for JavaScript-built footers)."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None, None, None
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(user_agent=HEADERS["User-Agent"])
        try:
            resp = page.goto(url, timeout=TIMEOUT * 1000, wait_until="networkidle")
            page.mouse.wheel(0, 20000)          # scroll so lazy footers load
            page.wait_for_timeout(2000)
            return page.content(), page.url, (resp.status if resp else None)
        except Exception:
            return None, None, None
        finally:
            browser.close()


def check_site(url):
    row = {"Site": url, "Final URL (after redirect)": "", "HTTP Status": "",
           "Primary Privacy URL": "", "Privacy Link Text": "", "Where Found": "",
           "All Privacy Links Found": "", "Method": "requests", "Notes": ""}
    html = None
    try:
        r = requests.get(url, headers=HEADERS, timeout=TIMEOUT, allow_redirects=True)
        row["HTTP Status"] = r.status_code
        row["Final URL (after redirect)"] = r.url
        html = r.text
    except requests.exceptions.SSLError:
        try:
            r = requests.get(url, headers=HEADERS, timeout=TIMEOUT, allow_redirects=True, verify=False)
            row["HTTP Status"], row["Final URL (after redirect)"], html = r.status_code, r.url, r.text
            row["Notes"] = "SSL certificate issue. "
        except Exception as e:
            row["Notes"] = f"Error: {type(e).__name__}"
    except Exception as e:
        row["Notes"] = f"Error: {type(e).__name__}"

    where, links, has_footer = ("Not found", [], False)
    if html:
        where, links, has_footer = analyse_html(html, row["Final URL (after redirect)"] or url)

    # Fallback: real browser if nothing found in footer
    if USE_BROWSER_FALLBACK and where != "Footer":
        b_html, b_url, b_status = fetch_with_browser(url)
        if b_html:
            b_where, b_links, b_has_footer = analyse_html(b_html, b_url)
            if b_where == "Footer" or (b_links and not links):
                where, links, has_footer = b_where, b_links, b_has_footer
                row["Method"] = "browser (JavaScript rendered)"
                row["Final URL (after redirect)"] = b_url or row["Final URL (after redirect)"]
                row["HTTP Status"] = b_status or row["HTTP Status"]

    text, primary = pick_primary(links)
    row["Primary Privacy URL"] = primary
    row["Privacy Link Text"] = text
    row["Where Found"] = where
    row["All Privacy Links Found"] = "\n".join(f"{t} -> {u}" for t, u in links)
    if not has_footer and html:
        row["Notes"] += "No footer element detected. "
    final = row["Final URL (after redirect)"]
    if final and urlparse(final).netloc.replace("www.", "") != urlparse(url).netloc.replace("www.", ""):
        row["Notes"] += "Redirects to a different domain. "
    return row


def save_excel(rows):
    wb = Workbook()
    ws = wb.active
    ws.title = "Privacy URLs"
    headers = list(rows[0].keys())
    ws.append(headers)
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="1F4E78")
    fills = {"Footer": "C6EFCE", "Not found": "FFC7CE"}
    for r in rows:
        ws.append([r[h] for h in headers])
        color = fills.get(r["Where Found"], "FFEB9C")
        ws.cell(ws.max_row, headers.index("Where Found") + 1).fill = PatternFill("solid", fgColor=color)
    widths = [40, 45, 12, 60, 30, 32, 80, 22, 40]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[ws.cell(1, i).column_letter].width = w
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")
    ws.freeze_panes = "A2"
    wb.save(OUTPUT_FILE)


def main():
    requests.packages.urllib3.disable_warnings()
    rows = []
    for i, site in enumerate(SITES, 1):
        print(f"[{i}/{len(SITES)}] {site} ...", end=" ", flush=True)
        row = check_site(site)
        rows.append(row)
        print(f"{row['Where Found']} | {row['Primary Privacy URL'] or '-'}")
        time.sleep(0.5)
    save_excel(rows)
    print(f"\nDone. Results saved to {OUTPUT_FILE}")


if __name__ == "__main__":
    main()
