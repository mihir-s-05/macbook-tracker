import unittest

from macbook_tracker import Settings, build_ntfy_request, is_target_match, make_listing, parse_specs


class TestTargetFilter(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = Settings(ntfy_topic="test-topic-123")

    def test_parse_specs_variants(self) -> None:
        mem, ssd, chip, model, disp = parse_specs(
            "Apple MacBook Pro Laptop with 16.3\u2011Inch PROLED XDR Display M5 Pro Chip 48GB RAM 1TB SSD"
        )
        self.assertEqual((mem, ssd, chip, model, disp), (48, 1024, "M5 Pro", "MacBook Pro", 16.3))

        mem2, ssd2, chip2, model2, disp2 = parse_specs(
            "Apple 16-inch MacBook Pro M4 Max, 14C CPU, 32C GPU, 36GB, 2.0TB SSD"
        )
        self.assertEqual((mem2, ssd2, chip2, model2, disp2), (36, 2048, "M4 Max", "MacBook Pro", 16.0))

    def test_accepts_all_valid_configurations(self) -> None:
        valid_cases = [
            make_listing(
                "apple_refurb",
                "a1",
                "Refurbished 16-inch MacBook Pro Apple M4 Max chip - 36GB Memory - 1TB SSD",
                "https://www.apple.com/shop/product/test1",
                2399.0,
                condition="apple_certified_refurbished",
            ),
            make_listing(
                "bh",
                "b1",
                'Apple 16.2" MacBook Pro (M4 Pro, 48GB Unified Memory, 1TB SSD, Space Black)',
                "https://www.bhphotovideo.com/c/product/test",
                2499.0,
                condition="new",
            ),
            make_listing(
                "ebay",
                "e1",
                'Apple MacBook Pro 16" M5 Pro 64GB RAM 2TB SSD - Very Good - Refurbished',
                "https://www.ebay.com/itm/123",
                2449.99,
                condition="very_good_refurbished",
            ),
            make_listing(
                "owc",
                "o1",
                "Apple 16-inch MacBook Pro (M4 Series, Late 2024) — 48GB RAM (Apple M4 Max, 2.0TB SSD, Used, Excellent)",
                "https://eshop.macsales.com/configure-my-mac/test?sku=UARE1",
                2299.0,
            ),
        ]
        for item in valid_cases:
            with self.subTest(key=item.key):
                self.assertTrue(is_target_match(item, self.settings), msg=f"Should match: {item}")

    def test_rejects_ram_32gb_or_less(self) -> None:
        for ram_label in ("24GB", "32GB"):
            item = make_listing(
                "bh",
                f"ram-{ram_label}",
                f'Apple 16" MacBook Pro M4 Pro {ram_label} RAM 1TB SSD',
                "https://example.com",
                2299.0,
            )
            self.assertFalse(is_target_match(item, self.settings))

    def test_rejects_non_16_inch_or_air(self) -> None:
        cases = [
            'Apple 14" MacBook Pro M4 Max 36GB RAM 1TB SSD',
            'Apple 15-inch MacBook Air M4 36GB RAM 1TB SSD',
            'Apple 14.2" MacBook Pro M5 Pro 48GB RAM 2TB SSD',
        ]
        for idx, title in enumerate(cases):
            item = make_listing("bh", f"bad-{idx}", title, "https://example.com", 2299.0)
            self.assertFalse(is_target_match(item, self.settings))

    def test_rejects_wrong_chips(self) -> None:
        for chip in ("M3 Max", "M3 Pro", "M4", "M5", "M6 Pro"):
            item = make_listing(
                "bh",
                f"chip-{chip}",
                f'Apple 16" MacBook Pro {chip} 48GB RAM 1TB SSD',
                "https://example.com",
                2299.0,
            )
            self.assertFalse(is_target_match(item, self.settings))

    def test_rejects_wrong_storage(self) -> None:
        for ssd in ("512GB SSD", "4TB SSD"):
            item = make_listing(
                "bh",
                f"ssd-{ssd}",
                f'Apple 16" MacBook Pro M4 Max 48GB RAM {ssd}',
                "https://example.com",
                2399.0,
            )
            self.assertFalse(is_target_match(item, self.settings))

    def test_rejects_bad_conditions_and_auctions(self) -> None:
        bad_titles = [
            'Apple 16" MacBook Pro M4 Max 36GB RAM 1TB SSD - Fair Condition',
            'Apple 16" MacBook Pro M4 Max 36GB RAM 1TB SSD - Scratch and Dent',
            'Apple 16" MacBook Pro M4 Max 36GB RAM 1TB SSD - Open-Box Fair',
            'Apple 16" MacBook Pro M4 Max 36GB RAM 1TB SSD - Used, Good',
            'Apple 16" MacBook Pro M4 Max 36GB RAM 1TB SSD - For Parts Only',
            'Apple 16" MacBook Pro M4 Max 36GB RAM 1TB SSD - Auction Bid Now',
        ]
        for idx, title in enumerate(bad_titles):
            item = make_listing("ebay", f"cond-{idx}", title, "https://example.com", 2199.0)
            self.assertFalse(is_target_match(item, self.settings), msg=title)

    def test_rejects_price_outside_bounds(self) -> None:
        too_high = make_listing(
            "bh",
            "hi",
            'Apple 16" MacBook Pro M4 Max 36GB RAM 1TB SSD',
            "https://example.com",
            2501.0,
        )
        too_low = make_listing(
            "ebay",
            "lo",
            'Apple 16" MacBook Pro M4 Max 36GB RAM 1TB SSD Empty Box',
            "https://example.com",
            199.0,
        )
        self.assertFalse(is_target_match(too_high, self.settings))
        self.assertFalse(is_target_match(too_low, self.settings))

    def test_build_ntfy_request(self) -> None:
        item = make_listing(
            "apple_refurb",
            "F123",
            "Refurbished 16-inch MacBook Pro Apple M4 Max chip - Space Black",
            "https://www.apple.com/shop/product/F123",
            2349.0,
            condition="apple_certified_refurbished",
            memory=36,
            storage=1024,
            chip="M4 Max",
            model="MacBook Pro",
            display_inches=16.0,
        )
        url, headers, body = build_ntfy_request(self.settings, item)
        self.assertEqual(url, "https://ntfy.sh/test-topic-123")
        self.assertEqual(headers["Priority"], "urgent")
        self.assertEqual(headers["Click"], item.url)
        self.assertIn("$2,349.00", body)
        self.assertIn("36 GB RAM", body)
        self.assertIn("1 TB SSD", body)


if __name__ == "__main__":
    unittest.main()
