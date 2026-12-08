import json
import unittest
from datetime import datetime, timezone
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from macbook_tracker import Settings, is_target_match
from sources import (
    fetch_ebay_api,
    scrape_abt,
    scrape_apple_refurb,
    scrape_appleinsider,
    scrape_bestbuy_api,
    scrape_bestbuy_html,
    scrape_bestbuy_priceblocks,
    scrape_ebay_api,
    scrape_expercom,
    scrape_owc,
    scrape_slickdeals_rss,
)


class TestSources(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = Settings()

    def test_scrape_apple_refurb_bootstrap(self) -> None:
        payload = {
            "tiles": [
                {
                    "partNumber": "G1FT5LL/A",
                    "title": "Refurbished 16-inch MacBook Pro Apple M4 Max chip with 14-Core CPU - Space Black",
                    "productDetailsUrl": "/shop/product/G1FT5LL/A/refurb",
                    "price": {"currentPrice": {"raw_amount": "2399.00"}},
                    "filters": {
                        "dimensions": {
                            "refurbClearModel": "macbookpro",
                            "dimensionScreensize": "16inch",
                            "tsMemorySize": "36gb",
                            "dimensionCapacity": "1tb",
                        }
                    },
                },
                {
                    "partNumber": "FGE44LL/A",
                    "title": "Refurbished 16-inch MacBook Pro Apple M5 Pro chip - Silver",
                    "productDetailsUrl": "/shop/product/FGE44LL/A/refurb",
                    "price": {"currentPrice": {"raw_amount": "2449.00"}},
                    "filters": {
                        "dimensions": {
                            "refurbClearModel": "macbookpro",
                            "dimensionScreensize": "16inch",
                            "tsMemorySize": "24gb",
                            "dimensionCapacity": "1tb",
                        }
                    },
                },
            ]
        }
        html = f"<script>window.REFURB_GRID_BOOTSTRAP = {json.dumps(payload)};</script>"
        items = scrape_apple_refurb(html)
        self.assertEqual(len(items), 2)
        matches = [x for x in items if is_target_match(x, self.settings)]
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].source_id, "G1FT5LL/A")

    def test_scrape_appleinsider_table(self) -> None:
        html = """
        <table>
          <tr>
            <th>Configurations</th><th>Best Price</th><th>Apple</th><th>Expercom</th><th>Amazon</th><th>B&amp;H Photo</th>
          </tr>
          <tr>
            <td>M5 Pro, 18C CPU, 20C GPU, 48GB, 1TB, Standard Display, Space Black</td>
            <td>$2,449</td>
            <td>$3,599</td>
            <td><a href="/pg-out/?sid=1">$2,449</a></td>
            <td><a href="/pg-out/?sid=2">sold out as of 12/05/26</a></td>
            <td><a href="/pg-out/?sid=3">$2,499 as of 12/05/26</a></td>
          </tr>
        </table>
        """
        items = scrape_appleinsider(html, page_url="https://prices.appleinsider.com/macbook-pro-16-inch-m5-pro")
        self.assertEqual(len(items), 2)
        self.assertTrue(all(is_target_match(x, self.settings) for x in items))
        self.assertEqual(sorted(x.price for x in items), [2449.0, 2499.0])

    def test_scrape_owc_json(self) -> None:
        owc_data = {
            "familyUrlStub": "macbook-pro",
            "machineHeadline": "Apple 16-inch MacBook Pro (M4 Series, Late 2024)",
            "startingAt": 1979.0,
            "soldout": False,
            "systems": [
                {
                    "systemItemNumber": "UARE1IS4X1X1XXB",
                    "gradeInfo": "Used, Excellent",
                    "purchasable": True,
                    "price": {"value": 1979.0},
                    "systemDetails": ["24GB RAM", "512GB SSD"],
                    "options": [
                        {
                            "optionGroupLabel": "Memory. Do more, faster.",
                            "optionValues": [
                                {
                                    "itemNumber": "UARE2WS6X1X1XXB",
                                    "priceOperator": "+",
                                    "priceDiff": 450,
                                    "label": "36GB RAM",
                                    "alsoChanges": "Apple M4 Max with 14-core CPU, 32-core GPU, 1.0TB SSD",
                                },
                                {
                                    "itemNumber": "UARE2WS6X1X1GOOD",
                                    "priceOperator": "+",
                                    "priceDiff": 350,
                                    "label": "36GB RAM",
                                    "alsoChanges": "Apple M4 Max, 1.0TB SSD, Used, Good",
                                },
                            ],
                        }
                    ],
                }
            ],
        }
        html = f"<html><script>\nvar cfg = {json.dumps(owc_data)};\n</script></html>"
        items = scrape_owc(html, page_url="https://eshop.macsales.com/configure-my-mac/test?sku=UARE1IS4X1X1XXB")
        matches = [x for x in items if is_target_match(x, self.settings)]
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].source_id, "UARE2WS6X1X1XXB")
        self.assertEqual(matches[0].price, 2429.0)

    def test_scrape_abt(self) -> None:
        html = """
        <div class="product-card">
          <a href="/Apple-MBP/p/253104.html">Apple MacBook Pro Laptop with 16.3-Inch PROLED XDR Display M5 Pro Chip 48GB RAM 1TB SSD in Silver</a>
          <div>In Stock Your Price: $2,499.00 Regular Price: $3,599.00</div>
        </div>
        """
        items = scrape_abt(html)
        self.assertEqual(len(items), 1)
        self.assertTrue(is_target_match(items[0], self.settings))

    def test_scrape_slickdeals_rss(self) -> None:
        now_rfc = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
        xml = f"""<?xml version="1.0"?>
        <rss version="2.0"><channel>
          <item>
            <title>Apple 16-inch MacBook Pro: M4 Max, 36GB RAM, 1TB SSD $2,399 + Free Shipping on $35+</title>
            <link>https://slickdeals.net/f/12345</link>
            <guid>thread-12345</guid>
            <pubDate>{now_rfc}</pubDate>
            <description>B&amp;H has it for $2,399 (Save $800 off MSRP).</description>
          </item>
          <item>
            <title>[Expired] Apple 16-inch MacBook Pro M4 Max 36GB 1TB $1,999</title>
            <link>https://slickdeals.net/f/99999</link>
            <guid>thread-99999</guid>
            <pubDate>{now_rfc}</pubDate>
            <description>Dead deal</description>
          </item>
        </channel></rss>
        """
        items = scrape_slickdeals_rss(xml)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].price, 2399.0)
        self.assertTrue(is_target_match(items[0], self.settings))

    def test_scrape_bestbuy_and_ebay_api(self) -> None:
        bb_json = json.dumps(
            {
                "products": [
                    {
                        "sku": "6600112",
                        "name": 'Apple - MacBook Pro 16" - M4 Max - 36GB Memory - 1TB SSD - Space Black',
                        "salePrice": 2449.99,
                        "onlineAvailability": True,
                    }
                ]
            }
        )
        bb_items = scrape_bestbuy_api(bb_json)
        self.assertEqual(len(bb_items), 1)
        self.assertTrue(is_target_match(bb_items[0], self.settings))

        ebay_json = json.dumps(
            {
                "itemSummaries": [
                    {
                        "itemId": "v1|123|0",
                        "title": 'Apple MacBook Pro 16" M4 Pro 48GB RAM 2TB SSD Space Black',
                        "itemWebUrl": "https://www.ebay.com/itm/123",
                        "price": {"value": "2350.00", "currency": "USD"},
                        "shippingOptions": [{"shippingCost": {"value": "0.00"}}],
                        "buyingOptions": ["FIXED_PRICE"],
                        "conditionId": "2020",
                        "condition": "Very Good - Refurbished",
                    },
                    {
                        "itemId": "v1|999|0",
                        "title": 'Apple MacBook Pro 16" M4 Pro 48GB RAM 1TB SSD',
                        "itemWebUrl": "https://www.ebay.com/itm/999",
                        "price": {"value": "2100.00", "currency": "USD"},
                        "buyingOptions": ["AUCTION"],
                        "conditionId": "2020",
                        "condition": "Very Good - Refurbished",
                    },
                ]
            }
        )
        ebay_items = scrape_ebay_api(ebay_json)
        matches = [x for x in ebay_items if is_target_match(x, self.settings)]
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].source_id, "v1|123|0")

    def test_scrape_bestbuy_unofficial_ssr_and_priceblocks(self) -> None:
        ssr_payload = {
            "events": [
                {
                    "value": {
                        "products": [
                            {
                                "__typename": "Product",
                                "skuId": "12743523",
                                "name": {
                                    "short": "Apple - Refurbished Excellent - MacBook Pro 16-inch Laptop - Apple M4 Pro chip - 48GB Memory - 1TB SSD - Silver"
                                },
                                "condition": {"type": "refurbished excellent"},
                                "price": {"customerPrice": 2449.0},
                                "url": {"pdp": "https://www.bestbuy.com/product/mbp16/J4XRGZQKHQ"},
                            },
                            {
                                "__typename": "Product",
                                "skuId": "6611772",
                                "name": {
                                    "short": "Apple - Geek Squad Refurbished Good - MacBook Pro 16-inch Laptop - Apple M4 Pro chip - 48GB Memory - 1TB SSD"
                                },
                                "condition": {"type": "refurbished good"},
                                "price": {"customerPrice": 2399.0},
                                "url": {"pdp": "https://www.bestbuy.com/product/mbp16-good/ABC"},
                            },
                            {
                                "__typename": "Product",
                                "skuId": "6611773",
                                "name": {
                                    "short": "Apple - Geek Squad Refurbished Good - MacBook Pro 16-inch Laptop - Apple M4 Max chip - 36GB Memory - 1TB SSD"
                                },
                                "condition": {"type": "refurbished good"},
                            },
                        ]
                    }
                }
            ]
        }
        html = (
            "<script>(window[Symbol.for(\"ApolloSSRDataTransport\")] ??= []).push("
            + json.dumps(ssr_payload)
            + ")</script>"
        )
        ssr_items = scrape_bestbuy_html(html)
        self.assertEqual(len(ssr_items), 2)
        ssr_matches = [x for x in ssr_items if is_target_match(x, self.settings)]
        self.assertEqual(len(ssr_matches), 1)
        self.assertEqual(ssr_matches[0].source_id, "12743523")

        pb_payload = json.dumps(
            [
                {
                    "sku": {
                        "buttonState": {"buttonState": "ADD_TO_CART", "skuId": "6602756"},
                        "condition": "new",
                        "names": {
                            "short": "Apple - MacBook Pro 16-inch Laptop - Apple M4 Pro chip - 48GB Memory - 1TB SSD - Space Black"
                        },
                        "price": {"currentPrice": 2499.0},
                    }
                },
                {
                    "sku": {
                        "buttonState": {"buttonState": "ADD_TO_CART", "skuId": "6611773"},
                        "condition": "refurbished",
                        "names": {
                            "short": "Apple - Refurbished MacBook Pro 16-inch Apple M4 Max chip - 36GB Memory - 1TB SSD - Space Black"
                        },
                        "price": {"currentPrice": 2399.0},
                    }
                },
            ]
        )
        pb_items = scrape_bestbuy_priceblocks(
            pb_payload,
            ssr_by_sku={
                "6611773": {
                    "condition": {"type": "refurbished good"},
                    "url": {"pdp": "https://www.bestbuy.com/product/mbp16-good/DEF"},
                }
            },
        )
        self.assertEqual(len(pb_items), 2)
        pb_matches = [x for x in pb_items if is_target_match(x, self.settings)]
        self.assertEqual(len(pb_matches), 1)
        self.assertEqual(pb_matches[0].source_id, "6602756")

    def test_scrape_expercom_shopify_json(self) -> None:
        payload = json.dumps(
            {
                "products": [
                    {
                        "id": 154996,
                        "title": "16-inch MacBook Pro - M5 Pro 18-core CPU 20-core GPU - 48GB Memory - 1TB Storage - Silver",
                        "handle": "16-inch-macbook-pro-m5-pro-48gb-1tb-silver",
                        "product_type": "MacBook Pro",
                        "tags": ["Apple", "M5 Pro"],
                        "variants": [
                            {"id": 551122, "title": "Default Title", "price": "2449.00", "available": True}
                        ],
                    },
                    {
                        "id": 154997,
                        "title": "16-inch MacBook Pro - M4 Pro - 24GB Memory - 512GB Storage",
                        "handle": "16-inch-macbook-pro-m4-pro-24gb-512gb",
                        "variants": [
                            {"id": 551123, "title": "Default Title", "price": "2199.00", "available": True}
                        ],
                    },
                ]
            }
        )
        items = scrape_expercom(payload)
        self.assertEqual(len(items), 2)
        matches = [x for x in items if is_target_match(x, self.settings)]
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].source_id, "551122")
        self.assertEqual(matches[0].retailer, "Expercom")

    def test_fetch_ebay_api_uses_three_queries_per_minute_with_newly_listed(self) -> None:
        seen_calls: list[tuple[str, str]] = []

        class FakeClient:
            def get(self, url: str, **_kwargs: object) -> str:
                qs = parse_qs(urlparse(url).query)
                seen_calls.append((qs["q"][0], qs.get("sort", [""])[0]))
                return json.dumps({"itemSummaries": []})

        settings = Settings(ebay_client_id="id", ebay_client_secret="secret")
        with patch("sources._get_ebay_token", return_value="tok"):
            for m in range(4):
                fetch_ebay_api(FakeClient(), settings, now=float(m * 60))

        self.assertEqual(len(seen_calls), 12)
        self.assertEqual(
            set(seen_calls),
            {
                ("MacBook Pro 16 M4", "newlyListed"),
                ("MacBook Pro 16 M5", "newlyListed"),
                ("MacBook Pro 16 M4 48GB", ""),
                ("MacBook Pro 16 M4 Max 36GB", ""),
                ("MacBook Pro 16 M5 48GB", ""),
                ("MacBook Pro 16 64GB", ""),
            },
        )


if __name__ == "__main__":
    unittest.main()
