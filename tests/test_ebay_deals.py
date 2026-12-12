import json
import unittest
from datetime import datetime, timezone
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlparse

from macbook_tracker import (
    Settings,
    build_ntfy_request,
    deal_category,
    is_offer_match,
    is_target_match,
    make_listing,
    parse_price_caps,
    price_cap_for,
    process_cycle_state,
)
from sources import (
    _red_flag,
    apply_ebay_detail,
    ebay_lookup_allowance,
    fetch_ebay_api,
    parse_ebay_item_detail,
    scrape_ebay_api,
)

# 2026-12-11 12:00 PST -> 720 minutes into eBay's (Pacific) day.
NOON_PST = datetime(2026, 12, 11, 20, 0, tzinfo=timezone.utc).timestamp()


def summary(item_id, title, price, *, cond="2020", opts=("FIXED_PRICE",), pct="99.7", score=5000, coupon=False):
    return {
        "itemId": item_id,
        "title": title,
        "itemWebUrl": f"https://www.ebay.com/itm/{item_id}",
        "price": {"value": f"{price:.2f}", "currency": "USD"},
        "shippingOptions": [{"shippingCost": {"value": "0.00"}}],
        "buyingOptions": list(opts),
        "conditionId": cond,
        "condition": "Very Good - Refurbished",
        "seller": {"username": "s", "feedbackPercentage": pct, "feedbackScore": score},
        "availableCoupons": coupon,
    }


def item_detail(price, *, coupon_value=None, expires="2027-01-01T07:59:59.000Z", aspects=None, cond_desc=None):
    coupons = []
    if coupon_value is not None:
        coupons.append(
            {
                "redemptionCode": "NICEFIND10",
                "discountAmount": {"value": str(coupon_value), "currency": "USD"},
                "message": "10% off select items. Max $150 off. Ends 12/31.",
                "discountType": "ITEM_PRICE",
                "constraint": {"expirationDate": expires},
            }
        )
    return {
        "price": {"value": f"{price:.2f}", "currency": "USD"},
        "availableCoupons": coupons,
        "returnTerms": {
            "returnsAccepted": True,
            "returnShippingCostPayer": "SELLER",
            "returnPeriod": {"value": 30, "unit": "CALENDAR_DAY"},
        },
        "conditionDescription": cond_desc,
        "localizedAspects": [{"name": k, "value": v} for k, v in (aspects or {}).items()],
    }


class TestPriceCaps(unittest.TestCase):
    def test_parse_and_highest_matching_rule_wins(self) -> None:
        caps = parse_price_caps("M4 Max:48:2TB=2900; *:*:2TB=2700 ; M4 Pro:48:*=2600; junk")
        self.assertEqual(
            caps,
            (("M4 MAX", 48, 2048, 2900.0), ("", 0, 2048, 2700.0), ("M4 PRO", 48, 0, 2600.0)),
        )
        s = Settings(price_caps=caps)
        mk = lambda chip, ram, ssd: make_listing(  # noqa: E731
            "ebay", "x", f'MacBook Pro 16" {chip} {ram}GB RAM {ssd} SSD', "u", 2000
        )
        self.assertEqual(price_cap_for(mk("M4 Max", 48, "2TB"), s), 2900.0)
        self.assertEqual(price_cap_for(mk("M4 Max", 36, "2TB"), s), 2700.0)
        self.assertEqual(price_cap_for(mk("M4 Pro", 48, "2TB"), s), 2700.0)  # both 2TB and M4 Pro/48 rules match -> higher
        self.assertEqual(price_cap_for(mk("M4 Pro", 48, "1TB"), s), 2600.0)
        self.assertEqual(price_cap_for(mk("M5 Pro", 48, "1TB"), s), 2500.0)  # falls back to MAX_PRICE

    def test_tier_cap_drives_target_match(self) -> None:
        s = Settings(price_caps=parse_price_caps("*:*:2TB=2700"))
        two_tb = make_listing("ebay", "a", 'MacBook Pro 16" M4 Pro 48GB 2TB SSD', "u", 2650, condition="new")
        one_tb = make_listing("ebay", "b", 'MacBook Pro 16" M4 Pro 48GB 1TB SSD', "u", 2650, condition="new")
        self.assertTrue(is_target_match(two_tb, s))
        self.assertFalse(is_target_match(one_tb, s))


class TestOfferCategory(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = Settings(ntfy_topic="t")

    def listing(self, price, *, best_offer=True, item_id="o1"):
        return make_listing(
            "ebay", item_id, 'MacBook Pro 16" M4 Max 36GB RAM 1TB SSD', "https://e/1", price,
            condition="very_good_refurbished", best_offer=best_offer,
        )

    def test_offer_window(self) -> None:
        self.assertEqual(deal_category(self.listing(2450), self.settings), "buy")
        self.assertEqual(deal_category(self.listing(2700), self.settings), "offer")
        self.assertIsNone(deal_category(self.listing(2800), self.settings))  # > cap + $250
        self.assertIsNone(deal_category(self.listing(2700, best_offer=False), self.settings))
        self.assertFalse(is_offer_match(self.listing(2700), Settings(best_offer_headroom=0)))

    def test_offer_alert_then_upgrade_to_buy(self) -> None:
        sent = []
        with patch("macbook_tracker.send_ntfy", side_effect=lambda s, i, client=None, category="buy": sent.append((category, i.price))):
            state: dict = {"listings": {}}
            r1 = process_cycle_state(self.settings, [self.listing(2700)], {}, (), state, now=1000.0)
            r2 = process_cycle_state(self.settings, [self.listing(2700)], {}, (), state, now=1060.0)
            r3 = process_cycle_state(self.settings, [self.listing(2700)], {}, (), state, now=1120.0)
            # seller accepted-style price cut into buy range
            r4 = process_cycle_state(self.settings, [self.listing(2490)], {}, (), state, now=1180.0)
        self.assertEqual((r1["offer_notifications_sent"], r1["notifications_sent"]), (1, 0))
        self.assertEqual(r2["offer_notifications_sent"] + r3["offer_notifications_sent"], 0)
        self.assertEqual(r4["notifications_sent"], 1)
        self.assertEqual(sent, [("offer", 2700.0), ("buy", 2490.0)])

    def test_ntfy_bodies(self) -> None:
        offer = self.listing(2700)
        _, headers, body = build_ntfy_request(self.settings, offer, "offer")
        self.assertIn("Offer target", headers["Title"])
        self.assertIn("$200 over your $2,500 cap", body)
        self.assertIn("Nothing is offered automatically", body)

        coupon = make_listing(
            "ebay", "c1", 'MacBook Pro 16" M4 Pro 48GB 1TB SSD', "u", 2475.0, condition="new",
            list_price=2625.0, coupon_code="NICEFIND10", coupon_discount=150.0,
            coupon_expires="2027-01-01T07:59:59Z", seller_feedback_pct=99.8, seller_feedback_score=438039,
            notes="30-day returns (seller pays)",
        )
        _, headers, body = build_ntfy_request(self.settings, coupon)
        self.assertIn("Deal: $2,475", headers["Title"])
        self.assertIn("Confirmed coupon NICEFIND10: -$150.00 (list $2,625.00), expires 2027-01-01", body)
        self.assertIn("Seller 99.8% positive · 438,039 ratings", body)
        self.assertIn("30-day returns", body)


class TestEbayParsing(unittest.TestCase):
    def test_seller_filter_best_offer_and_coupon_flag(self) -> None:
        payload = json.dumps(
            {
                "itemSummaries": [
                    summary("good", 'MacBook Pro 16" M4 Pro 48GB 1TB SSD', 2400, cond="2020",
                            opts=("FIXED_PRICE", "BEST_OFFER"), coupon=True),
                    summary("lowpct", 'MacBook Pro 16" M4 Pro 48GB 1TB SSD', 2300, pct="96.0"),
                    summary("newseller", 'MacBook Pro 16" M4 Pro 48GB 1TB SSD', 2300, pct="0.0", score=0),
                ]
            }
        )
        items = scrape_ebay_api(payload, min_feedback_pct=98, min_feedback_score=50)
        self.assertEqual([i.source_id for i in items], ["good"])
        good = items[0]
        self.assertEqual(good.condition, "very_good_refurbished")
        self.assertTrue(good.best_offer and good.coupon_unverified)
        self.assertEqual((good.seller_feedback_pct, good.seller_feedback_score), (99.7, 5000))
        self.assertTrue(is_target_match(good, Settings()))
        self.assertEqual(len(scrape_ebay_api(payload)), 3)  # filter off by default

    def test_open_box_is_not_a_match(self) -> None:
        payload = json.dumps({"itemSummaries": [summary("ob", 'MacBook Pro 16" M4 Pro 48GB 1TB SSD', 2300, cond="1500")]})
        item = scrape_ebay_api(payload)[0]
        self.assertNotIn(item.condition, Settings().allowed_conditions)
        self.assertFalse(is_target_match(item, Settings()))

    def test_item_detail_coupon_returns_aspects_battery(self) -> None:
        d = item_detail(
            2625,
            coupon_value=150.0,
            aspects={"RAM Size": "48 GB", "SSD Capacity": "1 TB", "Processor": "Apple M4 Pro", "Screen Size": "16 in"},
            cond_desc="Excellent shape. Battery health 96%, cycle count: 41. No MDM, iCloud lock removed.",
        )
        detail = parse_ebay_item_detail(json.dumps(d), now=NOON_PST)
        self.assertEqual(detail["coupon"]["code"], "NICEFIND10")
        self.assertEqual(detail["coupon"]["d"], 150.0)
        self.assertEqual((detail["mem"], detail["ssd"], detail["chip"], detail["in"]), (48, 1024, "M4 Pro", 16.0))
        self.assertEqual(detail["ret"], "30-day returns (seller pays)")
        self.assertEqual(detail["flag"], "")
        self.assertEqual(detail["batt"], "Battery 96% · 41 cycles")

        vague = make_listing("ebay", "v", "Apple MacBook Pro 2024 laptop excellent", "u", 2625.0,
                             condition="very_good_refurbished", coupon_unverified=True)
        enriched = apply_ebay_detail(vague, detail, Settings(), now=NOON_PST)
        self.assertEqual(enriched.price, 2475.0)
        self.assertEqual(enriched.list_price, 2625.0)
        self.assertFalse(enriched.coupon_unverified)
        self.assertTrue(is_target_match(enriched, Settings()))

    def test_expired_coupon_and_percent_fallback(self) -> None:
        expired = parse_ebay_item_detail(
            json.dumps(item_detail(2625, coupon_value=150, expires="2026-12-01T00:00:00Z")), now=NOON_PST
        )
        self.assertIsNone(expired["coupon"])
        no_amount = item_detail(1200 + 1300, coupon_value=0)
        fallback = parse_ebay_item_detail(json.dumps(no_amount), now=NOON_PST)
        self.assertEqual(fallback["coupon"]["d"], 150.0)  # 10% of 2500 = 250, capped at $150

    def test_battery_floor_vs_reading(self) -> None:
        from sources import _battery_note

        self.assertEqual(_battery_note("Battery health 80% or higher guaranteed"), "Battery ≥80%")
        self.assertEqual(_battery_note("battery at least 85%"), "Battery ≥85%")
        self.assertEqual(_battery_note("Battery: 97%, 12 cycles"), "Battery 97% · 12 cycles")

    def test_red_flags_respect_negation(self) -> None:
        self.assertEqual(_red_flag("Unit is MDM locked to a school"), "mdm")
        self.assertEqual(_red_flag("Sold for parts only, no returns"), "for parts")
        self.assertEqual(_red_flag("No MDM. Not activation locked. iCloud lock removed."), "")
        self.assertEqual(_red_flag("Free of any liquid damage, never cracked"), "")
        flagged = apply_ebay_detail(
            make_listing("ebay", "f", 'MacBook Pro 16" M4 Pro 48GB 1TB SSD', "u", 2200, condition="new"),
            parse_ebay_item_detail(json.dumps(item_detail(2200, cond_desc="Screen has a dead pixel")), now=NOON_PST),
            Settings(),
            now=NOON_PST,
        )
        self.assertEqual(flagged.condition, "excluded")
        self.assertFalse(is_target_match(flagged, Settings()))


class FakeEbay:
    def __init__(self, summaries, details):
        self.summaries = summaries
        self.details = details
        self.search_calls = 0
        self.item_calls: list[str] = []
        self.filters: list[str] = []

    def get(self, url, **_kw):
        if "/item_summary/search" in url:
            self.search_calls += 1
            self.filters.append(parse_qs(urlparse(url).query)["filter"][0])
            return json.dumps({"itemSummaries": self.summaries})
        item_id = unquote(url.rsplit("/", 1)[1])
        self.item_calls.append(item_id)
        return json.dumps(self.details[item_id])


class TestFetchEbayEnrichment(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = Settings(ebay_client_id="id", ebay_client_secret="sec")
        self.fake = FakeEbay(
            [
                summary("coupon", 'MacBook Pro 16" M4 Pro 48GB RAM 1TB SSD', 2625, coupon=True),
                summary("cheap", 'MacBook Pro 16" M4 Max 36GB RAM 1TB SSD', 2400),
                summary("toohigh", 'MacBook Pro 16" M4 Max 36GB RAM 1TB SSD', 2840),
                summary("ram24", 'MacBook Pro 16" M4 Pro 24GB RAM 1TB SSD', 2100),
            ],
            {
                "coupon": item_detail(2625, coupon_value=150),
                "cheap": item_detail(2400, cond_desc="Battery 91%"),
            },
        )

    def run_fetch(self, state, now):
        with patch("sources._get_ebay_token", return_value="tok"):
            return {i.source_id: i for i in fetch_ebay_api(self.fake, self.settings, now=now, ebay_state=state)}

    def test_coupon_pulls_listing_under_cap_and_cache_avoids_refetch(self) -> None:
        state: dict = {"budget": {"day": "2026-12-11", "calls": 1000, "lookups": 0}}
        items = self.run_fetch(state, NOON_PST)
        self.assertIn("price:[1200..2850]", self.fake.filters[0])
        self.assertIn("conditionIds:{1000|2000|2010|2020}", self.fake.filters[0])
        self.assertEqual(sorted(self.fake.item_calls), ["cheap", "coupon"])  # not toohigh / 24GB
        self.assertEqual(items["coupon"].price, 2475.0)
        self.assertEqual(items["coupon"].coupon_code, "NICEFIND10")
        self.assertTrue(is_target_match(items["coupon"], self.settings))
        self.assertIn("Battery 91%", items["cheap"].notes)
        self.assertEqual(state["budget"]["calls"], 1000 + 3 + 2)

        self.fake.item_calls.clear()
        items = self.run_fetch(state, NOON_PST + 60)
        self.assertEqual(self.fake.item_calls, [])  # served from cache
        self.assertEqual(items["coupon"].price, 2475.0)

        # Cache expires after 6 h -> one fresh lookup each.
        self.run_fetch(state, NOON_PST + 6 * 3600 + 60)
        self.assertEqual(sorted(self.fake.item_calls), ["cheap", "coupon"])

    def test_budget_reserves_remaining_searches(self) -> None:
        # At noon 2,157 search calls remain today; 4,900 - 2,157 = 2,743 spendable so far.
        self.assertEqual(ebay_lookup_allowance(self.settings, {"budget": {"day": "2026-12-11", "calls": 2740}}, NOON_PST), 3)
        self.assertEqual(ebay_lookup_allowance(self.settings, {"budget": {"day": "2026-12-11", "calls": 2800}}, NOON_PST), 0)
        # Unknown day assumes searches ran all day so far: 3 * 720 = 2,160 used.
        fresh: dict = {}
        self.assertEqual(ebay_lookup_allowance(self.settings, fresh, NOON_PST), 5)
        self.assertEqual(fresh["budget"]["calls"], 2160)

        state: dict = {"budget": {"day": "2026-12-11", "calls": 2800}}
        items = self.run_fetch(state, NOON_PST)
        self.assertEqual(self.fake.item_calls, [])
        self.assertTrue(items["coupon"].coupon_unverified)
        self.assertFalse(is_target_match(items["coupon"], self.settings))  # unverified coupon is not a deal
        self.assertTrue(is_target_match(items["cheap"], self.settings))  # still alerts without enrichment


if __name__ == "__main__":
    unittest.main()
