"""SaaS Pricing and Changelog Monitor.

Fetches public SaaS pricing and changelog pages over lightweight HTTP (no
browser, no paid proxies, no API keys), extracts structured pricing tiers and
recent changelog entries, fingerprints each page, and optionally compares the
result with a previous snapshot to flag changes.

Runs on the Apify platform (pay-per-event charging) and locally without an
Apify token. When the Apify SDK is unavailable, a plain local fallback writes
the same output files under ./storage and ./sample_output.json.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup, Tag

USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/128.0 Safari/537.36")
EVENT_PAGE = "page-monitored"
EVENT_START = "apify-actor-start"
MAX_URLS = 500

MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
MONTH_RE = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
DATE_PATTERNS = [
    (re.compile(rf"\b({MONTH_RE})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(20\d\d)\b", re.I), "mdy"),
    (re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({MONTH_RE})\.?,?\s+(20\d\d)\b", re.I), "dmy"),
    (re.compile(r"\b(20\d\d)-(\d{2})-(\d{2})\b"), "iso"),
    (re.compile(rf"\b({MONTH_RE})\.?\s+(\d{{1,2}})\b(?!,?\s*20\d\d)", re.I), "md"),
]

CURRENCY_SYMBOLS = {"$": "USD", "US$": "USD", "€": "EUR", "£": "GBP", "¥": "JPY", "₹": "INR",
                    "C$": "CAD", "CA$": "CAD", "A$": "AUD", "AU$": "AUD", "R$": "BRL"}
PRICE_RE = re.compile(
    r"(?P<cur>US\$|CA\$|C\$|AU\$|A\$|R\$|USD|EUR|GBP|[$€£¥₹])\s?(?P<amt>\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)"
    r"|(?P<amt2>\d+(?:\.\d{1,2})?)\s?(?P<cur2>USD|EUR|GBP)\b")

PLAN_STOPWORDS = {
    "includes", "includes:", "features", "what's included", "whats included", "compare plans",
    "compare features", "pricing", "plans", "faq", "faqs", "frequently asked questions",
    "navigation menu", "overview", "add-ons", "additional add-ons", "featured add-ons",
    "everything included", "filters", "changelog", "now", "monthly", "yearly", "annual",
    "annually", "billing", "have a question?", "questions?", "support", "resources",
}
CTA_RE = re.compile(
    r"^(try|start|get|buy|sign|continue|choose|contact|talk|request|book|select|upgrade|subscribe|"
    r"create|join|go|let's|lets|purchase|schedule|speak|download)\b", re.I)
BADGE_RE = re.compile(r"\b(recommended|popular|most popular|placeholder|best value|new)\b", re.I)


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7",
        "Accept-Language": "en-US,en;q=0.9",
    })
    return s


def fetch(session: requests.Session, url: str, retries: int = 3, timeout: int = 30) -> tuple[requests.Response | None, str | None]:
    last = None
    for attempt in range(retries):
        try:
            resp = session.get(url, timeout=timeout, allow_redirects=True)
            if resp.status_code < 400:
                return resp, None
            last = f"HTTP {resp.status_code}"
            if resp.status_code in (401, 403, 404, 410):
                # Retry once with a plain client signature before giving up.
                if attempt == 0:
                    try:
                        alt = session.get(url, timeout=timeout, headers={"User-Agent": "MawliiDigital-PricingMonitor/1.0 (+https://mawlii.com)"})
                        if alt.status_code < 400:
                            return alt, None
                    except requests.RequestException:
                        pass
                return resp, last
        except requests.RequestException as exc:
            last = f"{type(exc).__name__}: {exc}"[:300]
        time.sleep(min(2 ** attempt, 6))
    return None, last


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------

def norm(text: str | None) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\u2060", "").replace("\xa0", " ")).strip()


def month_num(token: str) -> int | None:
    return MONTHS.get(token[:3].lower())


def find_date(text: str, default_year: int | None = None) -> tuple[str | None, tuple[int, int] | None]:
    for rx, kind in DATE_PATTERNS:
        m = rx.search(text)
        if not m:
            continue
        try:
            if kind == "mdy":
                mo = month_num(m.group(1)); d = date(int(m.group(3)), mo, int(m.group(2)))
            elif kind == "dmy":
                mo = month_num(m.group(2)); d = date(int(m.group(3)), mo, int(m.group(1)))
            elif kind == "iso":
                d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            else:
                if default_year is None:
                    continue
                mo = month_num(m.group(1)); d = date(default_year, mo, int(m.group(2)))
        except (TypeError, ValueError):
            continue
        return d.isoformat(), m.span()
    return None, None


def parse_amount(amt: str) -> float | int:
    num = float(amt.replace(",", ""))
    return int(num) if num.is_integer() else num


def currency_code(token: str | None) -> str | None:
    if not token:
        return None
    t = token.strip()
    return CURRENCY_SYMBOLS.get(t, t.upper() if len(t) == 3 else None)


# ---------------------------------------------------------------------------
# Pricing tiers
# ---------------------------------------------------------------------------

def _offer_list(node: Any) -> list[dict]:
    out: list[dict] = []
    if isinstance(node, list):
        for n in node:
            out.extend(_offer_list(n))
    elif isinstance(node, dict):
        t = node.get("@type")
        types = t if isinstance(t, list) else [t]
        if "AggregateOffer" in types and node.get("offers"):
            out.extend(_offer_list(node["offers"]))
        elif "Offer" in types:
            out.append(node)
        for key in ("@graph", "hasOfferCatalog", "itemListElement", "itemOffered"):
            if key in node and "Offer" not in types:
                out.extend(_offer_list(node[key]))
    return out


def tiers_from_jsonld(soup: BeautifulSoup) -> list[dict]:
    tiers: list[dict] = []
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string or script.get_text() or ""
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            continue
        for offer in _offer_list(data):
            name = norm(offer.get("name"))
            if not name:
                continue
            spec = offer.get("priceSpecification") if isinstance(offer.get("priceSpecification"), dict) else {}
            price = offer.get("price", spec.get("price"))
            cur = offer.get("priceCurrency") or spec.get("priceCurrency")
            unit = ""
            ref = spec.get("referenceQuantity") if isinstance(spec.get("referenceQuantity"), dict) else {}
            unit = str(ref.get("unitCode") or spec.get("unitText") or spec.get("billingDuration") or "").upper()
            try:
                price_val = parse_amount(str(price)) if price not in (None, "") else None
            except ValueError:
                price_val = None
            tier = {"plan_name": name, "price_monthly": None, "price_annual": None,
                    "currency": currency_code(cur), "billing_note": None, "cta_text": None,
                    "_source": "json-ld"}
            if unit in ("ANN", "YEAR", "YR"):
                tier["price_annual"] = price_val
                tier["billing_note"] = "Listed price is per year"
            else:
                tier["price_monthly"] = price_val
                if unit in ("MON", "MONTH"):
                    tier["billing_note"] = "Listed price is per month"
            tiers.append(tier)
    return dedupe_tiers(tiers)


def _heading_text(h: Tag) -> str:
    return norm(BADGE_RE.sub("", h.get_text(" ", strip=True)))



SUBHEADING_RE = re.compile(r"^(everything\b|includes\b|featured\b|exclusive\b|what'?s included|compare\b)", re.I)
ADDONS_RE = re.compile(r"^(additional add-ons|add-ons)$", re.I)
COMPARE_RE = re.compile(r"^(compare\b|feature comparison|features comparison|plan comparison)", re.I)


def _is_plan_heading(h: Tag) -> bool:
    text = _heading_text(h)
    if not text or len(text) > 32 or len(text.split()) > 4:
        return False
    low = text.lower().rstrip(":")
    if low in PLAN_STOPWORDS or text.endswith("?") or "$" in text:
        return False
    if SUBHEADING_RE.search(text):
        return False
    if text.isupper() and len(text.split()) > 2:
        return False
    if find_date(text)[0]:
        return False
    if h.find_parent(["footer", "nav", "header"]) is not None:
        return False
    return True


def _before_compare_section(soup: BeautifulSoup) -> list[Tag]:
    """Plan cards come before the feature comparison table; ignore headings after it."""
    out: list[Tag] = []
    for h in soup.find_all(["h2", "h3", "h4"]):
        if h.name in ("h2", "h3") and (COMPARE_RE.search(norm(h.get_text(" ", strip=True)))
                                       or ADDONS_RE.search(norm(h.get_text(" ", strip=True)))):
            break
        out.append(h)
    return out


def _card_for(h: Tag, all_headings: list[Tag]) -> Tag:
    """Climb ancestors until the container holds a price, stopping before it swallows another plan heading."""
    node: Tag = h
    best: Tag = h.parent if isinstance(h.parent, Tag) else h
    for _ in range(6):
        parent = node.parent
        if not isinstance(parent, Tag) or parent.name in ("body", "html", "[document]"):
            break
        others = [x for x in parent.find_all(["h2", "h3", "h4"]) if x is not h and x in all_headings]
        if others:
            break
        node = parent
        best = parent
        text = norm(parent.get_text(" ", strip=True))
        if PRICE_RE.search(text) or re.search(r"\bfree\b|custom|contact sales|let's talk", text, re.I):
            # one more level can add the CTA button, if it does not add another plan
            gp = parent.parent
            if isinstance(gp, Tag) and gp.name not in ("body", "html"):
                others = [x for x in gp.find_all(["h2", "h3", "h4"]) if x is not h and x in all_headings]
                if not others and len(norm(gp.get_text(" ", strip=True))) < 1500:
                    best = gp
            break
    return best


def _classify_prices(card_text: str) -> tuple[Any, Any, str | None, str | None]:
    matches = list(PRICE_RE.finditer(card_text))
    if not matches:
        return None, None, None, None
    monthly = annual = None
    currency = None
    notes: list[str] = []
    for i, m in enumerate(matches):
        amt = parse_amount(m.group("amt") or m.group("amt2"))
        cur = currency_code(m.group("cur") or m.group("cur2"))
        currency = currency or cur
        after = card_text[m.end(): m.end() + 45].lower()
        before = card_text[max(0, m.start() - 45): m.start()].lower()
        annual_after = re.search(r"^\s*(/|per)?\s*(yr|year|annual|annually)\b|^\s*billed (yearly|annually)", after)
        annual_before = re.search(r"(billed|paid|charged)\s+(yearly|annually)|per year", before[-30:])
        monthly_after = re.search(r"^\s*(/|per)?\s*(mo\b|month|monthly)", after)
        if annual_after or (annual_before and not monthly_after):
            if annual is None:
                annual = amt
            if "billed" in (after + before) and annual is not None and monthly is None:
                pass
        elif monthly_after:
            if monthly is None:
                monthly = amt
        else:
            # No unit next to the price: use the card-level billing hint.
            card_low = card_text.lower()
            if monthly is None and re.search(r"yearly billing|billed yearly|billed annually|annual billing|paid annually", card_low) \
                    and not re.search(r"monthly billing|billed monthly", card_low):
                monthly = amt
                notes.append("Price shown with yearly billing selected")
            elif monthly is None:
                monthly = amt
    low = card_text.lower()
    if re.search(r"per user|\/\s*user|per seat|\/\s*seat|per member", low):
        notes.append("Per user")
    if re.search(r"per channel|\/\s*channel", low):
        notes.append("Per channel")
    if "yearly billing" in low or "billed yearly" in low or "billed annually" in low:
        if "Price shown with yearly billing selected" not in notes:
            notes.append("Yearly billing option shown")
    if annual is not None and monthly is not None and annual < monthly:
        monthly, annual = annual, monthly
    return monthly, annual, currency, "; ".join(dict.fromkeys(notes)) or None


def _cta(card: Tag) -> str | None:
    for el in card.find_all(["a", "button"]):
        t = norm(el.get_text(" ", strip=True))
        if t and len(t) <= 40 and CTA_RE.search(t):
            return t
    return None



def tiers_from_html(soup: BeautifulSoup) -> list[dict]:
    scope = _before_compare_section(soup)
    candidates = [h for h in scope if h.name in ("h2", "h3") and _is_plan_heading(h)]
    if len(candidates) < 2:
        candidates = [h for h in scope if _is_plan_heading(h)]
    tiers: list[dict] = []
    for h in candidates:
        card = _card_for(h, candidates)
        text = norm(card.get_text(" ", strip=True))
        if len(text) > 3000:
            continue
        name = _heading_text(h)
        monthly, annual, currency, note = _classify_prices(text)
        cta = _cta(card)
        free_heading = bool(re.search(r"\b(free|starter|hobby|personal)\b", name, re.I))
        free_text = bool(re.search(r"\bfree\b|\$\s?0\b", text[:160], re.I))
        custom = bool(re.search(r"custom|contact sales|let's talk|talk to sales|contact us", text, re.I))
        if monthly is None and annual is None:
            if (free_heading or re.search(r"^free\b", text, re.I)) and free_text:
                monthly = 0
                currency = currency or "USD"
                note = note or "Free plan"
            elif custom and (cta or "enterprise" in name.lower()):
                note = "Custom pricing"
            else:
                continue
        elif monthly == 0 and annual in (None, 0) and not note:
            note = "Free plan"
        tiers.append({
            "plan_name": name,
            "price_monthly": monthly,
            "price_annual": annual,
            "currency": currency or ("USD" if (monthly is not None or annual is not None) else None),
            "billing_note": note,
            "cta_text": cta,
            "_source": "html",
        })
    return dedupe_tiers(tiers)


def dedupe_tiers(tiers: list[dict]) -> list[dict]:
    out: list[dict] = []
    seen: dict[str, dict] = {}
    for t in tiers:
        key = t["plan_name"].lower()
        if key in seen:
            prev = seen[key]
            for f in ("price_monthly", "price_annual", "currency", "billing_note", "cta_text"):
                if prev.get(f) in (None, "") and t.get(f) not in (None, ""):
                    prev[f] = t[f]
            continue
        seen[key] = t
        out.append(t)
    return out


def merge_tiers(primary: list[dict], secondary: list[dict]) -> list[dict]:
    """Prefer visible HTML card prices (what a visitor sees) and fill gaps from JSON-LD."""
    if not primary:
        return secondary
    by_name = {t["plan_name"].lower(): t for t in secondary}
    for t in primary:
        other = by_name.get(t["plan_name"].lower())
        if not other:
            continue
        for f in ("currency", "cta_text"):
            if t.get(f) in (None, "") and other.get(f) not in (None, ""):
                t[f] = other[f]
        if t.get("price_monthly") is None and t.get("price_annual") is None:
            t["price_monthly"] = other.get("price_monthly")
            t["price_annual"] = other.get("price_annual")
    names_primary = {t["plan_name"].lower() for t in primary}
    # Add JSON-LD plans only when HTML found very few plans.
    if len(primary) < 2:
        for t in secondary:
            if t["plan_name"].lower() not in names_primary:
                primary.append(t)
    return primary



def page_looks_like_pricing(soup: BeautifulSoup, url: str) -> bool:
    path = urlparse(url).path.lower()
    title = norm(soup.title.get_text()).lower() if soup.title else ""
    if re.search(r"pricing|/plans?\b|price", path):
        return True
    if "pricing" in title or "plans" in title:
        return True
    if re.search(r"changelog|release|whats-new|what's-new|updates|blog", path):
        return False
    text = soup.get_text(" ", strip=True)
    return len(PRICE_RE.findall(text)) >= 3


def extract_tiers(soup: BeautifulSoup, url: str = "") -> list[dict]:
    if url and not page_looks_like_pricing(soup, url):
        return []
    html_tiers = tiers_from_html(soup)
    ld_tiers = tiers_from_jsonld(soup)
    merged = merge_tiers(html_tiers, ld_tiers)
    for t in merged:
        t.pop("_source", None)
    return merged[:12]


def _entry_container(node: Tag) -> Tag:
    cur = node
    for _ in range(4):
        parent = cur.parent
        if not isinstance(parent, Tag) or parent.name in ("body", "html", "[document]", "main"):
            break
        if len(norm(parent.get_text(" ", strip=True))) > 1200:
            break
        cur = parent
        if cur.name in ("article", "li", "section"):
            break
    return cur


def _summary_from(container: Tag, title: str, date_text: str | None) -> str | None:
    for p in container.find_all(["p", "div"]):
        t = norm(p.get_text(" ", strip=True))
        if len(t) >= 40 and t != title and not (date_text and t == date_text):
            return t[:400]
    t = norm(container.get_text(" ", strip=True))
    for rm in (title, date_text or ""):
        if rm:
            t = t.replace(rm, " ")
    t = norm(t)
    t = re.sub(r"^(Release|Improvement|Retired|Fix|Changed|Announcement)\s*", "", t)
    if title and t.startswith(title):
        t = norm(t[len(title):])
    return t[:400] if len(t) >= 20 else None


def changelog_from_feed(session: requests.Session, soup: BeautifulSoup, base_url: str, limit: int) -> list[dict]:
    feed_url = None
    for link in soup.find_all("link", rel="alternate"):
        if (link.get("type") or "") in ("application/rss+xml", "application/atom+xml"):
            href = link.get("href") or ""
            if "changelog" in href.lower() or "release" in href.lower():
                feed_url = urljoin(base_url, href)
                break
    if not feed_url:
        return []
    resp, err = fetch(session, feed_url, retries=2)
    if resp is None or err:
        return []
    feed = BeautifulSoup(resp.content, "xml")
    items = feed.find_all(["item", "entry"])
    out = []
    for it in items[:limit]:
        title = norm(it.title.get_text() if it.title else "")
        raw_date = None
        for tag in ("pubDate", "published", "updated", "dc:date"):
            el = it.find(tag)
            if el:
                raw_date = norm(el.get_text())
                break
        iso = None
        if raw_date:
            iso, _ = find_date(raw_date)
            if not iso:
                try:
                    from email.utils import parsedate_to_datetime
                    iso = parsedate_to_datetime(raw_date).date().isoformat()
                except (TypeError, ValueError, IndexError):
                    iso = None
        desc_el = it.find("description") or it.find("summary") or it.find("content")
        summary = None
        if desc_el:
            summary = norm(BeautifulSoup(desc_el.get_text(), "lxml").get_text(" ", strip=True)) or None
            if summary:
                summary = re.sub(r"\s*The post .* appeared first on .*$", "", summary).strip()[:400] or None
        link_el = it.find("link")
        link = None
        if link_el:
            link = link_el.get("href") or norm(link_el.get_text()) or None
        if title:
            out.append({"date": iso, "title": title, "summary": summary, "url": urljoin(base_url, link) if link else None})
    return out


def extract_changelog(session: requests.Session, soup: BeautifulSoup, base_url: str, limit: int) -> list[dict]:
    entries: list[dict] = []
    seen: set[str] = set()
    this_year = datetime.now(timezone.utc).year


    def add(d: str | None, title: str, summary: str | None, link: str | None) -> None:
        title = norm(title)
        if not title or len(title) < 3 or title.lower() in seen:
            return
        seen.add(title.lower())
        entries.append({"date": d, "title": title[:200], "summary": summary,
                        "url": urljoin(base_url, link) if link else None})

    # Strategy F: an advertised changelog RSS/Atom feed gives the cleanest titles and summaries.
    feed_entries = changelog_from_feed(session, soup, base_url, limit)
    if len(feed_entries) >= 2 and sum(1 for e in feed_entries if e.get("summary")) >= len(feed_entries) / 2:
        return feed_entries[:limit]

    # Strategy 0: repeated entry containers (for example div.changelogEntry on Linear).
    containers = [c for c in soup.find_all(["article", "div", "li", "section"])
                  if any(re.search(r"changelog[-_]?(entry|item|post)|release[-_]?(entry|item)", cl, re.I)
                         for cl in (c.get("class") or []))]
    containers = [c for c in containers if not any(p in containers for p in c.parents)]
    for c in containers:
        text = norm(c.get_text(" ", strip=True))
        d, _ = find_date(text[:300])
        head = c.find(["h1", "h2", "h3"])
        if not d or head is None:
            continue
        title = norm(head.get_text(" ", strip=True))
        a = head.find("a") or head.find_parent("a") or c.find("a", href=True)
        summary = None
        for para in c.find_all("p"):
            t = norm(para.get_text(" ", strip=True))
            if len(t) >= 30:
                summary = t[:400]
                break
        add(d, title, summary, a.get("href") if a else None)
        if len(entries) >= limit:
            return entries
    if len(entries) >= 2:
        return entries[:limit]
    entries.clear()
    seen.clear()

    # Strategy 1: <time datetime="YYYY-MM-DD"> elements (GitHub changelog style).
    for tm in soup.find_all("time"):
        dt = (tm.get("datetime") or "").strip()
        iso = dt[:10] if re.match(r"^20\d\d-\d\d-\d\d", dt) else find_date(norm(tm.get_text()))[0]
        if not iso:
            continue
        container = tm.parent if isinstance(tm.parent, Tag) else tm
        for _ in range(3):
            if container.find(["a", "h2", "h3", "h4"]) or not isinstance(container.parent, Tag):
                break
            container = container.parent
        title = ""
        link = None
        head = container.find(["h2", "h3", "h4"])
        if head:
            title = norm(head.get_text(" ", strip=True))
            a = head.find("a")
            link = a.get("href") if a else None
        if not title:
            for a in container.find_all("a"):
                t = norm(a.get_text(" ", strip=True))
                if len(t) >= 8:
                    title, link = t, a.get("href")
                    break
        if title:
            add(iso, title, _summary_from(container, title, norm(tm.get_text())), link)
        if len(entries) >= limit:
            return entries

    # Strategy 2: visible date text followed by a heading (Linear changelog style).
    if len(entries) < 2:
        for h in soup.find_all(["h2", "h3"]):
            title = norm(h.get_text(" ", strip=True))
            if not title or find_date(title)[0]:
                continue
            container = h.parent if isinstance(h.parent, Tag) else h
            found = None
            for _ in range(3):
                txt = norm(container.get_text(" ", strip=True))
                d, span = find_date(txt[:200], default_year=this_year)
                if d and span and span[0] < max(1, txt.find(title)):
                    found = d
                    break
                if not isinstance(container.parent, Tag) or container.parent.name in ("body", "html"):
                    break
                container = container.parent
            if not found:
                prev = h.find_previous(string=DATE_PATTERNS[0][0])
                if prev is not None:
                    found = find_date(norm(str(prev)))[0]
            if found:
                a = h.find("a") or h.find_parent("a")
                add(found, title, _summary_from(container, title, None), a.get("href") if a else None)
            if len(entries) >= limit:
                break

    # Strategy 3: RSS/Atom feed advertised by the page.
    if len(entries) < 2:
        feed_entries = changelog_from_feed(session, soup, base_url, limit)
        if len(feed_entries) > len(entries):
            return feed_entries[:limit]
    return entries[:limit]


# ---------------------------------------------------------------------------
# Page processing
# ---------------------------------------------------------------------------

def page_fingerprint(soup: BeautifulSoup) -> str:
    clone = BeautifulSoup(str(soup), "lxml")
    for tag in clone(["script", "style", "noscript", "svg", "iframe", "template"]):
        tag.decompose()
    text = norm(clone.get_text(" ", strip=True))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def tier_signature(tiers: list[dict]) -> str:
    core = [{k: t.get(k) for k in ("plan_name", "price_monthly", "price_annual", "currency")} for t in tiers]
    return hashlib.sha256(json.dumps(core, sort_keys=True).encode("utf-8")).hexdigest()


def normalize_urls(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [u for u in re.split(r"[\s,]+", raw) if u]
    urls: list[str] = []
    for item in raw:
        u = item.get("url") if isinstance(item, dict) else str(item)
        u = (u or "").strip()
        if not u:
            continue
        if not re.match(r"^https?://", u, re.I):
            u = "https://" + u
        if urlparse(u).netloc and u not in urls:
            urls.append(u)
    return urls[:MAX_URLS]


def load_previous(session: requests.Session, src: str | None, log) -> dict[str, dict]:
    if not src:
        return {}
    data: Any = None
    try:
        if re.match(r"^https?://", src, re.I):
            resp, err = fetch(session, src)
            if resp is None or err:
                log(f"Previous snapshot could not be loaded ({err}). Continuing without comparison.")
                return {}
            data = resp.json()
        else:
            p = Path(src)
            if p.is_file():
                data = json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        log(f"Previous snapshot is not valid JSON ({exc}). Continuing without comparison.")
        return {}
    if isinstance(data, dict):
        for key in ("items", "records", "data", "OUTPUT"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
        else:
            data = [data]
    out: dict[str, dict] = {}
    if isinstance(data, list):
        for rec in data:
            if isinstance(rec, dict) and rec.get("url"):
                out[rec["url"].rstrip("/")] = rec
    return out


def diff_tiers(old: list[dict], new: list[dict]) -> list[dict]:
    changes: list[dict] = []
    old_map = {str(t.get("plan_name", "")).lower(): t for t in old or []}
    new_map = {str(t.get("plan_name", "")).lower(): t for t in new or []}
    for k, t in new_map.items():
        if k not in old_map:
            changes.append({"change": "plan_added", "plan_name": t.get("plan_name")})
            continue
        o = old_map[k]
        for f in ("price_monthly", "price_annual", "currency"):
            if o.get(f) != t.get(f):
                changes.append({"change": f"{f}_changed", "plan_name": t.get("plan_name"), "before": o.get(f), "after": t.get(f)})
    for k, o in old_map.items():
        if k not in new_map:
            changes.append({"change": "plan_removed", "plan_name": o.get("plan_name")})
    return changes


def process_url(session: requests.Session, url: str, extract_tiers_flag: bool, extract_changelog_flag: bool,
                max_changelog: int, previous: dict[str, dict]) -> dict:
    fetched_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    record: dict[str, Any] = {
        "url": url,
        "final_url": None,
        "domain": urlparse(url).netloc,
        "http_status": None,
        "ok": False,
        "page_title": None,
        "page_hash": None,
        "pricing_hash": None,
        "tiers": [],
        "tier_count": 0,
        "changelog_items": [],
        "changelog_count": 0,
        "latest_changelog_date": None,
        "changed_since_previous": None,
        "pricing_changed_since_previous": None,
        "tier_changes": [],
        "new_changelog_items": [],
        "error": None,
        "fetched_at": fetched_at,
    }
    resp, err = fetch(session, url)
    if resp is not None:
        record["http_status"] = resp.status_code
        record["final_url"] = resp.url
    if resp is None or err:
        record["error"] = err or "Fetch failed"
        return record
    ctype = (resp.headers.get("Content-Type") or "").lower()
    if "json" in ctype:
        record["error"] = "URL returned JSON, not an HTML page"
        return record
    soup = BeautifulSoup(resp.text, "lxml")
    record["ok"] = True
    record["page_title"] = norm(soup.title.get_text()) if soup.title else None
    record["page_hash"] = page_fingerprint(soup)
    if extract_tiers_flag:
        record["tiers"] = extract_tiers(soup, resp.url)
        record["tier_count"] = len(record["tiers"])
        record["pricing_hash"] = tier_signature(record["tiers"])
    if extract_changelog_flag:
        record["changelog_items"] = extract_changelog(session, soup, resp.url, max_changelog)
        record["changelog_count"] = len(record["changelog_items"])
        dates = [c["date"] for c in record["changelog_items"] if c.get("date")]
        record["latest_changelog_date"] = max(dates) if dates else None

    prev = previous.get(url.rstrip("/")) or previous.get((resp.url or "").rstrip("/"))
    if prev:
        if prev.get("page_hash"):
            record["changed_since_previous"] = prev.get("page_hash") != record["page_hash"]
        if extract_tiers_flag and prev.get("tiers") is not None:
            record["tier_changes"] = diff_tiers(prev.get("tiers") or [], record["tiers"])
            record["pricing_changed_since_previous"] = bool(record["tier_changes"])
        if extract_changelog_flag:
            old_titles = {norm(c.get("title")).lower() for c in (prev.get("changelog_items") or []) if isinstance(c, dict)}
            record["new_changelog_items"] = [c for c in record["changelog_items"] if c["title"].lower() not in old_titles]
    return record


def run_monitor(inp: dict, log) -> tuple[list[dict], dict]:
    urls = normalize_urls(inp.get("urls") or inp.get("startUrls"))
    if not urls:
        raise ValueError("Input 'urls' must contain at least one public http(s) URL.")
    extract_tiers_flag = bool(inp.get("extractTiers", True))
    extract_changelog_flag = bool(inp.get("extractChangelogItems", True))
    try:
        max_changelog = max(1, min(int(inp.get("maxChangelogItems") or 10), 50))
    except (TypeError, ValueError):
        max_changelog = 10
    session = make_session()
    previous = load_previous(session, inp.get("previousSnapshotUrl"), log)
    records = []
    for url in urls:
        rec = process_url(session, url, extract_tiers_flag, extract_changelog_flag, max_changelog, previous)
        log(f"{url} -> status {rec['http_status']}, tiers {rec['tier_count']}, changelog {rec['changelog_count']}"
            + (f", error: {rec['error']}" if rec["error"] else ""))
        records.append(rec)
        time.sleep(0.5)
    summary = {
        "urls_requested": len(urls),
        "pages_ok": sum(1 for r in records if r["ok"]),
        "pages_failed": sum(1 for r in records if not r["ok"]),
        "tiers_extracted": sum(r["tier_count"] for r in records),
        "changelog_items_extracted": sum(r["changelog_count"] for r in records),
        "previous_snapshot_loaded": bool(previous),
        "finished_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
    }
    return records, summary


# ---------------------------------------------------------------------------
# Runtime: Apify SDK with plain local fallback
# ---------------------------------------------------------------------------

def _read_local_input() -> dict:
    candidates = []
    if os.environ.get("ACTOR_INPUT_FILE"):
        candidates.append(Path(os.environ["ACTOR_INPUT_FILE"]))
    candidates.append(Path.cwd() / "storage" / "key_value_stores" / "default" / "INPUT.json")
    candidates.append(Path.cwd() / "INPUT.json")
    for p in candidates:
        if p.is_file():
            return json.loads(p.read_text(encoding="utf-8") or "{}")
    return {}


def _write_local_output(records: list[dict], summary: dict) -> None:
    ds = Path.cwd() / "storage" / "datasets" / "default"
    ds.mkdir(parents=True, exist_ok=True)
    for old in ds.glob("*.json"):
        if old.name != "__metadata__.json":
            old.unlink()
    for i, rec in enumerate(records, start=1):
        (ds / f"{i:09d}.json").write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    kv = Path.cwd() / "storage" / "key_value_stores" / "default"
    kv.mkdir(parents=True, exist_ok=True)
    (kv / "SUMMARY.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (Path.cwd() / "sample_output.json").write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")


async def main() -> None:
    try:
        from apify import Actor
    except ImportError:
        Actor = None  # type: ignore

    if Actor is None:
        def log(msg: str) -> None:
            print(f"[local] {msg}", file=sys.stderr)
        try:
            records, summary = run_monitor(_read_local_input(), log)
        except ValueError as exc:
            log(str(exc))
            sys.exit(1)
        summary["charged_events"] = {EVENT_PAGE: 0, "note": "Local fallback mode: no charges."}
        _write_local_output(records, summary)
        return

    async with Actor:
        log = Actor.log.info
        inp = await Actor.get_input() or {}
        on_platform = bool(os.environ.get("APIFY_IS_AT_HOME"))
        pricing = Actor.get_charging_manager().get_pricing_info()
        ppe = bool(getattr(pricing, "is_pay_per_event", False))

        if ppe:
            start = await Actor.charge(EVENT_START)
            if start.event_charge_limit_reached:
                Actor.log.warning("Charge limit reached at start. Exiting.")
                return

        try:
            urls = normalize_urls(inp.get("urls") or inp.get("startUrls"))
            if not urls:
                raise ValueError("Input 'urls' must contain at least one public http(s) URL.")
        except ValueError as exc:
            await Actor.fail(status_message=str(exc))
            return

        charged = 0
        limit_reached = False
        saved: list[dict] = []
        session = make_session()
        previous = load_previous(session, inp.get("previousSnapshotUrl"), log)
        extract_tiers_flag = bool(inp.get("extractTiers", True))
        extract_changelog_flag = bool(inp.get("extractChangelogItems", True))
        try:
            max_changelog = max(1, min(int(inp.get("maxChangelogItems") or 10), 50))
        except (TypeError, ValueError):
            max_changelog = 10

        for url in urls:
            rec = process_url(session, url, extract_tiers_flag, extract_changelog_flag, max_changelog, previous)
            log(f"{url} -> status {rec['http_status']}, tiers {rec['tier_count']}, changelog {rec['changelog_count']}"
                + (f", error: {rec['error']}" if rec["error"] else ""))
            # Charge only for pages that were fetched successfully.
            if ppe and rec["ok"]:
                res = await Actor.charge(EVENT_PAGE, count=1)
                if res.charged_count < 1:
                    limit_reached = True
                    Actor.log.info("User charge limit reached. Stopping before exceeding the budget.")
                    break
                charged += res.charged_count
            await Actor.push_data(rec)
            saved.append(rec)
            time.sleep(0.5)

        summary = {
            "urls_requested": len(urls),
            "pages_ok": sum(1 for r in saved if r["ok"]),
            "pages_failed": sum(1 for r in saved if not r["ok"]),
            "tiers_extracted": sum(r["tier_count"] for r in saved),
            "changelog_items_extracted": sum(r["changelog_count"] for r in saved),
            "previous_snapshot_loaded": bool(previous),
            "pay_per_event_active": ppe,
            "charged_events": {EVENT_PAGE: charged if ppe else 0},
            "charge_limit_reached": limit_reached,
            "run_mode": "apify-platform" if on_platform else "local",
            "finished_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        }
        if not ppe:
            summary["charging_note"] = "Pay-per-event pricing is not active for this run (normal for local runs). Records were saved without charges."
        await Actor.set_value("SUMMARY", summary)
        await Actor.set_value("OUTPUT", saved)
        Path.cwd().joinpath("sample_output.json").write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"Saved {len(saved)} page records. PPE active: {ppe}. Charged: {charged}.")
