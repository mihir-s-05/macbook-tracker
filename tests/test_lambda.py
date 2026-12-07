import hashlib
import json
import os
import unittest
from unittest.mock import patch

import lambda_handler
from macbook_tracker import Client, Settings, make_listing


class FakeTable:
    def __init__(self) -> None:
        self.items: dict[str, dict] = {}

    def get_item(self, Key: dict, ConsistentRead: bool = True) -> dict:  # noqa: N803
        item = self.items.get(Key["pk"])
        return {"Item": item} if item else {}

    def put_item(self, Item: dict) -> None:  # noqa: N803
        self.items[Item["pk"]] = Item


class TestLambdaCycle(unittest.TestCase):
    def setUp(self) -> None:
        self.table = FakeTable()
        self.store = lambda_handler.DynamoStateStore("test-table", table=self.table)
        self.settings = Settings(
            ntfy_topic="secret-topic-xyz",
            enable_bh=False,
            enable_bestbuy_html=False,
            enable_microcenter=False,
        )
        self.client = Client(timeout=5)

    def test_dedupe_price_drop_and_realert(self) -> None:
        deal_2499 = make_listing(
            "apple_refurb",
            "G1FT5",
            "Refurbished 16-inch MacBook Pro Apple M4 Max chip 36GB Memory 1TB SSD",
            "https://www.apple.com/shop/product/G1FT5",
            2499.0,
            condition="apple_certified_refurbished",
        )
        deal_2349 = make_listing(
            "apple_refurb",
            "G1FT5",
            "Refurbished 16-inch MacBook Pro Apple M4 Max chip 36GB Memory 1TB SSD",
            "https://www.apple.com/shop/product/G1FT5",
            2349.0,
            condition="apple_certified_refurbished",
        )
        active = ("apple_refurb", "appleinsider", "owc", "abt", "slickdeals")

        with patch("lambda_handler.scrape_all_sources", return_value=([deal_2499], {}, active)), patch(
            "macbook_tracker.send_ntfy"
        ) as mock_send:
            res1 = lambda_handler.run_lambda_cycle(self.settings, self.client, self.store, now=1000.0)
            self.assertEqual(res1["notifications_sent"], 1)
            self.assertEqual(mock_send.call_count, 1)

            # Same price shortly after -> deduped
            res2 = lambda_handler.run_lambda_cycle(self.settings, self.client, self.store, now=1300.0)
            self.assertEqual(res2["notifications_sent"], 0)

        # Price drop -> notifies again
        with patch("lambda_handler.scrape_all_sources", return_value=([deal_2349], {}, active)), patch(
            "macbook_tracker.send_ntfy"
        ) as mock_send:
            res3 = lambda_handler.run_lambda_cycle(self.settings, self.client, self.store, now=1600.0)
            self.assertEqual(res3["notifications_sent"], 1)
            self.assertEqual(mock_send.call_count, 1)

        # Reappears after > 6h absence -> re-alerts
        with patch("lambda_handler.scrape_all_sources", return_value=([deal_2349], {}, active)), patch(
            "macbook_tracker.send_ntfy"
        ) as mock_send:
            res4 = lambda_handler.run_lambda_cycle(
                self.settings, self.client, self.store, now=1600.0 + 7 * 3600
            )
            self.assertEqual(res4["notifications_sent"], 1)

    def test_source_health_alert_and_recovery(self) -> None:
        active = ("apple_refurb", "owc")
        with patch("lambda_handler.scrape_all_sources", return_value=([], {"owc": "HTTP 503"}, active)), patch(
            "macbook_tracker.send_ntfy_message"
        ) as mock_msg:
            for t in (100.0, 200.0):
                res = lambda_handler.run_lambda_cycle(self.settings, self.client, self.store, now=t)
                self.assertEqual(res["health_notifications_sent"], 0)
            # 3rd consecutive failure triggers degraded alert
            res3 = lambda_handler.run_lambda_cycle(self.settings, self.client, self.store, now=300.0)
            self.assertEqual(res3["health_notifications_sent"], 1)
            self.assertIn("degraded", mock_msg.call_args.kwargs["title"].lower())

        # Recovery triggers recovery notification
        with patch("lambda_handler.scrape_all_sources", return_value=([], {}, active)), patch(
            "macbook_tracker.send_ntfy_message"
        ) as mock_msg:
            res4 = lambda_handler.run_lambda_cycle(self.settings, self.client, self.store, now=400.0)
            self.assertEqual(res4["health_notifications_sent"], 1)
            self.assertIn("recovered", mock_msg.call_args.kwargs["title"].lower())

    def test_ebay_marketplace_deletion_challenge_and_post(self) -> None:
        token = "mbp16-ebay-verification-token-1234567890"
        challenge = "challenge-abc-123"
        endpoint = "https://example.lambda-url.us-east-1.on.aws/"
        expected = hashlib.sha256(f"{challenge}{token}{endpoint}".encode("utf-8")).hexdigest()

        with patch.dict(os.environ, {"EBAY_VERIFICATION_TOKEN": token}):
            get_event = {
                "rawPath": "/",
                "headers": {"host": "example.lambda-url.us-east-1.on.aws", "x-forwarded-proto": "https"},
                "queryStringParameters": {"challenge_code": challenge},
                "requestContext": {"http": {"method": "GET", "path": "/"}},
            }
            resp = lambda_handler.lambda_handler(get_event, None)
            self.assertEqual(resp["statusCode"], 200)
            self.assertEqual(json.loads(resp["body"])["challengeResponse"], expected)

            post_event = {
                "rawPath": "/",
                "requestContext": {"http": {"method": "POST", "path": "/"}},
                "body": "{}",
            }
            post_resp = lambda_handler.lambda_handler(post_event, None)
            self.assertEqual(post_resp["statusCode"], 200)
            self.assertEqual(json.loads(post_resp["body"]), {"ok": True})


if __name__ == "__main__":
    unittest.main()
