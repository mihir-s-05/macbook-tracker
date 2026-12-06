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
                "new,apple_certified_refurbished,very_good_refurbished",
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
        )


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
    )


def is_target_match(item: Listing, settings: Settings) -> bool:
    """Match 16-inch MacBook Pro deals meeting the user's strict criteria."""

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
        and settings.min_price <= item.price <= settings.max_price
    )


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


def build_ntfy_request(settings: Settings, item: Listing) -> tuple[str, dict[str, str], str]:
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

    body = (
        f"${item.price:,.2f} — {item.title}\n"
        f'16" MacBook Pro · {item.chip} · {item.memory_gb} GB RAM · {storage_str} SSD\n'
        f"{source_name} · {item.condition.replace('_', ' ')} · Buy Now\n"
        "Tap to open the listing. Verify specs & stock before checkout."
    )
    headers = {
        "Title": f'MBP 16" Deal: ${item.price:,.0f} ({item.chip}, {item.memory_gb}GB/{storage_str})',
        "Priority": "urgent",
        "Tags": "rotating_light,computer",
        "Click": item.url,
    }
    if settings.ntfy_token:
        headers["Authorization"] = f"Bearer {settings.ntfy_token}"
    return url, headers, body


def send_ntfy(settings: Settings, item: Listing, client: Client | None = None) -> None:
    if not settings.ntfy_topic:
        LOG.warning("MATCH (no NTFY_TOPIC configured): %s", asdict(item))
        return
    url, headers, body = build_ntfy_request(settings, item)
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
    matches = sorted(
        (x for x in items if is_target_match(x, settings)),
        key=lambda x: (x.price, -x.memory_gb, -x.storage_gb),
    )
    LOG.info(
        "cycle: %d listings parsed, %d matches ($%.0f-$%.0f); errors=%s",
        len(items),
        len(matches),
        settings.min_price,
        settings.max_price,
        sorted(errors) or "none",
    )

    state.setdefault("listings", {})
    health_sent = update_source_health(settings, state, errors, active_sources, ts, client=client)

    deal_sent = 0
    for item in matches:
        old = state["listings"].get(item.key)
        notify = (
            not old
            or item.price < float(old.get("last_notified_price", 1e18)) - 0.009
            or ts - float(old.get("last_seen", ts)) >= settings.realert_hours * 3600
        )
        if notify:
            send_ntfy(settings, item, client=client)
            deal_sent += 1

        record = old or {}
        record.update({"last_seen": ts, "last_price": item.price, "listing": asdict(item)})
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
        "notifications_sent": deal_sent,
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

    items, errors, active_sources = scrape_all_sources(client, settings)
    state = load_state(settings.state_path)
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
