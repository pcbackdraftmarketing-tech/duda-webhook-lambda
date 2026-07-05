# duda-webhook-lambda

AWS Lambda webhook handler for the Backdraft Marketing client onboarding pipeline. Receives form submissions, generates AI-written copy via the Anthropic Claude API, and pushes everything to the correct Duda client site automatically.

---

## What It Does

1. Receives POST request from the client onboarding form via AWS API Gateway
2. Parses form fields (business name, phone, email, socials, niche, etc.)
3. Creates a new Duda site from the master template
4. Pushes business info to Duda's Business Info API
5. Calls Anthropic Claude API to rewrite copy based on client input
6. Pushes generated copy to Duda's Content Library

---

## Project Structure

```
duda-webhook-lambda/
├── webhook_server.py   # Main Lambda handler
├── requirements.txt    # Python dependencies
├── deploy.sh           # Deployment script (zip + upload to AWS)
└── .env                # Local secrets (never committed)
```

---

## Infrastructure

| Component | Detail |
|---|---|
| Lambda function | `duda-webhook` |
| API Gateway endpoint | `https://8j9gia4a9k.execute-api.us-east-1.amazonaws.com/prod/webhook/duda` |
| Lambda timeout | 30 seconds |
| Thread timeout | 25 seconds |

---

## Environment Variables

Stored in AWS Lambda environment variables — never commit these.

| Variable | Description |
|---|---|
| `DUDA_API_USER` | Duda API username |
| `DUDA_API_PASS` | Duda API password |
| `ANTHROPIC_API_KEY` | Anthropic Claude API key |

---

## Deployment

```bash
# Run deploy script (zips and uploads to AWS Lambda)
bash deploy.sh
```

---

## Multi-Site Support

The onboarding form passes `?site=SITE_NAME` as a URL parameter (e.g. `?site=8ef881b1`), allowing one Lambda function to serve multiple client sites dynamically.

---

## Key Duda API Notes

- `social_accounts` must use handles only, not full URLs
- Business Info API requires `business_data` and `location_data` as separate objects
- CORS headers must be returned in every Lambda response
- Webhook event type must be `FORM_SUBMITTED`

---

## Related

- [duda-mcp](../duda-mcp) — MCP integration for interacting with Duda directly from Claude
