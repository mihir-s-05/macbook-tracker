#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

try:
    from curl_cffi import requests as http

    HAS_CURL_CFFI = True
except ImportError:  # local runs & unit tests can run without curl-cffi
    import requests as http  # type: ignore[no-redef]

    HAS_CURL_CFFI = False

LOG = logging.getLogger("macbook-tracker")

UNICODE_DASH_RE = re.compile(r"[\u2010\u2011\u2012\u2013\u2014\u2212]")
MONEY_RE = re.compile(r"\$\s*([0-9]{1,3}(?:,[0-9]{3})*(?:\.\d{2})?|[0-9]{3,5}(?:\.\d{2})?)")
DISCOUNT_MONEY_RE = re.compile(
    r"(?:save|off|discount|rebate|coupon|credit)\s*:?\s*\$\s*[0-9,]+(?:\.\d{2})?"
    r"|\$\s*[0-9,]+(?:\.\d{2})?\s*(?:off\b|\+|coupon|rebate|discount|cash\s*back|shipping)",
    re.I,
)

CHIP_RE = re.compile(r"\b(M[1-9])\s*(Pro|Max|Ultra)?\b", re.I)
MODEL_RE = re.compile(r"\bMacBook\s+(Air|Pro)\b", re.I)
DISPLAY_INCH_RE = re.compile(
    r"(?<!\d)(1[3456](?:\.\d)?)\s*(?:[- ]?inch(?:es)?|[- ]?in\b|[\"”″])",
    re.I,
)
MODEL_DISPLAY_RE = re.compile(r"\bMacBook\s+(?:Pro|Air)\s+(1[3456](?:\.\d)?)\b", re.I)

MEMORY_PATTERNS = (
    re.compile(r"\b(\d{2,3})\s*GB\s+(?:Unified\s+)?(?:Memory|RAM)\b", re.I),
    re.compile(r"\b(?:Unified\s+)?(?:Memory|RAM)\s*[:|-]?\s*(\d{2,3})\s*GB\b", re.I),
    re.compile(r"\b(\d{2,3})\s*GB\s+Unified\b", re.I),
    re.compile(
        r"\b(16|18|24|32|36|48|64|96|128)\s*GB\b(?!\s*(?:SSD|NVMe|Storage|Flash|Hard\s+Drive))",
        re.I,
    ),
)

STORAGE_PATTERNS = (
    re.compile(r"\b(\d+(?:\.\d+)?)\s*(TB|GB)\s+(?:PCIe\s+)?(?:NVMe\s+)?(?:SSD|Storage|Solid\s+State\s+Drive)\b", re.I),
    re.compile(r"\b(?:SSD|Storage|Solid\s+State\s+Drive)\s*[:|-]?\s*(\d+(?:\.\d+)?)\s*(TB|GB)\b", re.I),
    re.compile(r"\b([1248](?:\.0)?)\s*(TB)\b", re.I),
    re.compile(r"\b(256|512|1000|1024|2000|2048)\s*(GB)\b", re.I),
)

BAD_CONDITION_TERMS = (
    "for parts",
    "parts only",
    "not working",
    "broken",
    "cracked",
    "damaged",
    "liquid damage",
    "water damage",
    "mdm",
    "remote management",
    "icloud locked",
    "activation lock",
    "bad lcd",
    "dead pixel",
    "no power",
    "as-is",
    "as is",
    "open-box fair",
    "open box fair",
    "open-box satisfactory",
    "open box satisfactory",
    "fair condition",
    "condition: fair",
    "used, fair",
    "used - fair",
    "refurbished - fair",
    "acceptable condition",
    "condition: acceptable",
    "used, acceptable",
    "used - acceptable",
    "poor condition",
    "scratch and dent",
    "scratch & dent",
    "heavy wear",
    "grade c",
    "grade b-",
)

VERY_GOOD_REFURB_TERMS = (
    "apple certified refurbished",
    "certified refurbished",
    "very good - refurbished",
    "very good refurbished",
    "refurbished - very good",
    "refurbished (very good)",
    "excellent - refurbished",
    "excellent refurbished",
    "refurbished - excellent",
    "refurbished (excellent)",
    "renewed premium",
    "open-box excellent",
    "open box excellent",
    "open-box - excellent",
    "open box - excellent",
    "used, excellent",
    "used - excellent",
    "used, very good",
    "used - very good",
    "used, premium",
    "premium condition",
    "like new",
    "mint condition",
    "grade a",
)

GENERIC_USED_TERMS = (
    "refurbished",
    "renewed",
    "open-box",
    "open box",
    "pre-owned",
    "preowned",
    "used",
)

NON_BUY_NOW_TERMS = (
    "auction",
    "bid now",
    "starting bid",
    "reserve not met",
    "place bid",
)

SOURCE_DISPLAY_NAMES = {
    "apple_refurb": "Apple Certified Refurbished",
    "appleinsider": "AppleInsider Price Guide",
    "expercom": "Expercom",
    "owc": "OWC (MacSales)",
    "abt": "Abt Electronics",
    "slickdeals": "Slickdeals",
    "bh": "B&H Photo",
    "bestbuy": "Best Buy",
    "microcenter": "Micro Center",
    "ebay": "eBay",
    "amazon": "Amazon",
    "adorama": "Adorama",
}


def normalize_text(text: str) -> str:
    return " ".join(UNICODE_DASH_RE.sub("-", text).replace("\u00a0", " ").split())


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw or raw == "auto":
        return default
    return raw in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Listing:
    source: str
    source_id: str
    title: str
    url: str
    price: float
    memory_gb: int
    storage_gb: int
    chip: str
    model: str
    display_inches: float
    condition: str
    in_stock: bool = True
    buy_now: bool = True
    retailer: str = ""
    # Price before a confirmed coupon (0 = no coupon applied; `price` is what you'd pay).
    list_price: float = 0.0
    coupon_code: str = ""
    coupon_discount: float = 0.0
    coupon_expires: str = ""
    # eBay listing accepts Best Offer (negotiation opportunity above the buy-now cap).
    best_offer: bool = False
    # Coupon advertised in search results but not (yet) verified via getItem.
    coupon_unverified: bool = False
    seller_feedback_pct: float = -1.0
    seller_feedback_score: int = -1
    notes: str = ""

    @property
    def key(self) -> str:
        return f"{self.source}:{self.source_id}"


@dataclass(frozen=True)
class Settings:
    min_price: float = 1200.0
    max_price: float = 2500.0
    min_memory_gb: int = 36
    min_storage_gb: int = 1000
    max_storage_gb: int = 2048
    allowed_chips: tuple[str, ...] = ("M4 PRO", "M4 MAX", "M5 PRO", "M5 MAX")
    allowed_conditions: tuple[str, ...] = (
        "new",
        "apple_certified_refurbished",
        "very_good_refurbished",
        "open_box",
    )
    poll_seconds: int = 60
    timeout: int = 20
    state_path: str = "./data/state.json"
    realert_hours: float = 6.0
    ntfy_server: str = "https://ntfy.sh"
    ntfy_topic: str = ""
    ntfy_token: str = ""
    run_once: bool = False
    port: int = 0
    bestbuy_api_key: str = ""
    ebay_client_id: str = ""
    ebay_client_secret: str = ""
    enable_appleinsider: bool = True
    enable_bh: bool = False
    enable_bestbuy_html: bool = True
    enable_microcenter: bool = False
    enable_amazon: bool = False
    enable_adorama: bool = False
    source_alert_after: int = 3
    source_realert_hours: float = 6.0
    # Per-config buy-now caps, e.g. (("M4 MAX", 48, 0, 2700.0),) ; 0 = wildcard.
    price_caps: tuple[tuple[str, int, int, float], ...] = ()
    # Best Offer listings up to cap + this are sent as "negotiation" alerts (0 disables).
    best_offer_headroom: float = 250.0
    offer_realert_hours: float = 24.0
    # eBay search reaches this far above the highest cap so coupons can pull listings under it.
    ebay_search_headroom: float = 350.0
    ebay_min_feedback_pct: float = 98.0
    ebay_min_feedback_score: int = 50
    ebay_daily_call_budget: int = 4900
    ebay_max_lookups_per_cycle: int = 5
    ebay_cache_hours: float = 6.0
    ebay_require_returns: bool = False

    @classmethod
    def from_env(cls) -> "Settings":
        allowed_chips = tuple(
            " ".join(x.strip().upper().split())
            for x in os.getenv("ALLOWED_CHIPS", "M4 Pro,M4 Max,M5 Pro,M5 Max").split(",")
            if x.strip()
        )
        allowed_conditions = tuple(
            x.strip().lower()
            for x in os.getenv(
                "ALLOWED_CONDITIONS",
                "new,apple_certified_refurbished,very_good_refurbished,open_box",
            ).split(",")
            if x.strip()
        )
        ntfy_token = os.getenv("NTFY_TOKEN", "").strip()
        if ntfy_token and not ntfy_token.startswith("tk_"):
            LOG.warning("Ignoring NTFY_TOKEN because it does not start with tk_")
            ntfy_token = ""

        return cls(
            min_price=float(os.getenv("MIN_PRICE", "1200")),
            max_price=float(os.getenv("MAX_PRICE", "2500")),
            min_memory_gb=int(os.getenv("MIN_MEMORY_GB", "36")),
            min_storage_gb=int(os.getenv("MIN_STORAGE_GB", "1000")),
            max_storage_gb=int(os.getenv("MAX_STORAGE_GB", "2048")),
            allowed_chips=allowed_chips,
            allowed_conditions=allowed_conditions,
            poll_seconds=max(60, int(os.getenv("POLL_INTERVAL_SECONDS", "60"))),
            timeout=int(os.getenv("REQUEST_TIMEOUT_SECONDS", "20")),
            state_path=os.getenv("STATE_PATH", "./data/state.json"),
            realert_hours=float(os.getenv("REALERT_AFTER_HOURS", "6")),
            ntfy_server=os.getenv("NTFY_SERVER", "https://ntfy.sh").strip().rstrip("/"),
            ntfy_topic=os.getenv("NTFY_TOPIC", "").strip(),
            ntfy_token=ntfy_token,
            run_once=os.getenv("RUN_ONCE", "false").lower() in {"1", "true", "yes", "on"},
            port=int(os.getenv("PORT", "0") or 0),
            bestbuy_api_key=os.getenv("BESTBUY_API_KEY", "").strip(),
            ebay_client_id=os.getenv("EBAY_CLIENT_ID", "").strip(),
            ebay_client_secret=os.getenv("EBAY_CLIENT_SECRET", "").strip(),
            enable_appleinsider=_parse_bool_env("ENABLE_APPLEINSIDER", True),
            enable_bh=_parse_bool_env("ENABLE_BH", False),
            enable_bestbuy_html=_parse_bool_env("ENABLE_BESTBUY_HTML", True),
            enable_microcenter=_parse_bool_env("ENABLE_MICROCENTER", False),
            enable_amazon=_parse_bool_env("ENABLE_AMAZON", False),
            enable_adorama=_parse_bool_env("ENABLE_ADORAMA", False),
            source_alert_after=max(1, int(os.getenv("SOURCE_ALERT_AFTER", "3"))),
            source_realert_hours=float(os.getenv("SOURCE_REALERT_HOURS", "6")),
            price_caps=parse_price_caps(os.getenv("PRICE_CAPS", "")),
            best_offer_headroom=float(os.getenv("BEST_OFFER_HEADROOM", "250") or 0),
            offer_realert_hours=float(os.getenv("OFFER_REALERT_HOURS", "24")),
            ebay_search_headroom=float(os.getenv("EBAY_SEARCH_HEADROOM", "350") or 0),
            ebay_min_feedback_pct=float(os.getenv("EBAY_MIN_FEEDBACK_PCT", "98") or 0),
            ebay_min_feedback_score=int(os.getenv("EBAY_MIN_FEEDBACK_SCORE", "50") or 0),
            ebay_daily_call_budget=int(os.getenv("EBAY_DAILY_CALL_BUDGET", "4900")),
            ebay_max_lookups_per_cycle=max(0, int(os.getenv("EBAY_MAX_LOOKUPS_PER_CYCLE", "5"))),
            ebay_cache_hours=min(6.0, float(os.getenv("EBAY_CACHE_HOURS", "6"))),
            ebay_require_returns=_parse_bool_env("EBAY_REQUIRE_RETURNS", False),
        )


def parse_price_caps(raw: str) -> tuple[tuple[str, int, int, float], ...]:
    """Parse PRICE_CAPS like 'M4 Max:48:2TB=2700; *:*:2TB=2650; M5 Pro:48:*=2600'.

    Each rule is CHIP:RAM:STORAGE=USD, '*' is a wildcard. Separate rules with ';'.
    When several rules match a listing the highest cap wins; no match -> MAX_PRICE.
    """
    caps: list[tuple[str, int, int, float]] = []
    for rule in re.split(r"[;\n]", raw or ""):
        rule = rule.strip()
        if not rule:
            continue
        try:
            spec, price = rule.split("=", 1)
            chip, ram, storage = (part.strip() for part in spec.split(":"))
            chip_norm = "" if chip in ("", "*") else " ".join(chip.upper().split())
            ram_gb = 0 if ram in ("", "*") else parse_memory(ram if "gb" in ram.lower() else f"{ram}GB")
            storage_gb = 0 if storage in ("", "*") else parse_capacity(
                storage if re.search(r"[tg]b", storage, re.I) else f"{storage}GB"
            )
            caps.append((chip_norm, ram_gb, storage_gb, float(price.strip().lstrip("$").replace(",", ""))))
        except ValueError:
            LOG.warning("Ignoring malformed PRICE_CAPS rule: %r", rule)
    return tuple(caps)


def _storage_matches(rule_gb: int, item_gb: int) -> bool:
    # 1 TB is reported as 1000 or 1024 depending on the retailer.
    return abs(rule_gb - item_gb) <= 48 or abs(rule_gb - item_gb) / max(rule_gb, 1) < 0.03


def price_cap_for(item: "Listing", settings: "Settings") -> float:
    chip_norm = " ".join(item.chip.upper().split())
    caps = [
        cap
        for chip, ram, storage, cap in settings.price_caps
        if (not chip or chip == chip_norm)
        and (not ram or ram == item.memory_gb)
        and (not storage or _storage_matches(storage, item.storage_gb))
    ]
    return max(caps) if caps else settings.max_price


def highest_price_cap(settings: "Settings") -> float:
    return max([settings.max_price, *(cap for *_, cap in settings.price_caps)])


class Client:
    DEFAULT_HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Cache-Control": "no-cache",
    }

    def __init__(self, timeout: int = 20):
        self.timeout = timeout
        self._local = threading.local()

    @property
    def session(self) -> Any:
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = http.Session(impersonate="chrome") if HAS_CURL_CFFI else http.Session()
            self._local.session = sess
        return sess

    def get(self, url: str, *, headers: dict[str, str] | None = None, profile: str | None = None) -> str:
        req_headers = dict(self.DEFAULT_HEADERS)
        if headers:
            req_headers.update(headers)
        if HAS_CURL_CFFI and profile:
            session = http.Session(impersonate=profile)
            response = session.get(url, timeout=self.timeout, headers=req_headers)
        elif HAS_CURL_CFFI:
            response = self.session.get(url, timeout=self.timeout, headers=req_headers)
        else:
            response = self.session.get(url, timeout=self.timeout, headers=req_headers)
        if response.status_code >= 400:
            raise RuntimeError(f"HTTP {response.status_code}: {url}")
        return response.text

    def post(
        self,
        url: str,
        *,
        data: Any = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        kwargs: dict[str, Any] = {"data": data, "headers": headers or {}, "timeout": self.timeout}
        if HAS_CURL_CFFI:
            kwargs["impersonate"] = "chrome"
        response = http.post(url, **kwargs)
        return response.status_code, response.text


def stable_id(value: str) -> str:
    return hashlib.sha1(value.encode("utf-8")).hexdigest()[:16]


def parse_price(text: str, *, min_candidate: float = 500.0) -> float | None:
    cleaned = DISCOUNT_MONEY_RE.sub(" ", normalize_text(text))
    values = [
        float(match.replace(",", ""))
        for match in MONEY_RE.findall(cleaned)
        if float(match.replace(",", "")) >= min_candidate
    ]
    return min(values) if values else None


def parse_memory(raw: str | None) -> int:
    match = re.search(r"(\d{1,3})\s*GB", raw or "", re.I)
    return int(match.group(1)) if match else 0


def parse_capacity(raw: str | None) -> int:
    match = re.search(r"(\d+(?:\.\d+)?)\s*(TB|GB)", raw or "", re.I)
    if not match:
        return 0
    amount = float(match.group(1))
    return int(round(amount * 1024 if match.group(2).upper() == "TB" else amount))


def classify_condition(text: str, *, source: str = "", default: str = "new") -> str:
    if source == "apple_refurb":
        return "apple_certified_refurbished"
    lower = normalize_text(text).lower()
    if any(term in lower for term in BAD_CONDITION_TERMS):
        return "excluded"
    if "apple certified refurbished" in lower:
        return "apple_certified_refurbished"
    if any(term in lower for term in VERY_GOOD_REFURB_TERMS):
        return "very_good_refurbished"
    if any(term in lower for term in GENERIC_USED_TERMS):
        return "used_unspecified"
    return default


def is_buy_now_text(text: str) -> bool:
    lower = normalize_text(text).lower()
    return not any(term in lower for term in NON_BUY_NOW_TERMS)


def parse_specs(text: str) -> tuple[int, int, str, str, float]:
    norm = normalize_text(text)
    spec_text = re.sub(r"\bSolid\s+State\s+Drive\b", "SSD", norm, flags=re.I)

    memory = 0
    for pattern in MEMORY_PATTERNS:
        if match := pattern.search(spec_text):
            memory = int(match.group(1))
            break

    storage = 0
    for pattern in STORAGE_PATTERNS:
        if match := pattern.search(spec_text):
            amount = float(match.group(1))
            storage = round(amount * 1024) if match.group(2).upper() == "TB" else round(amount)
            break

    chip = ""
    chip_matches = [
        match.group(1).upper() + (f" {match.group(2).title()}" if match.group(2) else "")
        for match in CHIP_RE.finditer(spec_text)
    ]
    if chip_matches:
        chip = next((c for c in chip_matches if " " in c), chip_matches[0])

    model = "MacBook"
    if match := MODEL_RE.search(spec_text):
        model = f"MacBook {match.group(1).title()}"

    display_inches = 0.0
    if match := DISPLAY_INCH_RE.search(spec_text):
        display_inches = float(match.group(1))
    elif match := MODEL_DISPLAY_RE.search(spec_text):
        display_inches = float(match.group(1))

    return memory, int(storage), chip, model, display_inches


def make_listing(
    source: str,
    source_id: str,
    title: str,
    url: str,
    price: float,
    *,
    text: str = "",
    condition: str | None = None,
    in_stock: bool = True,
    buy_now: bool | None = None,
    memory: int | None = None,
    storage: int | None = None,
    chip: str | None = None,
    model: str | None = None,
    display_inches: float | None = None,
    retailer: str = "",
    **extra: Any,
) -> Listing:
    full_text = text or title
    pmem, pstore, pchip, pmodel, pdisp = parse_specs(full_text)
    resolved_condition = (
        condition if condition is not None else classify_condition(full_text, source=source)
    )
    resolved_buy_now = is_buy_now_text(full_text) if buy_now is None else buy_now
    return Listing(
        source=source,
        source_id=source_id,
        title=normalize_text(title),
        url=url,
        price=round(float(price), 2),
        memory_gb=pmem if memory is None else memory,
        storage_gb=pstore if storage is None else storage,
        chip=pchip if chip is None else chip,
        model=pmodel if model is None else model,
        display_inches=pdisp if display_inches is None else display_inches,
        condition=resolved_condition,
        in_stock=in_stock,
        buy_now=resolved_buy_now,
        retailer=retailer,
        **extra,
    )


def _spec_match(item: Listing, settings: Settings) -> bool:
    """Everything except price: model, size, chip, RAM, SSD, condition, buy-now."""

    chip_norm = " ".join(item.chip.upper().split())
    norm_title = normalize_text(item.title).lower()
    if any(term in norm_title for term in BAD_CONDITION_TERMS):
        return False
    if not is_buy_now_text(norm_title):
        return False

    return (
        item.in_stock
        and item.buy_now
        and item.model == "MacBook Pro"
        and 16.0 <= item.display_inches <= 16.9
        and chip_norm in settings.allowed_chips
        and item.memory_gb >= settings.min_memory_gb
        and settings.min_storage_gb <= item.storage_gb <= settings.max_storage_gb
        and item.condition in settings.allowed_conditions
    )


def is_target_match(item: Listing, settings: Settings) -> bool:
    """Buy-now deal: specs match and the price you'd pay is within the config's cap."""
    return _spec_match(item, settings) and settings.min_price <= item.price <= price_cap_for(item, settings)


def is_offer_match(item: Listing, settings: Settings) -> bool:
    """Negotiation opportunity: Best Offer listing a little above the cap (never auto-offered)."""
    if not item.best_offer or settings.best_offer_headroom <= 0:
        return False
    cap = price_cap_for(item, settings)
    return _spec_match(item, settings) and cap < item.price <= cap + settings.best_offer_headroom


def deal_category(item: Listing, settings: Settings) -> str | None:
    if is_target_match(item, settings):
        return "buy"
    if is_offer_match(item, settings):
        return "offer"
    return None


def load_state(path: str) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("listings", {})
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"listings": {}}


def save_state(path: str, state: dict[str, Any]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(p)


def build_ntfy_request(
    settings: Settings, item: Listing, category: str = "buy"
) -> tuple[str, dict[str, str], str]:
    topic = quote(settings.ntfy_topic, safe="")
    url = f"{settings.ntfy_server}/{topic}"
    source_name = SOURCE_DISPLAY_NAMES.get(item.source, item.source)
    if item.retailer and item.retailer.lower() not in source_name.lower():
        source_name = f"{source_name} ({item.retailer})"
    storage_str = (
        f"{item.storage_gb / 1024:g} TB"
        if item.storage_gb >= 1000 and item.storage_gb in (1000, 1024, 2000, 2048, 4096, 8192)
        else (f"{item.storage_gb / 1024:.1f} TB" if item.storage_gb >= 1024 else f"{item.storage_gb} GB")
    )
    if item.storage_gb in (1000, 1024):
        storage_str = "1 TB"
    elif item.storage_gb in (2000, 2048):
        storage_str = "2 TB"

    cap = price_cap_for(item, settings)
    lines = [f"${item.price:,.2f} — {item.title}"]
    if item.coupon_code and item.coupon_discount > 0:
        lines.append(
            f"Confirmed coupon {item.coupon_code}: -${item.coupon_discount:,.2f} "
            f"(list ${item.list_price:,.2f})"
            + (f", expires {item.coupon_expires[:10]}" if item.coupon_expires else "")
        )
    elif item.coupon_unverified:
        lines.append("eBay shows a coupon on this listing (not verified — may lower the price further)")
    lines.append(f'16" MacBook Pro · {item.chip} · {item.memory_gb} GB RAM · {storage_str} SSD')
    mode = "Buy Now" + (" or Best Offer" if item.best_offer else "")
    lines.append(f"{source_name} · {item.condition.replace('_', ' ')} · {mode}")
    if item.seller_feedback_score >= 0:
        lines.append(f"Seller {item.seller_feedback_pct:g}% positive · {item.seller_feedback_score:,} ratings")
    if item.notes:
        lines.append(item.notes)
    if category == "offer":
        lines.append(
            f"Asking ${item.price - cap:,.0f} over your ${cap:,.0f} cap — consider sending an offer "
            f"around ${cap:,.0f}. Nothing is offered automatically."
        )
        title = f'MBP 16" Offer target: ${item.price:,.0f} ({item.chip}, {item.memory_gb}GB/{storage_str})'
        priority, tags = "high", "handshake,computer"
    else:
        lines.append("Tap to open the listing. Verify specs & stock before checkout.")
        title = f'MBP 16" Deal: ${item.price:,.0f} ({item.chip}, {item.memory_gb}GB/{storage_str})'
        priority, tags = "urgent", "rotating_light,computer"
    body = "\n".join(lines)
    headers = {
        "Title": title,
        "Priority": priority,
        "Tags": tags,
        "Click": item.url,
    }
    if settings.ntfy_token:
        headers["Authorization"] = f"Bearer {settings.ntfy_token}"
    return url, headers, body


def send_ntfy(
    settings: Settings, item: Listing, client: Client | None = None, category: str = "buy"
) -> None:
    if not settings.ntfy_topic:
        LOG.warning("MATCH %s (no NTFY_TOPIC configured): %s", category, asdict(item))
        return
    url, headers, body = build_ntfy_request(settings, item, category)
    poster = client or Client(settings.timeout)
    status_code, resp_text = poster.post(url, data=body.encode("utf-8"), headers=headers)
    if status_code >= 400:
        raise RuntimeError(f"ntfy HTTP {status_code}: {resp_text[:200]}")


def send_ntfy_message(
    settings: Settings,
    *,
    title: str,
    body: str,
    priority: str = "default",
    tags: str = "computer",
    client: Client | None = None,
) -> None:
    if not settings.ntfy_topic:
        LOG.warning("ntfy message suppressed (no NTFY_TOPIC): %s — %s", title, body)
        return
    headers = {"Title": title, "Priority": priority, "Tags": tags}
    if settings.ntfy_token:
        headers["Authorization"] = f"Bearer {settings.ntfy_token}"
    poster = client or Client(settings.timeout)
    status_code, resp_text = poster.post(
        f"{settings.ntfy_server}/{quote(settings.ntfy_topic, safe='')}",
        data=body.encode("utf-8"),
        headers=headers,
    )
    if status_code >= 400:
        raise RuntimeError(f"ntfy HTTP {status_code}: {resp_text[:200]}")


def update_source_health(
    settings: Settings,
    state: dict[str, Any],
    errors: dict[str, str],
    active_sources: tuple[str, ...],
    now: float,
    client: Client | None = None,
) -> int:
    health = state.setdefault("source_health", {})
    notifications = 0

    for source in active_sources:
        record = health.setdefault(source, {})
        previous_failures = int(record.get("consecutive_failures", 0))
        source_label = SOURCE_DISPLAY_NAMES.get(source, source)
        if source in errors:
            failures = previous_failures + 1
            record.update(
                {
                    "consecutive_failures": failures,
                    "last_error": errors[source],
                    "last_failure_at": now,
                }
            )
            last_alert = float(record.get("last_alert_at", 0))
            if failures >= settings.source_alert_after and (
                not last_alert or now - last_alert >= settings.source_realert_hours * 3600
            ):
                try:
                    send_ntfy_message(
                        settings,
                        title=f"MBP monitor degraded: {source_label}",
                        body=(
                            f"{source_label} failed {failures} consecutive scans.\n"
                            f"Latest error: {errors[source]}\n"
                            "Other deal sources are still running."
                        ),
                        priority="high",
                        tags="warning,computer",
                        client=client,
                    )
                    notifications += 1
                    record["last_alert_at"] = now
                except Exception:
                    LOG.exception("failed to send source health alert for %s", source)
        else:
            record.update({"consecutive_failures": 0, "last_ok_at": now})
            if previous_failures >= settings.source_alert_after and record.get("last_alert_at"):
                try:
                    send_ntfy_message(
                        settings,
                        title=f"MBP monitor recovered: {source_label}",
                        body=f"{source_label} is returning listings again.",
                        priority="default",
                        tags="white_check_mark,computer",
                        client=client,
                    )
                    notifications += 1
                except Exception:
                    LOG.exception("failed to send source recovery alert for %s", source)
                record.pop("last_alert_at", None)
                record.pop("last_error", None)

    return notifications


def process_cycle_state(
    settings: Settings,
    items: list[Listing],
    errors: dict[str, str],
    active_sources: tuple[str, ...],
    state: dict[str, Any],
    client: Client | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    ts = time.time() if now is None else now
    sort_key = lambda x: (x.price, -x.memory_gb, -x.storage_gb)  # noqa: E731
    matches = sorted((x for x in items if is_target_match(x, settings)), key=sort_key)
    offers = sorted(
        (x for x in items if not is_target_match(x, settings) and is_offer_match(x, settings)),
        key=sort_key,
    )
    LOG.info(
        "cycle: %d listings parsed, %d matches, %d offer targets ($%.0f-$%.0f); errors=%s",
        len(items),
        len(matches),
        len(offers),
        settings.min_price,
        highest_price_cap(settings),
        sorted(errors) or "none",
    )

    state.setdefault("listings", {})
    health_sent = update_source_health(settings, state, errors, active_sources, ts, client=client)

    deal_sent = 0
    offer_sent = 0
    for category, group in (("buy", matches), ("offer", offers)):
        realert_hours = settings.realert_hours if category == "buy" else settings.offer_realert_hours
        for item in group:
            old = state["listings"].get(item.key)
            notify = (
                not old
                or item.price < float(old.get("last_notified_price", 1e18)) - 0.009
                or ts - float(old.get("last_seen", ts)) >= realert_hours * 3600
                # Upgrade: was only a negotiation target, now buyable within the cap.
                or (category == "buy" and old.get("category") == "offer")
            )
            if notify:
                send_ntfy(settings, item, client=client, category=category)
                if category == "buy":
                    deal_sent += 1
                else:
                    offer_sent += 1

            record = old or {}
            record.update(
                {"last_seen": ts, "last_price": item.price, "category": category, "listing": asdict(item)}
            )
            if notify:
                record.update({"last_notified_price": item.price, "last_notified_at": ts})
            state["listings"][item.key] = record

    cutoff = ts - 30 * 86400
    state["listings"] = {
        key: value
        for key, value in state["listings"].items()
        if float(value.get("last_seen", 0)) >= cutoff
    }
    state.update(
        {
            "last_cycle_at": ts,
            "last_cycle_iso": datetime.now(timezone.utc).isoformat(),
            "last_error_sources": errors,
            "target": {
                "model": "MacBook Pro",
                "display_inches": 16,
                "allowed_chips": list(settings.allowed_chips),
                "min_memory_gb": settings.min_memory_gb,
                "storage_gb_range": [settings.min_storage_gb, settings.max_storage_gb],
                "price_range_usd": [settings.min_price, settings.max_price],
                "price_caps": [list(c) for c in settings.price_caps],
                "best_offer_headroom": settings.best_offer_headroom,
                "conditions": list(settings.allowed_conditions),
                "buy_now_only": True,
            },
        }
    )

    return {
        "ok": True,
        "listings": len(items),
        "matches": len(matches),
        "match_items": [asdict(m) for m in matches],
        "offer_targets": len(offers),
        "notifications_sent": deal_sent,
        "offer_notifications_sent": offer_sent,
        "health_notifications_sent": health_sent,
        "error_sources": sorted(errors),
    }


def start_health_server(port: int) -> None:
    if port <= 0:
        return
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = b'{"ok":true,"service":"macbook-tracker"}\n'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_: Any) -> None:
            pass

    threading.Thread(
        target=ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever,
        daemon=True,
    ).start()


def run_once(settings: Settings, client: Client) -> dict[str, Any]:
    from sources import scrape_all_sources

    state = load_state(settings.state_path)
    items, errors, active_sources = scrape_all_sources(
        client, settings, ebay_state=state.setdefault("ebay", {})
    )
    result = process_cycle_state(settings, items, errors, active_sources, state, client=client)
    save_state(settings.state_path, state)
    return result


def main() -> int:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = Settings.from_env()
    LOG.info(
        'target: 16" MacBook Pro | chips=%s | >=%dGB RAM | %d-%dGB SSD | $%.0f-$%.0f | curl_cffi=%s',
        ",".join(settings.allowed_chips),
        settings.min_memory_gb,
        settings.min_storage_gb,
        settings.max_storage_gb,
        settings.min_price,
        settings.max_price,
        HAS_CURL_CFFI,
    )
    if not settings.ntfy_topic:
        LOG.warning("NTFY_TOPIC is not configured; matches will only be logged")
    start_health_server(settings.port)
    client = Client(settings.timeout)

    while True:
        started = time.monotonic()
        try:
            result = run_once(settings, client)
            if result["matches"]:
                for match in result["match_items"]:
                    LOG.info(
                        "MATCH $%.2f [%s] %s -> %s",
                        match["price"],
                        match["source"],
                        match["title"],
                        match["url"],
                    )
            if result["notifications_sent"]:
                LOG.info("sent %d ntfy notification(s)", result["notifications_sent"])
        except Exception:
            LOG.exception("monitor cycle crashed")
        if settings.run_once:
            return 0
        time.sleep(max(5.0, settings.poll_seconds - (time.monotonic() - started)))


if __name__ == "__main__":
    sys.exit(main())
