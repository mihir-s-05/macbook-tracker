# macbook-tracker

Automated deal tracker for **16-inch MacBook Pro** configurations with **ntfy** phone push notifications and one-command **AWS CloudShell → Lambda** deployment.

## Target criteria

| Spec | Requirement |
| --- | --- |
| Model & Display | **16-inch MacBook Pro** (`16"`, `16.2"`, `16.3"` — excludes MacBook Air and 14"/15") |
| Chip | **M4 Pro**, **M4 Max**, **M5 Pro**, or **M5 Max** |
| Memory (RAM) | **> 32 GB** (`36 GB`, `48 GB`, `64 GB`, `128 GB`) |
| Storage (SSD) | **1 TB or 2 TB** |
| Color | Any |
| Condition | **New**, **Apple Certified Refurbished**, or **Very Good / Excellent Refurbished** |
| Price & Purchase | **$1,200 – $2,500 USD** (`<= $2,500`), **Buy Now** only (no auctions) |

## Sources monitored

- **Apple Certified Refurbished** (`apple_refurb`) — reads Apple's live refurb catalog JSON
- **AppleInsider Price Guide** (`appleinsider`) — compares live prices & stock across Apple, Expercom, Amazon, B&H Photo, and Adorama
- **OWC / MacSales** (`owc`) — monitors Used/Refurbished 16-inch M4 & M5 configurations (`Used, Excellent` / `Used, Premium Condition`)
- **Abt Electronics** (`abt`) — searches in-stock 16-inch M4/M5 MacBook Pros
- **Slickdeals RSS** (`slickdeals`) — catches flash sales & open-box/refurbished deals from Best Buy, Costco, Walmart, Amazon, Woot, B&H, etc.
- **eBay Browse API** (`ebay`) — optional official API (`EBAY_CLIENT_ID` + `EBAY_CLIENT_SECRET`), filtered to `FIXED_PRICE` (Buy It Now) + `New` / `Open Box` / `Certified` / `Excellent` / `Very Good Refurbished` from sellers with ≥98% positive feedback and ≥50 ratings. See [eBay deal logic](#ebay-deal-logic).
- **Best Buy** (`bestbuy`) — optional official API (`BESTBUY_API_KEY`) or opt-in HTML (`ENABLE_BESTBUY_HTML=true`)
- **B&H Photo** (`bh`), **Micro Center** (`microcenter`), **Amazon** (`amazon`), **Adorama** (`adorama`) — opt-in via environment flags (note: AppleInsider already tracks B&H, Amazon, Adorama, and Expercom prices)

---

## 1. Set up ntfy on your phone

1. Install the **ntfy** app on iOS (App Store) or Android (Google Play / F-Droid) and allow notifications.
2. Generate a long, secret topic name (anyone who knows a public `ntfy.sh` topic name can read/post to it):

```bash
python -c "import secrets; print('mbp16-deals-' + secrets.token_hex(12))"
```

3. In the ntfy app, tap **+** and subscribe to that exact topic on `https://ntfy.sh`.
4. Test your phone notification before deploying:

```bash
curl \
  -H "Title: MBP 16 Tracker Test" \
  -H "Priority: urgent" \
  -H "Tags: computer" \
  -H "Click: https://www.apple.com/shop/refurbished/mac/macbook-pro" \
  -d "ntfy is working! Tap to open Apple Refurbished." \
  https://ntfy.sh/<YOUR_TOPIC>
```

---

## 2. Deploy 24/7 from AWS CloudShell (Free Tier friendly)

> **Why deploy to Lambda from CloudShell?** AWS CloudShell itself goes to sleep ~20 minutes after you close the browser tab. Using CloudShell to run `sam build` + `sam deploy` provisions an **AWS Lambda + EventBridge Scheduler (every 5 minutes) + DynamoDB state table** so it keeps checking 24/7 even when your computer and CloudShell are closed.

1. Open the [AWS Management Console](https://console.aws.amazon.com/), pick a region (e.g., `us-west-2`), and click the **CloudShell** icon (`>_`) in the top bar.
2. Upload or clone this project into CloudShell, then run:

```bash
cd macbook_tracker
sam build --use-container
sam deploy --guided
```

3. Suggested answers for `sam deploy --guided`:

```text
Stack Name: macbook-pro-16-tracker
AWS Region: us-west-2
Parameter NtfyTopic: <your secret ntfy topic>
Parameter NtfyToken: <blank unless you use a protected topic>
Parameter NtfyServer: https://ntfy.sh
Parameter MinPrice: 1200
Parameter MaxPrice: 2500
Parameter MinMemoryGB: 36
Parameter MinStorageGB: 1000
Parameter MaxStorageGB: 2048
Parameter AllowedChips: M4 Pro,M4 Max,M5 Pro,M5 Max
Parameter AllowedConditions: new,apple_certified_refurbished,very_good_refurbished
... (leave optional API keys blank or fill in BestBuy/eBay keys)
Confirm changes before deploy: Y
Allow SAM CLI IAM role creation: Y
Save arguments to configuration file: Y
```

4. Trigger one manual test scan from CloudShell:

```bash
FUNCTION_NAME=$(aws cloudformation describe-stacks \
  --stack-name macbook-pro-16-tracker \
  --query "Stacks[0].Outputs[?OutputKey=='FunctionName'].OutputValue" \
  --output text)

aws lambda invoke \
  --function-name "$FUNCTION_NAME" \
  --cli-binary-format raw-in-base64-out \
  --payload '{}' \
  response.json && cat response.json
```

5. Check logs anytime:

```bash
aws logs tail "/aws/lambda/$FUNCTION_NAME" --since 15m
```

To remove all AWS resources later:

```bash
sam delete --stack-name macbook-pro-16-tracker
```

---

## 3. Run locally with `uv`

This project uses `uv` (no `pip` needed):

```bash
uv sync --no-install-project
cp .env.example .env
# Edit .env and set NTFY_TOPIC

# Run a single scan:
RUN_ONCE=true uv run python macbook_tracker.py
```

Run tests:

```bash
uv run python -m unittest discover -s tests -v
```

## eBay deal logic

Everything uses the official Browse API with an application token (no buyer login, no cookies, nothing is ever bought, bid on or offered automatically).

**Search.** Three searches per minute: M4 and M5 sorted by newly listed, plus one rotating high-RAM query. The price window reaches `EBAY_SEARCH_HEADROOM` ($350) above your highest cap, because a public coupon can bring a listing under the cap. Conditions searched: New, Open Box, Certified, Excellent and Very Good Refurbished.

**Seller floor.** Listings from sellers under `EBAY_MIN_FEEDBACK_PCT` (98%) or `EBAY_MIN_FEEDBACK_SCORE` (50 ratings) are dropped. The data comes in the search results, so this costs no extra calls.

**getItem enrichment.** One extra call per listing, made only for promising candidates and in this order:
1. Listings that would alert. Their condition notes are checked for red flags such as MDM, Activation Lock, parts only or liquid damage; negated mentions like "no MDM" are ignored. Return terms and battery health or cycle count, when present, go into the alert.
2. Listings over the cap that show `availableCoupons`. The coupon's real discount, code and expiry are read from getItem.
3. Best Offer listings within `BEST_OFFER_HEADROOM` of the cap.
4. Listings whose title is missing chip, RAM, SSD or screen size. These are filled in from the item specifics; the title always wins where both exist.

Results are cached for up to 6 hours in the existing DynamoDB state item, as derived fields only, in line with eBay's caching rules. A listing is looked up again only after its price changes or the cache expires.

**Budget.** `EBAY_DAILY_CALL_BUDGET` (4,900 of eBay's 5,000 a day) is counted on the eBay day, which runs midnight to midnight Pacific. Every search still due today is reserved first, so getItem only spends what is left over: about 580 calls a day, at most `EBAY_MAX_LOOKUPS_PER_CYCLE` per minute. When the budget runs out, lookups wait, but alerts for listings already under the cap still go out.

**Alert types.**
- `MBP 16" Deal` (urgent): you can buy it now at or under the cap. Coupon prices count only when getItem confirms the coupon, and the alert shows the coupon code, the discount and the list price. A coupon flag that hasn't been checked is never treated as a discount.
- `MBP 16" Offer target` (high): a Best Offer listing between the cap and cap + `BEST_OFFER_HEADROOM`. It re-alerts every 24 hours, and is promoted to a Deal alert if the price drops under the cap.

**Per-config caps.** For example, `PRICE_CAPS="M4 Max:48:*=2700;*:*:2TB=2650"` (`CHIP:RAM:STORAGE=USD`, `*` = any). When several rules match, the highest cap wins. Anything that matches no rule uses `MAX_PRICE`.

**Limitations.** Some things can't be done reliably through the official APIs:
- Personalized coupons and private seller offers aren't visible to application tokens.
- Auto-applied checkout promotions don't always appear in `availableCoupons`.
- Sales tax isn't included.
- A listing that disappears isn't treated as sold.
- No long-term price history is kept, because of eBay's data-retention rules.
