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
- **eBay Browse API** (`ebay`) — optional official API (`EBAY_CLIENT_ID` + `EBAY_CLIENT_SECRET`), filtered to `FIXED_PRICE` (Buy It Now) + `New` / `Certified` / `Excellent` / `Very Good Refurbished`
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
