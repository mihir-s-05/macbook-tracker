from __future__ import annotations

import base64
import email.utils
import json
import logging
import random
import re
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from dataclasses import replace
from typing import Any, Callable
from urllib.parse import quote, quote_plus, urlencode, urljoin

from bs4 import BeautifulSoup

from macbook_tracker import (
    MONEY_RE,
    Client,
    Listing,
    Settings,
    classify_condition,
    highest_price_cap,
    make_listing,
    normalize_text,
    parse_capacity,
    parse_memory,
    parse_price,
    parse_specs,
    price_cap_for,
    stable_id,
)

LOG = logging.getLogger("macbook-tracker.sources")

APPLE_REFURB_URL = "https://www.apple.com/shop/refurbished/mac/macbook-pro"
APPLEINSIDER_URLS = (
    "https://prices.appleinsider.com/macbook-pro-16-inch-m5-pro",
    "https://prices.appleinsider.com/macbook-pro-16-inch-proled-xdr-m5-pro",
)
OWC_URLS = (
    "https://eshop.macsales.com/configure-my-mac/apple-macbook-pro-m4-series-16-inch-late-2024?sku=UARE1IS4X1X1XXB",
    "https://eshop.macsales.com/configure-my-mac/apple-16-inch-macbook-pro-m5-series-early-2026?sku=UARF1IS6X1X1XXB",
)
ABT_URLS = tuple(
    f"https://www.abt.com/resources/pages/search.php?keywords={quote_plus(term)}"
    for term in ("MacBook Pro 16 M4", "MacBook Pro 16 M5")
)
SLICKDEALS_RSS_URLS = (
    "https://slickdeals.net/newsearch.php?q=macbook+pro+16&searcharea=deals&searchin=first&rss=1",
    "https://slickdeals.net/newsearch.php?q=costco+macbook+pro&searcharea=deals&searchin=first&rss=1",
)
EXPERCOM_URLS = (
    "https://www.expercom.com/collections/16-inch-macbook-pro/products.json?limit=250",
)
BH_URLS = tuple(
    f"https://www.bhphotovideo.com/c/search?q={quote_plus(term)}&sts=ma"
    for term in (
        "Apple 16 MacBook Pro M4 48GB",
        "Apple 16 MacBook Pro M4 36GB",
        "Apple 16 MacBook Pro M5 48GB",
        "Apple 16 MacBook Pro M5 36GB",
    )
)
BESTBUY_URLS = (
    "https://www.bestbuy.com/site/searchpage.jsp?st=MacBook+Pro+16+M4+48GB&intl=nosplash",
    "https://www.bestbuy.com/site/searchpage.jsp?st=MacBook+Pro+16+M4+36GB&intl=nosplash",
    "https://www.bestbuy.com/site/searchpage.jsp?st=MacBook+Pro+16+M4+Refurbished&intl=nosplash",
    "https://www.bestbuy.com/site/searchpage.jsp?st=MacBook+Pro+16+M5+48GB&intl=nosplash",
    "https://www.bestbuy.com/site/searchpage.jsp?st=MacBook+Pro+16+M5+Refurbished&intl=nosplash",
    "https://www.bestbuy.com/site/searchpage.jsp?st=MacBook+Pro+16&qp=condition_facet%3DCondition~Open-Box&intl=nosplash",
)
BESTBUY_PRICEBLOCKS_URL = "https://www.bestbuy.com/api/3.0/priceBlocks?skus="
MICROCENTER_URLS = (
    "https://www.microcenter.com/search/search_results.aspx?"
    "fq=Category%3ALaptops%2FNotebooks%7C618%2CBrand%3AApple&rpp=96&sortby=match",
)
AMAZON_URLS = tuple(
    f"https://www.amazon.com/s?k={quote_plus(term)}&language=en_US"
    for term in (
        "Apple 16 MacBook Pro M4 48GB",
        "Apple 16 MacBook Pro M4 Max 36GB",
        "Apple 16 MacBook Pro M5",
    )
)
ADORAMA_URLS = tuple(
    f"https://www.adorama.com/l/?searchinfo={quote_plus(term)}"
    for term in ("MacBook Pro 16 M4", "MacBook Pro 16 M5")
)

_OUT_RE = re.compile(
    r"sold out|out of stock|temporarily unavailable|discontinued|no longer available|call for availability",
    re.I,
)
_EXPIRED_RE = re.compile(r"\b(?:expired|dead deal)\b", re.I)

_EBAY_TOKEN_CACHE: dict[str, Any] = {"token": "", "expires_at": 0.0}


def _first_money(text: str, *, min_candidate: float = 500.0) -> float | None:
    for match in MONEY_RE.finditer(text):
        value = float(match.group(1).replace(",", ""))
        if value >= min_candidate:
            return value
    return None


def _money_after_label(text: str, labels: tuple[str, ...]) -> float | None:
    for label in labels:
        match = re.search(
            rf"{re.escape(label)}\s*:?[\s\u00a0]*\$\s*([0-9]{{1,3}}(?:,[0-9]{{3}})*(?:\.\d{{2}})?)",
            text,
            re.I,
        )
        if match:
            return float(match.group(1).replace(",", ""))
    return None


def _closest_price_container(node: Any) -> Any | None:
    for _ in range(8):
        node = getattr(node, "parent", None)
        if node is None:
            return None
        text = node.get_text(" ", strip=True)
        if "$" in text and len(text) < 8000:
            return node
    return None


def _selected_price(card: Any, selectors: tuple[str, ...]) -> float | None:
    for selector in selectors:
        if el := card.select_one(selector):
            if price := parse_price(el.get_text(" ", strip=True)):
                return price
    return parse_price(card.get_text(" ", strip=True))


def _structured_price(card: Any) -> float | None:
    for selector in (
        "[itemprop='price']",
        "meta[itemprop='price']",
        "[data-testid*='price']",
        "[data-price]",
        ".product-price",
        ".sale-price",
        ".price-current",
    ):
        el = card.select_one(selector)
        if el is None:
            continue
        raw = el.get("content") or el.get("data-price") or el.get_text(" ", strip=True)
        match = re.search(r"([0-9]{1,3}(?:,[0-9]{3})*(?:\.\d{2})?)", str(raw))
        if match:
            val = float(match.group(1).replace(",", ""))
            if val >= 500:
                return val
    return None


def _title_for_anchor(anchor: Any) -> str:
    title = anchor.get_text(" ", strip=True)
    if "macbook" in title.lower():
        return title
    heading = anchor.find_parent(["h1", "h2", "h3", "h4"])
    if heading:
        candidate = heading.get_text(" ", strip=True)
        if "macbook" in candidate.lower():
            return candidate
    parent = anchor.parent
    if parent:
        candidate = parent.get_text(" ", strip=True)
        if "macbook" in candidate.lower() and len(candidate) < 1000:
            return candidate
    return ""


# ---------------------------------------------------------------------------
# 1. Apple Certified Refurbished
# ---------------------------------------------------------------------------


def scrape_apple_refurb(html: str) -> list[Listing]:
    match = re.search(
        r"window\.REFURB_GRID_BOOTSTRAP\s*=\s*({[\s\S]*?})\s*;?\s*</script>",
        html,
    )
    if match:
        try:
            data = json.loads(match.group(1))
            out: list[Listing] = []
            for tile in data.get("tiles", []):
                dims = tile.get("filters", {}).get("dimensions", {}) or {}
                title = tile.get("title", "")
                path = tile.get("productDetailsUrl", "")
                raw_price = tile.get("price", {}).get("currentPrice", {}).get("raw_amount", "")
                price = float(re.sub(r"[^0-9.]", "", str(raw_price)) or 0)
                if not title or not path or not price:
                    continue

                _, _, chip, parsed_model, parsed_disp = parse_specs(title)
                model = {
                    "macbookair": "MacBook Air",
                    "macbookpro": "MacBook Pro",
                }.get(str(dims.get("refurbClearModel", "")).lower(), parsed_model)
                screen_dim = str(dims.get("dimensionScreensize", "")).lower()
                disp_match = re.match(r"(\d{2})(?:\.(\d))?inch", screen_dim)
                display = (
                    float(f"{disp_match.group(1)}.{disp_match.group(2) or 0}")
                    if disp_match
                    else parsed_disp
                )
                out.append(
                    make_listing(
                        "apple_refurb",
                        str(tile.get("partNumber") or stable_id(path)),
                        title,
                        urljoin("https://www.apple.com", path),
                        price,
                        condition="apple_certified_refurbished",
                        memory=parse_memory(dims.get("tsMemorySize")),
                        storage=parse_capacity(dims.get("dimensionCapacity")),
                        chip=chip,
                        model=model,
                        display_inches=display,
                        retailer="Apple Refurbished",
                    )
                )
            if out:
                return out
        except (json.JSONDecodeError, TypeError, ValueError, AttributeError):
            pass

    soup = BeautifulSoup(html, "html.parser")
    out = []
    for card in soup.select(".rf-refurb-category-grid-no-js li"):
        anchor = card.select_one("h3 a")
        price_el = card.select_one(".as-price-currentprice, .as-producttile-currentprice")
        if anchor and price_el and (price := parse_price(price_el.get_text(" ", strip=True))):
            href = str(anchor.get("href") or "")
            out.append(
                make_listing(
                    "apple_refurb",
                    stable_id(href),
                    anchor.get_text(" ", strip=True),
                    urljoin("https://www.apple.com", href),
                    price,
                    text=card.get_text(" ", strip=True),
                    condition="apple_certified_refurbished",
                    retailer="Apple Refurbished",
                )
            )
    return out


# ---------------------------------------------------------------------------
# 2. AppleInsider Price Guide (Apple, Expercom, Amazon, B&H, Adorama)
# ---------------------------------------------------------------------------


def scrape_appleinsider(html: str, page_url: str = "") -> list[Listing]:
    soup = BeautifulSoup(html, "html.parser")
    out: dict[str, Listing] = {}
    ignored_cols = {"configurations", "best price", "apple", "discount", "price alert", ""}

    for table in soup.select("table"):
        rows = table.select("tr")
        if len(rows) < 2:
            continue
        headers = [normalize_text(cell.get_text(" ", strip=True)) for cell in rows[0].select("th,td")]
        if not headers or "configurations" not in headers[0].lower():
            continue

        for row in rows[1:]:
            cells = row.select("td")
            if len(cells) < 3:
                continue
            config_text = normalize_text(cells[0].get_text(" ", strip=True))
            if not config_text:
                continue

            full_spec_text = f'16-inch MacBook Pro {config_text}'
            memory, storage, chip, model, display = parse_specs(full_spec_text)
            if not chip:
                continue

            for idx, cell in enumerate(cells[1:], start=1):
                if idx >= len(headers):
                    break
                retailer_name = headers[idx]
                if retailer_name.lower() in ignored_cols:
                    continue
                cell_text = normalize_text(cell.get_text(" ", strip=True))
                lower = cell_text.lower()
                if not cell_text or lower in {"n/a", "place order", "-"}:
                    continue
                if "sold out" in lower or "out of stock" in lower or "unavailable" in lower:
                    continue
                price = _first_money(cell_text)
                if price is None:
                    continue
                anchor = cell.select_one("a[href]")
                if anchor is None:
                    continue
                url = urljoin("https://prices.appleinsider.com", str(anchor.get("href")))
                sid = stable_id(f"{page_url}|{config_text}|{retailer_name}")
                item = make_listing(
                    "appleinsider",
                    sid,
                    f'Apple 16-inch MacBook Pro ({config_text})',
                    url,
                    price,
                    text=full_spec_text,
                    condition="new",
                    in_stock=True,
                    buy_now=True,
                    memory=memory,
                    storage=storage,
                    chip=chip,
                    model="MacBook Pro",
                    display_inches=display or 16.0,
                    retailer=retailer_name,
                )
                if sid not in out or item.price < out[sid].price:
                    out[sid] = item

    return list(out.values())


# ---------------------------------------------------------------------------
# 3. OWC / MacSales (Used, Excellent / Premium Condition)
# ---------------------------------------------------------------------------


def _extract_owc_json(html: str) -> dict[str, Any] | None:
    pos = html.find('"familyUrlStub"')
    if pos < 0:
        return None
    line_start = html.rfind("\n", 0, pos) + 1
    brace = html.find("{", line_start)
    if brace < 0 or brace > pos:
        brace = html.rfind("{", 0, pos)
    if brace < 0:
        return None
    try:
        data, _ = json.JSONDecoder().raw_decode(html[brace:])
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        return None


def scrape_owc(html: str, page_url: str = "") -> list[Listing]:
    data = _extract_owc_json(html)
    if not data:
        return []

    headline = normalize_text(str(data.get("machineHeadline") or ""))
    systems = data.get("systems") or []
    if not systems:
        return []

    base_url = page_url.split("?")[0] if page_url else (
        str(systems[0].get("URL") or "").split("?")[0]
        or "https://eshop.macsales.com/configure-my-mac/macbook-pro"
    )
    out: dict[str, Listing] = {}

    for sys_obj in systems:
        base_price = float(
            (sys_obj.get("price") or {}).get("value") or data.get("startingAt") or 0
        )
        base_grade = str(sys_obj.get("gradeInfo") or "")
        base_sku = str(sys_obj.get("systemItemNumber") or "")
        base_in_stock = bool(sys_obj.get("purchasable", True)) and not bool(data.get("soldout", False))

        if base_sku and base_price > 0:
            base_details = " ".join(str(x) for x in (sys_obj.get("systemDetails") or []))
            base_text = f"{headline} {base_grade} {base_details}"
            out[base_sku] = make_listing(
                "owc",
                base_sku,
                f"{headline} ({base_grade})" if base_grade else headline,
                f"{base_url}?sku={base_sku}",
                base_price,
                text=base_text,
                in_stock=base_in_stock,
                retailer="OWC",
            )

        for opt_group in sys_obj.get("options") or []:
            group_label = str(opt_group.get("optionGroupLabel") or "")
            if group_label.startswith(("Add ", "Expand ", "Warranty")):
                continue
            for val in opt_group.get("optionValues") or []:
                sku = str(val.get("itemNumber") or "").strip()
                if not sku or not sku.upper().startswith("UA"):
                    continue
                if bool(val.get("disabled", False)):
                    continue

                diff = float(val.get("priceDiff") or 0)
                op = str(val.get("priceOperator") or "+").strip()
                price = base_price - diff if op == "-" else base_price + diff
                if price <= 0:
                    continue

                label = normalize_text(str(val.get("label") or ""))
                also = normalize_text(str(val.get("alsoChanges") or ""))
                avail_label = normalize_text(
                    str((val.get("availability") or {}).get("label") or "")
                )
                if _OUT_RE.search(avail_label):
                    continue

                combined = f"{headline} | {label} | {also} | {base_grade}"
                cond_source = f"{label} {also}"
                cond = classify_condition(
                    cond_source if any(w in cond_source.lower() for w in ("used", "refurb", "premium", "excellent", "good", "fair")) else base_grade
                )
                title = f"{headline} — {label}" + (f" ({also})" if also else "")
                item = make_listing(
                    "owc",
                    sku,
                    title,
                    f"{base_url}?sku={sku}",
                    price,
                    text=combined,
                    condition=cond,
                    in_stock=True,
                    retailer="OWC",
                )
                if sku not in out or item.price < out[sku].price:
                    out[sku] = item

    return list(out.values())


# ---------------------------------------------------------------------------
# 4. Abt Electronics
# ---------------------------------------------------------------------------


def scrape_abt(html: str) -> list[Listing]:
    soup = BeautifulSoup(html, "html.parser")
    found: dict[str, Listing] = {}
    for anchor in soup.select("a[href*='/p/']"):
        href = str(anchor.get("href") or "")
        if not href:
            continue
        title = _title_for_anchor(anchor)
        if "macbook" not in title.lower():
            continue
        card = _closest_price_container(anchor)
        if card is None:
            continue
        text = card.get_text(" ", strip=True)
        price = _money_after_label(text, ("Your Price", "Sale Price", "Price")) or _structured_price(card)
        if price is None:
            continue
        url = urljoin("https://www.abt.com", href)
        sid = stable_id(url.split("?")[0])
        found[sid] = make_listing(
            "abt",
            sid,
            title,
            url,
            price,
            text=text,
            condition="new",
            in_stock=not bool(_OUT_RE.search(text)),
            retailer="Abt Electronics",
        )
    return list(found.values())


# ---------------------------------------------------------------------------
# 5. Slickdeals RSS (aggregates Amazon, Best Buy, B&H, Costco, Walmart, Woot)
# ---------------------------------------------------------------------------


def scrape_slickdeals_rss(xml_text: str, *, max_age_days: int = 7) -> list[Listing]:
    root = ET.fromstring(xml_text)
    out: dict[str, Listing] = {}
    now = datetime.now(timezone.utc)

    for item in root.findall(".//item"):
        title = normalize_text(item.findtext("title") or "")
        link = (item.findtext("link") or "").strip()
        guid = (item.findtext("guid") or link).strip()
        desc_html = item.findtext("description") or ""
        desc = normalize_text(
            BeautifulSoup(desc_html, "html.parser").get_text(" ", strip=True)
            if "<" in desc_html
            else desc_html
        )
        pub_raw = (item.findtext("pubDate") or "").strip()

        if not title or not link:
            continue
        if pub_raw:
            try:
                pub_dt = email.utils.parsedate_to_datetime(pub_raw)
                if pub_dt.tzinfo is None:
                    pub_dt = pub_dt.replace(tzinfo=timezone.utc)
                if now - pub_dt > timedelta(days=max_age_days):
                    continue
            except (TypeError, ValueError):
                pass

        combined = f"{title} {desc}"
        if _EXPIRED_RE.search(combined) or _OUT_RE.search(title):
            continue

        price = parse_price(title, min_candidate=500.0) or parse_price(desc, min_candidate=500.0)
        if price is None:
            continue

        sid = stable_id(guid)
        out[sid] = make_listing(
            "slickdeals",
            sid,
            title,
            link,
            price,
            text=combined,
            in_stock=True,
            retailer="Slickdeals",
        )
    return list(out.values())


# ---------------------------------------------------------------------------
# 6. B&H Photo / Best Buy / Micro Center / Amazon / Adorama
# ---------------------------------------------------------------------------


def scrape_bh(html: str) -> list[Listing]:
    soup = BeautifulSoup(html, "html.parser")
    found: dict[str, Listing] = {}
    for anchor in soup.select('a[href*="/c/product/"]'):
        title = _title_for_anchor(anchor)
        if "macbook" not in title.lower():
            continue
        card = _closest_price_container(anchor)
        if card is None:
            continue
        text = card.get_text(" ", strip=True)
        price = _selected_price(
            card,
            (
                "[data-selenium='uppedDecimalPriceFirst']",
                "[data-selenium='pricingPrice']",
                "[data-testid='price']",
            ),
        )
        if price is None:
            continue
        url = urljoin("https://www.bhphotovideo.com", str(anchor.get("href") or ""))
        sid = stable_id(url.split("?")[0])
        found[sid] = make_listing(
            "bh",
            sid,
            title,
            url,
            price,
            text=text,
            in_stock=not bool(_OUT_RE.search(text)),
            retailer="B&H Photo",
        )
    return list(found.values())


def _bestbuy_ssr_condition(cond_type: str | None, title: str) -> str | None:
    raw = (cond_type or "").strip().lower()
    if raw == "new":
        return "new"
    if "excellent" in raw or "certified" in raw:
        return "very_good_refurbished"
    if raw and any(word in raw for word in ("good", "fair", "acceptable", "refurbished", "used")):
        return "used_unspecified"
    lower = title.lower()
    if "refurbished excellent" in lower:
        return "very_good_refurbished"
    if "refurbished good" in lower or "refurbished fair" in lower:
        return "used_unspecified"
    return None


def _parse_bestbuy_ssr(html: str) -> tuple[dict[str, dict[str, Any]], list[str]]:
    soup = BeautifulSoup(html, "html.parser")
    by_sku: dict[str, dict[str, Any]] = {}

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("__typename") == "Product" and node.get("skuId"):
                sku = str(node["skuId"])
                cur = by_sku.setdefault(sku, {})
                for key, val in node.items():
                    if val is None:
                        continue
                    if key not in cur or cur[key] is None:
                        cur[key] = val
                    elif isinstance(val, dict) and isinstance(cur.get(key), dict):
                        cur[key].update({k2: v2 for k2, v2 in val.items() if v2 is not None})
            for val in node.values():
                walk(val)
        elif isinstance(node, list):
            for val in node:
                walk(val)

    for script in soup.select("script"):
        txt = script.string or ""
        if "ApolloSSRDataTransport" not in txt or "Product" not in txt:
            continue
        match = re.search(r"\.push\((\{.*\})\)\s*$", txt, re.S)
        if not match:
            continue
        raw = re.sub(r":\s*undefined\b", ":null", match.group(1))
        try:
            walk(json.loads(raw))
        except json.JSONDecodeError:
            continue

    card_skus: list[str] = []
    for card in soup.select("li.product-list-item[data-product-id]"):
        sku = str(card.get("data-product-id") or "").strip()
        if sku and sku not in card_skus:
            card_skus.append(sku)
    return by_sku, card_skus


def _listings_from_bestbuy_ssr(by_sku: dict[str, dict[str, Any]]) -> dict[str, Listing]:
    found: dict[str, Listing] = {}
    for sku, prod in by_sku.items():
        title = str((prod.get("name") or {}).get("short") or "").strip()
        price_val = (prod.get("price") or {}).get("customerPrice")
        if not title or price_val in (None, "") or "macbook" not in title.lower():
            continue
        try:
            price = float(price_val)
        except (TypeError, ValueError):
            continue
        url_obj = prod.get("url") or {}
        raw_url = str(url_obj.get("pdp") or url_obj.get("skuSpecificUrl") or "").strip()
        url = (
            urljoin("https://www.bestbuy.com", raw_url)
            if raw_url
            else f"https://www.bestbuy.com/site/-/{sku}.p?skuId={sku}"
        )
        cond_type = str((prod.get("condition") or {}).get("type") or "")
        cond = _bestbuy_ssr_condition(cond_type, title)
        found[sku] = make_listing(
            "bestbuy",
            sku,
            title,
            url,
            price,
            text=f"{title} {cond_type}".strip(),
            condition=cond,
            in_stock=True,
            retailer="Best Buy",
        )
    return found


def scrape_bestbuy_html(html: str) -> list[Listing]:
    by_sku, _ = _parse_bestbuy_ssr(html)
    found = _listings_from_bestbuy_ssr(by_sku)
    if found:
        return list(found.values())

    soup = BeautifulSoup(html, "html.parser")
    anchors = soup.select("a[href*='/product/'][href*='/sku/'], a[href*='/site/'][href*='.p']")
    for anchor in anchors:
        title = _title_for_anchor(anchor)
        if "macbook" not in title.lower():
            continue
        card = _closest_price_container(anchor)
        if card is None:
            continue
        text = card.get_text(" ", strip=True)
        price: float | None = None
        for selector in (
            "[data-testid='price-block-customer-price']",
            "[data-testid='customer-price']",
            "[data-testid*='customer-price']",
            ".priceView-customer-price",
        ):
            el = card.select_one(selector)
            if el and (cand := _first_money(el.get_text(" ", strip=True))):
                price = cand
                break
        if price is None:
            price = _first_money(text)
        if price is None:
            continue

        url = urljoin("https://www.bestbuy.com", str(anchor.get("href") or ""))
        sku_match = re.search(r"(?:/sku/|skuId=)(\d+)", url)
        sid = sku_match.group(1) if sku_match else stable_id(url.split("?")[0])
        found[sid] = make_listing(
            "bestbuy",
            sid,
            title,
            url,
            price,
            text=text,
            in_stock=not bool(re.search(r"sold out|unavailable", text, re.I)),
            retailer="Best Buy",
        )
    return list(found.values())


def scrape_bestbuy_priceblocks(
    payload: str,
    *,
    ssr_by_sku: dict[str, dict[str, Any]] | None = None,
) -> list[Listing]:
    data = json.loads(payload)
    if not isinstance(data, list):
        return []
    out: list[Listing] = []
    ssr_meta = ssr_by_sku or {}
    for entry in data:
        sku_obj = (entry or {}).get("sku") or {}
        if sku_obj.get("error"):
            continue
        button = sku_obj.get("buttonState") or {}
        price_obj = sku_obj.get("price") or {}
        price_domain = price_obj.get("priceDomain") or {}
        sku = str(button.get("skuId") or price_domain.get("skuId") or "").strip()
        title = str((sku_obj.get("names") or {}).get("short") or "").strip()
        price_val = price_obj.get("currentPrice")
        if not sku or not title or price_val in (None, "") or "macbook" not in title.lower():
            continue
        try:
            price = float(price_val)
        except (TypeError, ValueError):
            continue

        meta = ssr_meta.get(sku) or {}
        meta_url = meta.get("url") or {}
        raw_url = str(meta_url.get("pdp") or meta_url.get("skuSpecificUrl") or "").strip()
        url = urljoin("https://www.bestbuy.com", raw_url) if raw_url else f"https://www.bestbuy.com/site/-/{sku}.p?skuId={sku}"
        meta_cond_type = str((meta.get("condition") or {}).get("type") or "")
        pb_cond = str(sku_obj.get("condition") or "").strip().lower()
        cond = _bestbuy_ssr_condition(meta_cond_type or pb_cond, title)
        btn_state = str(button.get("buttonState") or "").upper()
        in_stock = btn_state != "SOLD_OUT"
        out.append(
            make_listing(
                "bestbuy",
                sku,
                title,
                url,
                price,
                text=f"{title} {meta_cond_type} {pb_cond}".strip(),
                condition=cond,
                in_stock=in_stock,
                retailer="Best Buy",
            )
        )
    return out


def scrape_bestbuy_api(payload: str) -> list[Listing]:
    data = json.loads(payload)
    out: list[Listing] = []
    for prod in data.get("products", []):
        title = str(prod.get("name") or "").strip()
        sku = str(prod.get("sku") or "").strip()
        price = prod.get("salePrice")
        if not title or not sku or price in (None, "") or "macbook" not in title.lower():
            continue
        out.append(
            make_listing(
                "bestbuy",
                sku,
                title,
                f"https://www.bestbuy.com/site/-/{sku}.p?skuId={sku}",
                float(price),
                text=title,
                in_stock=bool(prod.get("onlineAvailability", True)),
                retailer="Best Buy",
            )
        )
    return out


def scrape_microcenter(html: str) -> list[Listing]:
    soup = BeautifulSoup(html, "html.parser")
    found: dict[str, Listing] = {}
    for anchor in soup.select("a[href*='/product/']"):
        title = _title_for_anchor(anchor)
        if "macbook" not in title.lower():
            continue
        card = _closest_price_container(anchor)
        if card is None:
            continue
        text = card.get_text(" ", strip=True)
        price = _money_after_label(
            text, ("Our price", "Today's price", "Todays price", "Sale Price")
        ) or _structured_price(card)
        if price is None:
            continue
        url = urljoin("https://www.microcenter.com", str(anchor.get("href") or ""))
        sid = stable_id(url.split("?")[0])
        found[sid] = make_listing(
            "microcenter",
            sid,
            title,
            url,
            price,
            text=text,
            in_stock=not bool(_OUT_RE.search(text)),
            retailer="Micro Center",
        )
    return list(found.values())


def scrape_amazon(html: str) -> list[Listing]:
    soup = BeautifulSoup(html, "html.parser")
    out: list[Listing] = []
    for card in soup.select('div[data-component-type="s-search-result"][data-asin]'):
        asin = str(card.get("data-asin") or "").strip()
        h2 = card.select_one("h2")
        anchor = card.select_one("h2 a")
        price_el = card.select_one(".a-price .a-offscreen")
        if not asin or not h2 or not anchor or not price_el:
            continue
        title = h2.get_text(" ", strip=True)
        price = parse_price(price_el.get_text(" ", strip=True))
        if "macbook" in title.lower() and price:
            out.append(
                make_listing(
                    "amazon",
                    asin,
                    title,
                    urljoin("https://www.amazon.com", str(anchor.get("href") or "")),
                    price,
                    text=card.get_text(" ", strip=True),
                    retailer="Amazon",
                )
            )
    return out


def scrape_adorama(html: str) -> list[Listing]:
    soup = BeautifulSoup(html, "html.parser")
    found: dict[str, Listing] = {}
    for anchor in soup.select("a[href*='/p/']"):
        href = str(anchor.get("href") or "")
        if not href or "/used-" in href.lower() or href.lower().startswith("/used"):
            continue
        title = _title_for_anchor(anchor)
        if "macbook" not in title.lower():
            continue
        card = _closest_price_container(anchor)
        if card is None:
            continue
        text = card.get_text(" ", strip=True)
        price = _money_after_label(text, ("Our Price", "Sale Price", "Price")) or _structured_price(card)
        if price is None:
            continue
        url = urljoin("https://www.adorama.com", href)
        sid = stable_id(url.split("?")[0])
        found[sid] = make_listing(
            "adorama",
            sid,
            title,
            url,
            price,
            text=text,
            in_stock=not bool(_OUT_RE.search(text)),
            retailer="Adorama",
        )
    return list(found.values())


def scrape_expercom(payload: str) -> list[Listing]:
    data = json.loads(payload)
    out: dict[str, Listing] = {}
    for prod in data.get("products", []):
        title = str(prod.get("title") or "").strip()
        handle = str(prod.get("handle") or "").strip()
        if not title or not handle or "macbook" not in title.lower():
            continue
        raw_tags = prod.get("tags") or []
        tags = " ".join(str(t) for t in raw_tags) if isinstance(raw_tags, list) else str(raw_tags)
        prod_type = str(prod.get("product_type") or "")
        variants = prod.get("variants") or []
        base_url = f"https://www.expercom.com/products/{handle}"
        for var in variants:
            sid = str(var.get("id") or prod.get("id") or "").strip()
            price_raw = var.get("price")
            if not sid or price_raw in (None, ""):
                continue
            try:
                price = float(price_raw)
            except (TypeError, ValueError):
                continue
            v_title = str(var.get("title") or "").strip()
            full_title = title if v_title in ("", "Default Title") else f"{title} ({v_title})"
            url = base_url if len(variants) == 1 else f"{base_url}?variant={sid}"
            out[sid] = make_listing(
                "expercom",
                sid,
                full_title,
                url,
                price,
                text=f"{full_title} {prod_type} {tags}".strip(),
                in_stock=bool(var.get("available", False)),
                retailer="Expercom",
            )
    return list(out.values())


# ---------------------------------------------------------------------------
# 7. Official eBay Browse API (optional EBAY_CLIENT_ID + EBAY_CLIENT_SECRET)
# ---------------------------------------------------------------------------


EBAY_SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
EBAY_ITEM_URL = "https://api.ebay.com/buy/browse/v1/item/"
EBAY_CONDITION_MAP = {
    "1000": "new",
    "2000": "very_good_refurbished",  # Certified - Refurbished
    "2010": "very_good_refurbished",  # Excellent - Refurbished
    "2020": "very_good_refurbished",  # Very Good - Refurbished
}
EBAY_CONDITION_IDS = "1000|2000|2010|2020"
EBAY_SEARCH_CALLS_PER_CYCLE = 3
EBAY_MAX_CACHE_ENTRIES = 150

# Red flags in seller-written condition notes. Negated mentions ("no MDM", "iCloud lock removed") are ignored.
_DESC_RED_FLAGS = (
    "for parts",
    "parts only",
    "not working",
    "activation lock",
    "activation locked",
    "icloud lock",
    "icloud locked",
    "mdm",
    "remote management",
    "liquid damage",
    "water damage",
    "cracked",
    "broken",
    "no power",
    "dead pixel",
    "screen burn",
    "service battery",
    "service recommended",
)
_NEGATION_BEFORE_RE = re.compile(
    r"\b(?:no|not|never|without|free\s+(?:of|from)|isn'?t|aren'?t|wasn'?t|zero|0)\b[^.;!\n]{0,25}$", re.I
)
_NEGATION_AFTER_RE = re.compile(r"^[^.;!\n]{0,15}\b(?:removed|off|free|disabled|none|clear(?:ed)?)\b", re.I)
_BATTERY_PCT_RE = re.compile(
    r"battery\s*(?:health|capacity|condition)?\s*(?:[:\-=]|is|at|of)?\s*"
    r"(?:(?:at\s+least|minimum(?:\s+of)?|min\.?|over|above)\s*)?(\d{2,3})\s*%"
    r"|(\d{2,3})\s*%\s*battery",
    re.I,
)
_BATTERY_MIN_RE = re.compile(
    r"(?:at\s+least|minimum|min\.?|over|above)\s*(?:of\s*)?$|^\s*(?:\+|or\s+(?:higher|more|above|better|greater))",
    re.I,
)
_CYCLE_RE = re.compile(
    r"cycle\s*count\s*(?:[:\-=]|is|of|at)?\s*(\d{1,4})\b|\b(\d{1,4})\s*(?:battery\s+)?cycles?\b", re.I
)
_PCT_OFF_RE = re.compile(r"(\d{1,2})\s*%\s*off", re.I)
_MAX_OFF_RE = re.compile(r"max(?:imum)?\.?\s*(?:discount\s*)?\$\s*([0-9,]+(?:\.\d{2})?)", re.I)
_TAG_RE = re.compile(r"<[^>]+>")

_EBAY_MEMORY_STATE: dict[str, Any] = {}


def _seller_ok(seller: dict[str, Any], min_pct: float, min_score: int) -> tuple[bool, float, int]:
    try:
        pct = float(seller.get("feedbackPercentage"))
    except (TypeError, ValueError):
        pct = -1.0
    try:
        score = int(seller.get("feedbackScore"))
    except (TypeError, ValueError):
        score = -1
    ok = (min_pct <= 0 or pct >= min_pct) and (min_score <= 0 or score >= min_score)
    return ok, pct, score


def scrape_ebay_api(
    payload: str,
    *,
    min_feedback_pct: float = 0.0,
    min_feedback_score: int = 0,
) -> list[Listing]:
    data = json.loads(payload)
    out: list[Listing] = []
    for item in data.get("itemSummaries", []):
        title = str(item.get("title") or "").strip()
        item_id = str(item.get("itemId") or "").strip()
        url = str(item.get("itemWebUrl") or "").strip()
        price_obj = item.get("price") or {}
        if price_obj.get("currency") != "USD":
            continue
        try:
            price = float(price_obj["value"])
        except (KeyError, TypeError, ValueError):
            continue
        shipping = item.get("shippingOptions") or []
        if shipping:
            ship_cost = (shipping[0].get("shippingCost") or {}).get("value")
            if ship_cost is not None:
                try:
                    price += float(ship_cost)
                except (TypeError, ValueError):
                    pass

        seller_ok, fb_pct, fb_score = _seller_ok(
            item.get("seller") or {}, min_feedback_pct, min_feedback_score
        )
        if not seller_ok:
            continue

        buying_opts = set(item.get("buyingOptions") or [])
        buy_now = "FIXED_PRICE" in buying_opts
        cond_id = str(item.get("conditionId") or "")
        if cond_id:
            # eBay's structured condition is authoritative; anything unmapped (Open Box, Used...) is out.
            cond = EBAY_CONDITION_MAP.get(cond_id, "excluded")
        else:
            cond = classify_condition(f"{item.get('condition', '')} {title}")
        if not title or not item_id or not url:
            continue
        out.append(
            make_listing(
                "ebay",
                item_id,
                title,
                url,
                price,
                text=f"{title} {item.get('condition', '')}",
                condition=cond,
                in_stock=True,
                buy_now=buy_now,
                retailer="eBay",
                best_offer="BEST_OFFER" in buying_opts,
                coupon_unverified=bool(item.get("availableCoupons")),
                seller_feedback_pct=fb_pct,
                seller_feedback_score=fb_score,
            )
        )
    return out


def _red_flag(text: str) -> str:
    lower = normalize_text(text).lower()
    for term in _DESC_RED_FLAGS:
        for m in re.finditer(r"\b" + re.escape(term) + r"\b", lower):
            before = lower[max(0, m.start() - 40) : m.start()]
            after = lower[m.end() : m.end() + 20]
            if _NEGATION_BEFORE_RE.search(before) or _NEGATION_AFTER_RE.search(after):
                continue
            return term
    return ""


def _battery_note(text: str) -> str:
    parts: list[str] = []
    if m := _BATTERY_PCT_RE.search(text):
        pct = int(m.group(1) or m.group(2))
        prefix = text[max(0, m.start(1 if m.group(1) else 2) - 20) : m.start(1 if m.group(1) else 2)]
        is_floor = bool(_BATTERY_MIN_RE.search(prefix) or _BATTERY_MIN_RE.search(text[m.end() : m.end() + 15]))
        if 50 <= pct <= 100:
            parts.append(f"Battery {'≥' if is_floor else ''}{pct}%")
    if m := _CYCLE_RE.search(text):
        parts.append(f"{int(m.group(1) or m.group(2))} cycles")
    return " · ".join(parts)


def _iso_to_ts(raw: str) -> float | None:
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def parse_ebay_item_detail(payload: str, *, now: float) -> dict[str, Any]:
    """Reduce a Browse API getItem response to the few derived fields we cache (<= 6 h)."""
    data = json.loads(payload)
    try:
        price = float((data.get("price") or {}).get("value"))
    except (TypeError, ValueError):
        price = 0.0

    coupon: dict[str, Any] | None = None
    for c in data.get("availableCoupons") or []:
        expires = str((c.get("constraint") or {}).get("expirationDate") or "")
        exp_ts = _iso_to_ts(expires) if expires else None
        if exp_ts is not None and exp_ts <= now:
            continue
        amount_obj = c.get("discountAmount") or {}
        discount = 0.0
        if amount_obj.get("currency", "USD") == "USD":
            try:
                discount = float(amount_obj.get("value") or 0)
            except (TypeError, ValueError):
                discount = 0.0
        message = str(c.get("message") or "")
        if discount <= 0 and price > 0 and (pm := _PCT_OFF_RE.search(message)):
            discount = price * int(pm.group(1)) / 100
            if mm := _MAX_OFF_RE.search(message):
                discount = min(discount, float(mm.group(1).replace(",", "")))
        code = str(c.get("redemptionCode") or "").strip()
        if discount > 0 and (coupon is None or discount > coupon["d"]):
            coupon = {"code": code, "d": round(discount, 2), "exp": expires, "msg": message[:120]}

    aspects = {
        str(a.get("name") or "").strip().lower(): str(a.get("value") or "")
        for a in data.get("localizedAspects") or []
    }
    chip = ""
    if m := re.search(r"\b(M[1-9])\s*(Pro|Max|Ultra)?\b", aspects.get("processor", ""), re.I):
        chip = m.group(1).upper() + (f" {m.group(2).title()}" if m.group(2) else "")
    screen = 0.0
    if m := re.search(r"(1[3-6](?:\.\d)?)", aspects.get("screen size", "")):
        screen = float(m.group(1))

    returns = data.get("returnTerms") or {}
    accepted = returns.get("returnsAccepted")
    returns_note = ""
    if accepted is True:
        period = returns.get("returnPeriod") or {}
        days = period.get("value")
        payer = "seller pays" if returns.get("returnShippingCostPayer") == "SELLER" else "buyer pays"
        returns_note = f"{days}-day returns ({payer})" if days else "Returns accepted"
    elif accepted is False:
        returns_note = "No returns"

    descriptor_text = " ".join(
        str(v.get("content") or "")
        for d in data.get("conditionDescriptors") or []
        for v in (d.get("values") or [])
    )
    seller_text = " ".join(
        str(x or "")
        for x in (data.get("conditionDescription"), data.get("shortDescription"), descriptor_text)
    )
    full_desc = _TAG_RE.sub(" ", str(data.get("description") or ""))[:20000]

    return {
        "t": now,
        "p": price,
        "coupon": coupon,
        "mem": parse_memory(aspects.get("ram size")),
        "ssd": parse_capacity(aspects.get("ssd capacity") or aspects.get("hard drive capacity")),
        "chip": chip,
        "in": screen,
        "ret": returns_note,
        "ret_ok": accepted,
        "flag": _red_flag(seller_text),
        "batt": _battery_note(f"{seller_text} {full_desc}"),
    }


def apply_ebay_detail(item: Listing, detail: dict[str, Any], settings: Settings, *, now: float) -> Listing:
    if detail.get("err"):
        return item
    notes = [n for n in (detail.get("batt"), detail.get("ret")) if n]
    changes: dict[str, Any] = {}
    # Titles win; item specifics only fill gaps (sellers mis-fill aspects more often than titles).
    if not item.memory_gb and detail.get("mem"):
        changes["memory_gb"] = int(detail["mem"])
    if not item.storage_gb and detail.get("ssd"):
        changes["storage_gb"] = int(detail["ssd"])
    if not item.chip and detail.get("chip"):
        changes["chip"] = str(detail["chip"])
    if not item.display_inches and detail.get("in"):
        changes["display_inches"] = float(detail["in"])

    if detail.get("flag"):
        changes["condition"] = "excluded"
        notes.insert(0, f"Excluded: condition notes mention '{detail['flag']}'")
    elif settings.ebay_require_returns and detail.get("ret_ok") is False:
        changes["condition"] = "excluded"

    coupon = detail.get("coupon")
    exp_ts = _iso_to_ts(coupon.get("exp", "")) if coupon else None
    if coupon and (exp_ts is None or exp_ts > now) and float(coupon.get("d") or 0) > 0:
        discount = min(float(coupon["d"]), item.price)
        changes.update(
            price=round(item.price - discount, 2),
            list_price=item.price,
            coupon_code=str(coupon.get("code") or ""),
            coupon_discount=round(discount, 2),
            coupon_expires=str(coupon.get("exp") or ""),
            coupon_unverified=False,
        )
    elif item.coupon_unverified:
        # getItem showed no usable public coupon (expired, member-only or auto-applied elsewhere).
        changes["coupon_unverified"] = False
    if notes:
        changes["notes"] = " · ".join(notes)
    return replace(item, **changes) if changes else item


def _enrichment_priority(item: Listing, settings: Settings) -> int | None:
    """Which search results deserve a 1-call getItem lookup (lower = sooner). None = skip."""
    if not item.buy_now or item.model != "MacBook Pro" or item.condition not in settings.allowed_conditions:
        return None
    if item.display_inches and not 16.0 <= item.display_inches <= 16.9:
        return None
    if item.chip and " ".join(item.chip.upper().split()) not in settings.allowed_chips:
        return None
    if item.memory_gb and item.memory_gb < settings.min_memory_gb:
        return None
    if item.storage_gb and not settings.min_storage_gb <= item.storage_gb <= settings.max_storage_gb:
        return None
    if item.price < settings.min_price:
        return None
    specs_known = bool(item.chip and item.memory_gb and item.storage_gb and item.display_inches)
    cap = price_cap_for(item, settings) if specs_known else highest_price_cap(settings)
    if specs_known and item.price <= cap:
        return 0  # would alert: check condition notes / returns / coupon before it goes out
    if item.coupon_unverified and item.price <= cap + settings.ebay_search_headroom:
        return 1  # a coupon might pull it under the cap
    if specs_known and item.best_offer and item.price <= cap + settings.best_offer_headroom:
        return 2  # negotiation target
    if not specs_known and item.price <= cap + max(settings.ebay_search_headroom, settings.best_offer_headroom):
        return 3  # title too vague; item specifics may complete it
    return None


def _ebay_day(now: float) -> tuple[str, int]:
    """eBay's Browse quota resets at midnight US Pacific (08:00 UTC in winter)."""
    local = datetime.fromtimestamp(now - 8 * 3600, tz=timezone.utc)
    return local.strftime("%Y-%m-%d"), local.hour * 60 + local.minute


def _ebay_budget(ebay_state: dict[str, Any], now: float) -> dict[str, Any]:
    day, minute_of_day = _ebay_day(now)
    budget = ebay_state.get("budget") or {}
    if budget.get("day") != day:
        # No record for today: assume the scheduler has been searching all day so far (conservative).
        known_yesterday = bool(budget)
        budget = {
            "day": day,
            "calls": 0 if known_yesterday else EBAY_SEARCH_CALLS_PER_CYCLE * minute_of_day,
            "lookups": 0,
        }
        ebay_state["budget"] = budget
    return budget


def ebay_lookup_allowance(settings: Settings, ebay_state: dict[str, Any], now: float) -> int:
    """getItem calls we can spend now while still reserving every remaining search call today."""
    budget = _ebay_budget(ebay_state, now)
    _, minute_of_day = _ebay_day(now)
    reserved = EBAY_SEARCH_CALLS_PER_CYCLE * max(0, 1440 - minute_of_day - 1)
    spare = settings.ebay_daily_call_budget - int(budget["calls"]) - reserved
    return max(0, min(settings.ebay_max_lookups_per_cycle, spare))


def _prune_ebay_cache(cache: dict[str, Any], settings: Settings, now: float) -> None:
    ttl = settings.ebay_cache_hours * 3600
    for key in [k for k, v in cache.items() if now - float(v.get("t", 0)) >= ttl]:
        del cache[key]
    if len(cache) > EBAY_MAX_CACHE_ENTRIES:
        for key, _ in sorted(cache.items(), key=lambda kv: float(kv[1].get("t", 0)))[
            : len(cache) - EBAY_MAX_CACHE_ENTRIES
        ]:
            del cache[key]


def _get_ebay_token(client: Client, client_id: str, client_secret: str) -> str:
    now = time.time()
    if _EBAY_TOKEN_CACHE["token"] and now < float(_EBAY_TOKEN_CACHE["expires_at"]) - 60:
        return str(_EBAY_TOKEN_CACHE["token"])

    creds = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
    status, body = client.post(
        "https://api.ebay.com/identity/v1/oauth2/token",
        data={
            "grant_type": "client_credentials",
            "scope": "https://api.ebay.com/oauth/api_scope",
        },
        headers={
            "Authorization": f"Basic {creds}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    if status >= 400:
        raise RuntimeError(f"eBay OAuth HTTP {status}")
    tok = json.loads(body)
    access_token = str(tok["access_token"])
    _EBAY_TOKEN_CACHE["token"] = access_token
    _EBAY_TOKEN_CACHE["expires_at"] = now + float(tok.get("expires_in", 7200))
    return access_token


def fetch_ebay_api(
    client: Client,
    settings: Settings,
    *,
    now: float | None = None,
    ebay_state: dict[str, Any] | None = None,
) -> list[Listing]:
    ts = time.time() if now is None else now
    if ebay_state is None:
        ebay_state = _EBAY_MEMORY_STATE
    cache: dict[str, Any] = ebay_state.setdefault("items", {})
    _prune_ebay_cache(cache, settings, ts)
    budget = _ebay_budget(ebay_state, ts)

    token = _get_ebay_token(client, settings.ebay_client_id, settings.ebay_client_secret)
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    found: dict[str, Listing] = {}
    lo = int(settings.min_price)
    # Search above the alert cap so coupons and Best Offer can bring listings into range.
    hi = int(
        highest_price_cap(settings)
        + max(settings.ebay_search_headroom, settings.best_offer_headroom, 0)
    )
    filter_expr = (
        f"buyingOptions:{{FIXED_PRICE}},price:[{lo}..{hi}],priceCurrency:USD,"
        f"conditionIds:{{{EBAY_CONDITION_IDS}}}"
    )
    # Run 3 queries per 1-minute cycle (4,320 calls/day < 5,000/day limit):
    # - M4 & M5 broad feeds sorted by newlyListed every minute (catches fresh drops immediately)
    # - 1 rotating high-RAM Best-Match query every minute (catches older price-dropped stock)
    minute = int(ts // 60)
    ram_queries = (
        "MacBook Pro 16 M4 48GB",
        "MacBook Pro 16 M4 Max 36GB",
        "MacBook Pro 16 M5 48GB",
        "MacBook Pro 16 64GB",
    )
    ebay_queries: tuple[tuple[str, str | None], ...] = (
        ("MacBook Pro 16 M4", "newlyListed"),
        ("MacBook Pro 16 M5", "newlyListed"),
        (ram_queries[minute % len(ram_queries)], None),
    )

    def _fetch_one(spec: tuple[str, str | None]) -> list[Listing]:
        query, sort_order = spec
        query_params: dict[str, str] = {
            "q": query,
            "category_ids": "111422",
            "filter": filter_expr,
            "limit": "200",
        }
        if sort_order:
            query_params["sort"] = sort_order
        raw = client.get(f"{EBAY_SEARCH_URL}?{urlencode(query_params)}", headers=headers)
        return scrape_ebay_api(
            raw,
            min_feedback_pct=settings.ebay_min_feedback_pct,
            min_feedback_score=settings.ebay_min_feedback_score,
        )

    budget["calls"] = int(budget["calls"]) + len(ebay_queries)
    failures: list[str] = []
    with ThreadPoolExecutor(max_workers=len(ebay_queries)) as pool:
        futs = [pool.submit(_fetch_one, q) for q in ebay_queries]
        for fut in as_completed(futs):
            try:
                for item in fut.result():
                    if item.source_id not in found or item.price < found[item.source_id].price:
                        found[item.source_id] = item
            except Exception as exc:
                failures.append(str(exc))
    if failures and not found:
        raise RuntimeError(failures[-1])

    # Lazy getItem enrichment: only promising candidates, cached <= 6 h, within the daily budget.
    def _cached(item: Listing) -> dict[str, Any] | None:
        entry = cache.get(item.source_id)
        # Re-check when the asking price moved since the lookup (coupon math / notes may differ).
        if entry and abs(float(entry.get("sp", item.price)) - item.price) <= 0.01:
            return entry
        return None

    pending: list[tuple[int, float, Listing]] = []
    for item in found.values():
        prio = _enrichment_priority(item, settings)
        if prio is None:
            continue
        entry = _cached(item)
        if entry is not None:
            found[item.source_id] = apply_ebay_detail(item, entry, settings, now=ts)
        else:
            pending.append((prio, item.price, item))
    pending.sort(key=lambda x: (x[0], x[1]))
    allowance = ebay_lookup_allowance(settings, ebay_state, ts)
    selected = [item for _, _, item in pending[:allowance]]

    def _lookup(item: Listing) -> tuple[Listing, dict[str, Any]]:
        try:
            raw = client.get(EBAY_ITEM_URL + quote(item.source_id, safe=""), headers=headers)
            return item, parse_ebay_item_detail(raw, now=ts)
        except Exception as exc:
            LOG.info("ebay getItem %s failed: %s", item.source_id, exc)
            return item, {"t": ts, "err": True}

    if selected:
        budget["calls"] = int(budget["calls"]) + len(selected)
        budget["lookups"] = int(budget.get("lookups", 0)) + len(selected)
        with ThreadPoolExecutor(max_workers=min(5, len(selected))) as pool:
            for item, detail in pool.map(_lookup, selected):
                detail["sp"] = item.price
                cache[item.source_id] = detail
                found[item.source_id] = apply_ebay_detail(item, detail, settings, now=ts)
    if pending[allowance:]:
        LOG.info("ebay: %d getItem candidates deferred (budget/cycle cap)", len(pending) - allowance)
    return list(found.values())


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _fetch_bestbuy_api(client: Client, api_key: str) -> list[Listing]:
    url = (
        "https://api.bestbuy.com/v1/products(search=MacBook%20Pro%2016&manufacturer=Apple&active=true)?"
        + urlencode(
            {
                "format": "json",
                "show": "sku,name,salePrice,onlineAvailability",
                "sort": "salePrice.asc",
                "pageSize": "100",
                "apiKey": api_key,
            }
        )
    )
    # Never include url in error messages so the API key stays out of logs.
    try:
        raw = client.get(url, headers={"Accept": "application/json"})
    except Exception as exc:
        raise RuntimeError(str(exc).split("?")[0]) from exc
    items = scrape_bestbuy_api(raw)
    if not items:
        raise RuntimeError("Best Buy Products API returned 0 listings")
    return items


def _fetch_with_profiles(
    client: Client,
    url: str,
    parser: Callable[[str], list[Listing]],
    profiles: tuple[str, ...] = ("chrome", "safari"),
) -> list[Listing]:
    failures: list[str] = []
    for profile in profiles:
        try:
            html = client.get(url, profile=profile)
            items = parser(html)
            if items:
                return items
            failures.append(f"{profile}: parsed 0 listings")
        except Exception as exc:
            failures.append(f"{profile}: {exc}")
    raise RuntimeError("; ".join(failures))


def _merge(found: dict[str, Listing], items: list[Listing]) -> None:
    for item in items:
        if item.key not in found or item.price < found[item.key].price:
            found[item.key] = item


def scrape_all_sources(
    client: Client,
    settings: Settings,
    *,
    ebay_state: dict[str, Any] | None = None,
) -> tuple[list[Listing], dict[str, str], tuple[str, ...]]:
    found: dict[str, Listing] = {}
    errors: dict[str, str] = {}
    tasks: list[tuple[str, Callable[[], tuple[list[Listing], str | None]]]] = []

    def make_multi_runner(
        source: str,
        urls: tuple[str, ...],
        fetcher: Callable[[str], list[Listing]],
        *,
        require_non_empty: bool = True,
    ) -> Callable[[], tuple[list[Listing], str | None]]:
        def _run() -> tuple[list[Listing], str | None]:
            collected: list[Listing] = []
            failures: list[str] = []
            if len(urls) == 1:
                try:
                    collected.extend(fetcher(urls[0]))
                except Exception as exc:
                    failures.append(str(exc))
            else:
                with ThreadPoolExecutor(max_workers=min(4, len(urls))) as url_pool:
                    futs = [url_pool.submit(fetcher, u) for u in urls]
                    for fut in as_completed(futs):
                        try:
                            collected.extend(fut.result())
                        except Exception as exc:
                            failures.append(str(exc))
            if collected:
                LOG.info("%s: parsed %d listings", source, len(collected))
                return collected, None
            if failures or require_non_empty:
                msg = failures[-1] if failures else "parsed 0 listings"
                LOG.warning("%s failed: %s", source, msg)
                return [], msg
            return [], None

        return _run

    # Always-on cloud-safe sources
    tasks.append(
        (
            "apple_refurb",
            make_multi_runner(
                "apple_refurb",
                (APPLE_REFURB_URL,),
                lambda u: scrape_apple_refurb(client.get(u)),
            ),
        )
    )
    if settings.enable_appleinsider:
        tasks.append(
            (
                "appleinsider",
                make_multi_runner(
                    "appleinsider",
                    APPLEINSIDER_URLS,
                    lambda u: scrape_appleinsider(client.get(u), page_url=u),
                ),
            )
        )
    tasks.append(
        (
            "owc",
            make_multi_runner(
                "owc",
                OWC_URLS,
                lambda u: scrape_owc(client.get(u), page_url=u),
            ),
        )
    )
    tasks.append(
        (
            "abt",
            make_multi_runner(
                "abt",
                ABT_URLS,
                lambda u: scrape_abt(client.get(u)),
            ),
        )
    )
    tasks.append(
        (
            "slickdeals",
            make_multi_runner(
                "slickdeals",
                SLICKDEALS_RSS_URLS,
                lambda u: scrape_slickdeals_rss(client.get(u)),
                require_non_empty=False,
            ),
        )
    )
    tasks.append(
        (
            "expercom",
            make_multi_runner(
                "expercom",
                EXPERCOM_URLS,
                lambda u: scrape_expercom(client.get(u, headers={"Accept": "application/json"})),
            ),
        )
    )

    # Optional / browser-impersonated / API sources
    if settings.bestbuy_api_key or settings.enable_bestbuy_html:

        def _run_bestbuy() -> tuple[list[Listing], str | None]:
            bb_items: dict[str, Listing] = {}
            bb_errs: list[str] = []
            if settings.bestbuy_api_key:
                try:
                    for item in _fetch_bestbuy_api(client, settings.bestbuy_api_key):
                        bb_items[item.key] = item
                except Exception as exc:
                    bb_errs.append(str(exc))
            if not bb_items and settings.enable_bestbuy_html:
                ssr_by_sku: dict[str, dict[str, Any]] = {}
                all_card_skus: list[str] = []

                def _fetch_bb_page(url: str) -> tuple[list[Listing], dict[str, dict[str, Any]], list[str]]:
                    html = client.get(url, profile="chrome")
                    page_ssr, page_skus = _parse_bestbuy_ssr(html)
                    page_items = list(_listings_from_bestbuy_ssr(page_ssr).values())
                    if not page_items and not page_skus:
                        page_items = scrape_bestbuy_html(html)
                    return page_items, page_ssr, page_skus

                with ThreadPoolExecutor(max_workers=min(4, len(BESTBUY_URLS))) as bb_pool:
                    futs = [bb_pool.submit(_fetch_bb_page, u) for u in BESTBUY_URLS]
                    for fut in as_completed(futs):
                        try:
                            page_items, page_ssr, page_skus = fut.result()
                            _merge(bb_items, page_items)
                            for sku, meta in page_ssr.items():
                                cur = ssr_by_sku.setdefault(sku, {})
                                for k2, v2 in meta.items():
                                    if v2 is not None and (k2 not in cur or cur[k2] is None):
                                        cur[k2] = v2
                            for sku in page_skus:
                                if sku not in all_card_skus:
                                    all_card_skus.append(sku)
                        except Exception as exc:
                            bb_errs.append(str(exc))

                priced_skus = {item.source_id for item in bb_items.values()}
                missing_skus = [sku for sku in all_card_skus if sku not in priced_skus]
                if missing_skus:
                    chunks = [missing_skus[i : i + 20] for i in range(0, len(missing_skus), 20)]
                    with ThreadPoolExecutor(max_workers=min(4, len(chunks))) as pb_pool:
                        pb_futs = [
                            pb_pool.submit(client.get, BESTBUY_PRICEBLOCKS_URL + ",".join(chunk), profile="chrome")
                            for chunk in chunks
                        ]
                        for fut in as_completed(pb_futs):
                            try:
                                _merge(bb_items, scrape_bestbuy_priceblocks(fut.result(), ssr_by_sku=ssr_by_sku))
                            except Exception as exc:
                                bb_errs.append(str(exc))

            if bb_items:
                LOG.info("bestbuy: parsed %d listings", len(bb_items))
                return list(bb_items.values()), None
            return [], bb_errs[-1] if bb_errs else "parsed 0 listings"

        tasks.append(("bestbuy", _run_bestbuy))

    if settings.ebay_client_id and settings.ebay_client_secret:

        def _run_ebay() -> tuple[list[Listing], str | None]:
            try:
                ebay_items = fetch_ebay_api(client, settings, ebay_state=ebay_state)
                LOG.info("ebay: parsed %d listings", len(ebay_items))
                return ebay_items, None
            except Exception as exc:
                return [], str(exc)

        tasks.append(("ebay", _run_ebay))

    if settings.enable_bh:
        tasks.append(
            ("bh", make_multi_runner("bh", BH_URLS, lambda u: _fetch_with_profiles(client, u, scrape_bh)))
        )

    if settings.enable_microcenter:
        tasks.append(
            (
                "microcenter",
                make_multi_runner(
                    "microcenter",
                    MICROCENTER_URLS,
                    lambda u: _fetch_with_profiles(client, u, scrape_microcenter),
                ),
            )
        )

    if settings.enable_amazon:
        tasks.append(
            (
                "amazon",
                make_multi_runner(
                    "amazon",
                    AMAZON_URLS,
                    lambda u: _fetch_with_profiles(client, u, scrape_amazon, ("safari", "chrome")),
                ),
            )
        )

    if settings.enable_adorama:
        tasks.append(
            (
                "adorama",
                make_multi_runner(
                    "adorama",
                    ADORAMA_URLS,
                    lambda u: _fetch_with_profiles(client, u, scrape_adorama),
                ),
            )
        )

    active_sources = tuple(source for source, _ in tasks)
    with ThreadPoolExecutor(max_workers=min(8, len(tasks) or 1)) as pool:
        future_map = {pool.submit(fn): source for source, fn in tasks}
        for future in as_completed(future_map):
            source = future_map[future]
            try:
                items, err = future.result()
                _merge(found, items)
                if err:
                    errors[source] = err
            except Exception as exc:
                LOG.warning("%s worker failed: %s", source, exc)
                errors[source] = str(exc)

    return list(found.values()), errors, active_sources
