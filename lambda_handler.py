from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from typing import Any

from macbook_tracker import Client, Settings, process_cycle_state
from sources import scrape_all_sources

LOG = logging.getLogger("macbook-tracker.lambda")
STATE_KEY = "monitor-state"


class DynamoStateStore:
    def __init__(self, table_name: str, *, table: Any | None = None):
        if table is None:
            import boto3

            table = boto3.resource("dynamodb").Table(table_name)
        self.table = table

    def load(self) -> dict[str, Any]:
        response = self.table.get_item(Key={"pk": STATE_KEY}, ConsistentRead=True)
        item = response.get("Item") or {}
        raw = item.get("state_json")
        if not raw:
            return {"listings": {}}
        try:
            state = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            LOG.warning("DynamoDB state unreadable; starting fresh")
            return {"listings": {}}
        if not isinstance(state, dict):
            return {"listings": {}}
        state.setdefault("listings", {})
        return state

    def save(self, state: dict[str, Any]) -> None:
        self.table.put_item(
            Item={
                "pk": STATE_KEY,
                "state_json": json.dumps(state, separators=(",", ":"), sort_keys=True),
                "updated_at": int(time.time()),
            }
        )


def run_lambda_cycle(
    settings: Settings,
    client: Client,
    store: DynamoStateStore,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    ts = time.time() if now is None else now
    state = store.load()
    state.setdefault("listings", {})
    # eBay getItem cache (<= 6 h, derived fields only) + daily API call budget live in state.
    items, errors, active_sources = scrape_all_sources(
        client, settings, ebay_state=state.setdefault("ebay", {})
    )

    disabled_sources = [
        name
        for name, enabled in (
            ("appleinsider", settings.enable_appleinsider),
            ("bh", settings.enable_bh),
            ("bestbuy", bool(settings.bestbuy_api_key or settings.enable_bestbuy_html)),
            ("microcenter", settings.enable_microcenter),
            ("ebay", bool(settings.ebay_client_id and settings.ebay_client_secret)),
            ("amazon", settings.enable_amazon),
            ("adorama", settings.enable_adorama),
        )
        if not enabled
    ]
    health = state.setdefault("source_health", {})
    for source in disabled_sources:
        record = health.setdefault(source, {})
        record.clear()
        record.update({"disabled": True, "consecutive_failures": 0, "disabled_at": ts})

    result = process_cycle_state(
        settings,
        items,
        errors,
        active_sources,
        state,
        client=client,
        now=ts,
    )
    store.save(state)
    result["disabled_sources"] = sorted(disabled_sources)
    result.pop("match_items", None)
    return result


_CLIENT: Client | None = None


def handle_ebay_deletion_http(event: dict[str, Any]) -> dict[str, Any]:
    """Handle eBay Marketplace Account Deletion verification (GET) and webhook (POST)."""
    req_ctx = event.get("requestContext") or {}
    http_ctx = req_ctx.get("http") or {}
    method = str(http_ctx.get("method") or "GET").upper()
    query = event.get("queryStringParameters") or {}

    if method == "GET":
        challenge_code = str(query.get("challenge_code") or "").strip()
        token = os.getenv("EBAY_VERIFICATION_TOKEN", "").strip()
        if not challenge_code or not token:
            return {
                "statusCode": 400,
                "headers": {"Content-Type": "application/json"},
                "body": json.dumps({"error": "missing challenge_code or verification token"}),
            }
        headers = {str(k).lower(): str(v) for k, v in (event.get("headers") or {}).items()}
        host = headers.get("host") or str(req_ctx.get("domainName") or "")
        proto = headers.get("x-forwarded-proto", "https")
        raw_path = str(event.get("rawPath") or http_ctx.get("path") or "/")
        endpoint = os.getenv("EBAY_DELETION_ENDPOINT", "").strip() or f"{proto}://{host}{raw_path}"
        digest = hashlib.sha256(f"{challenge_code}{token}{endpoint}".encode("utf-8")).hexdigest()
        return {
            "statusCode": 200,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps({"challengeResponse": digest}),
        }

    return {
        "statusCode": 200,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps({"ok": True}),
    }


def lambda_handler(event: dict[str, Any] | None, context: Any) -> dict[str, Any]:
    global _CLIENT

    logging.getLogger().setLevel(os.getenv("LOG_LEVEL", "INFO").upper())
    if isinstance(event, dict) and isinstance((event.get("requestContext") or {}).get("http"), dict):
        return handle_ebay_deletion_http(event)

    settings = Settings.from_env()

    table_name = os.getenv("DYNAMODB_TABLE", "").strip()
    if not table_name:
        raise RuntimeError("DYNAMODB_TABLE is required for Lambda execution")

    if _CLIENT is None:
        _CLIENT = Client(settings.timeout)

    store = DynamoStateStore(table_name)
    result = run_lambda_cycle(settings, _CLIENT, store)
    LOG.info("lambda result: %s", result)
    return result
