"""
Duda Onboarding Form Webhook — Pure AWS Lambda Handler

Architecture: async self-invoke pattern.
  - Webhook path: verifies signature, self-invokes worker, returns 200 immediately.
  - Worker path: does the Claude rewrite + Duda API updates on a fresh invocation
    with its own timeout budget.

IAM requirement:
  This Lambda's execution role must have `lambda:InvokeFunction` on itself.

Environment variables:
  DUDA_API_USER          — Duda API username (basic auth)
  DUDA_API_PASS          — Duda API password (basic auth)
  DUDA_WEBHOOK_SECRET    — shared secret for HMAC signature verification.
                           If unset, webhook verification is SKIPPED and a
                           warning is logged — do not run this way in prod.
  ANTHROPIC_API_KEY      — Anthropic API key
"""

import base64
import hashlib
import hmac
import json
import logging
import os
from typing import Any, Optional
from urllib.parse import urlparse

import anthropic
import boto3
import requests
import yaml

log = logging.getLogger()
log.setLevel(logging.INFO)

DUDA_USER = os.environ["DUDA_API_USER"]
DUDA_PASS = os.environ["DUDA_API_PASS"]
DUDA_WEBHOOK_SECRET = os.environ.get("DUDA_WEBHOOK_SECRET", "")
ANTHROPIC_KEY = os.environ["ANTHROPIC_API_KEY"]

DUDA_BASE = "https://api.duda.co/api"
FALLBACK_TEMPLATE_SITE = "dfe8c020"  # Used if template selection fails
_creds = base64.b64encode(f"{DUDA_USER}:{DUDA_PASS}".encode()).decode()

# Load templates registry at cold start.
_TEMPLATES_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates.yaml")
try:
    with open(_TEMPLATES_PATH, "r", encoding="utf-8") as _f:
        TEMPLATES: dict = yaml.safe_load(_f) or {}
    log.info(f"Templates registry loaded: {list(TEMPLATES.keys())}")
except Exception as _e:
    TEMPLATES = {}
    log.warning(f"Could not load templates.yaml: {_e}")

duda_session = requests.Session()
duda_session.headers.update({
    "Authorization": f"Basic {_creds}",
    "Content-Type": "application/json",
})

# Explicit timeout so a hung Anthropic call doesn't wedge the worker.
claude = anthropic.Anthropic(api_key=ANTHROPIC_KEY, timeout=20.0)

# Reused across warm invocations.
lambda_client = boto3.client("lambda")
ses_client = boto3.client("ses", region_name="us-east-1")

NOTIFICATION_RECIPIENTS = [
    "pcbackdraftmarketing@gmail.com",
]
NOTIFICATION_BCC = "pcbackdraftmarketing@gmail.com"
NOTIFICATION_SENDER = "Backdraft Marketing Team <pcbackdraftmarketing@gmail.com>"
REPLY_TO = "pcbackdraftmarketing@gmail.com"

# Load welcome email template at cold start.
_WELCOME_EMAIL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "welcome_email.html")
try:
    with open(_WELCOME_EMAIL_PATH, "r", encoding="utf-8") as _f:
        _WELCOME_EMAIL_TEMPLATE = _f.read()
    log.info("Welcome email template loaded.")
except Exception as _e:
    _WELCOME_EMAIL_TEMPLATE = ""
    log.warning(f"Could not load welcome_email.html: {_e}")

# ---------------------------------------------------------------------------
# Field mapping — form label → target + key
# ---------------------------------------------------------------------------
FIELD_MAP = {
    # → Business Info
    "Business Name":        {"target": "business_info", "key": "business_name"},
    "Business Email":       {"target": "business_info", "key": "email"},
    "Business Phone":       {"target": "business_info", "key": "phone"},
    "Street Address":       {"target": "business_info", "key": "street"},
    "City":                 {"target": "business_info", "key": "city"},
    "State":                {"target": "business_info", "key": "state"},
    "Zip Code":             {"target": "business_info", "key": "zip"},
    "Business Hours":       {"target": "business_info", "key": "hours"},
    "Facebook":             {"target": "business_info", "key": "facebook"},
    "Instagram":            {"target": "business_info", "key": "instagram"},
    "Google Business":      {"target": "business_info", "key": "google"},
    "LinkedIn":             {"target": "business_info", "key": "linkedin"},

    # → Content Library (Claude rewrites these)
    "Business Industry":    {"target": "content_library", "key": "business_industry"},
    "Services Summary":     {"target": "content_library", "key": "services_summary"},
    "Business Value Hook":  {"target": "content_library", "key": "business_value_hook"},
    "Tagline":              {"target": "content_library", "key": "tagline"},
    "Target Audience":      {"target": "content_library", "key": "target_audience"},
    "Service Area":         {"target": "content_library", "key": "service_area"},

    # → Content Library (pass-through, no rewrite)
    "Owner Name":           {"target": "content_library", "key": "owner_name"},
    "Owner Phone":          {"target": "content_library", "key": "owner_phone"},
    "Has Existing Site":    {"target": "content_library", "key": "has_existing_site"},
    "Current Site URL":     {"target": "content_library", "key": "current_site_url"},
    "Site Strategy":        {"target": "content_library", "key": "site_strategy"},
    "Design References":    {"target": "content_library", "key": "design_references"},
    "Required Pages":       {"target": "content_library", "key": "required_pages"},
    "Logo Option":          {"target": "content_library", "key": "logo_option"},
    "Logo Link":            {"target": "content_library", "key": "logo_link"},
    "Images Link":          {"target": "content_library", "key": "images_link"},
    "Designer Notes":       {"target": "content_library", "key": "designer_notes"},
    "Other Social":         {"target": "content_library", "key": "other_social"},
}

# Case- and whitespace-insensitive lookup for robustness against form edits.
_FIELD_MAP_NORMALIZED = {k.strip().lower(): v for k, v in FIELD_MAP.items()}

# Fields Claude should rewrite.
REWRITE_KEYS = {
    "services_summary",
    "business_value_hook",
    "business_industry",
    "tagline",
    "target_audience",
    "service_area",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def response(status: int, body: dict) -> dict:
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Headers": "Content-Type",
            "Access-Control-Allow-Methods": "POST, OPTIONS",
        },
        "body": json.dumps(body),
    }


def _coerce_value(raw: Any) -> str:
    """Turn any Duda field value (str, list, dict, None) into a stripped string.

    Duda field types vary: text -> str, multi-select -> list, file upload -> dict.
    """
    if raw is None:
        return ""
    if isinstance(raw, list):
        return ", ".join(str(v).strip() for v in raw if v is not None)
    if isinstance(raw, dict):
        # File uploads and structured fields — pick the most useful member.
        return str(raw.get("url") or raw.get("value") or raw.get("name") or "").strip()
    return str(raw).strip()


def parse_form_fields(form_data: list) -> tuple[dict, dict]:
    business_info: dict = {}
    content_library: dict = {}
    for field in form_data:
        raw_label = field.get("label") or field.get("name") or ""
        label = raw_label.strip().lower()
        value = _coerce_value(field.get("value"))
        if not value:
            continue
        mapping = _FIELD_MAP_NORMALIZED.get(label)
        if not mapping:
            log.warning(f"Unmapped field ignored: '{raw_label}'")
            continue
        target = business_info if mapping["target"] == "business_info" else content_library
        target[mapping["key"]] = value
    return business_info, content_library


def _extract_social_handle(url_or_handle: str) -> str:
    """Extract the account handle from a social URL or return a bare handle as-is.

    Handles common patterns:
      https://facebook.com/mybusiness/         -> mybusiness
      https://www.instagram.com/mybiz?ref=x    -> mybiz
      facebook.com/mybusiness                   -> mybusiness
      @mybusiness                               -> mybusiness
      mybusiness                                -> mybusiness
    """
    val = (url_or_handle or "").strip()
    if not val:
        return ""
    # Bare handle (possibly with @) — no path separators, no scheme.
    if "://" not in val and "/" not in val and "." not in val:
        return val.lstrip("@")
    # Ensure urlparse sees a scheme so netloc/path split correctly.
    if "://" not in val:
        val = "https://" + val
    parsed = urlparse(val)
    segments = [s for s in parsed.path.split("/") if s]
    return segments[0].lstrip("@") if segments else ""


# ---------------------------------------------------------------------------
# Duda webhook signature verification
# ---------------------------------------------------------------------------
def verify_duda_signature(body_raw: str, headers: dict) -> bool:
    """Verify Duda webhook HMAC-SHA256 signature.

    NOTE: The exact header name and signing scheme should be confirmed against
    your Duda webhook configuration — Duda's docs list the header as
    `x-duda-signature` in most integrations, but older webhook types use
    different names. If your setup differs, adjust the header lookup below.
    """
    if not DUDA_WEBHOOK_SECRET:
        log.warning("DUDA_WEBHOOK_SECRET not set — accepting webhook without verification.")
        return True

    # HTTP header names are case-insensitive.
    lower_headers = {k.lower(): v for k, v in (headers or {}).items()}
    provided = (
        lower_headers.get("x-duda-signature")
        or lower_headers.get("x-webhook-signature")
        or ""
    )
    if not provided:
        return False

    # Some providers prefix hex signatures with "sha256=" — strip if present.
    provided_clean = provided.split("=", 1)[-1] if "=" in provided else provided

    expected = hmac.new(
        DUDA_WEBHOOK_SECRET.encode(),
        body_raw.encode(),
        hashlib.sha256,
    ).hexdigest()

    return hmac.compare_digest(expected, provided_clean)


# ---------------------------------------------------------------------------
# Template selection
# ---------------------------------------------------------------------------
def _match_industry(user_industry: str) -> Optional[str]:
    """Fuzzy-match user's industry input to a template collection key."""
    if not user_industry or not TEMPLATES:
        return None
    normalized = user_industry.strip().lower()
    for key in TEMPLATES.keys():
        key_low = key.lower()
        if key_low in normalized or normalized in key_low:
            return key
    return None


def select_template(business_info: dict, content_library: dict) -> str:
    """Pick the best Duda template site_name for this client.

    Logic:
      1. Match the client's industry to a template collection.
      2. If the collection has one variant, use it.
      3. If multiple, ask Claude to pick based on client info.
      4. Fallback to FALLBACK_TEMPLATE_SITE if anything fails.
    """
    industry_input = content_library.get("business_industry", "")
    matched_key = _match_industry(industry_input)

    if not matched_key:
        log.warning(f"No template collection matched industry '{industry_input}'. Using fallback.")
        return FALLBACK_TEMPLATE_SITE

    collection = TEMPLATES[matched_key]
    variants = collection.get("variants", [])
    if not variants:
        log.warning(f"Collection '{matched_key}' has no variants. Using fallback.")
        return FALLBACK_TEMPLATE_SITE

    if len(variants) == 1:
        chosen = variants[0].get("site_name") or FALLBACK_TEMPLATE_SITE
        log.info(f"Single variant in '{matched_key}': using {chosen}")
        return chosen

    # Multiple variants — ask Claude to pick.
    client_context = {
        "business_name": business_info.get("business_name", ""),
        "target_audience": content_library.get("target_audience", ""),
        "service_area": content_library.get("service_area", ""),
        "services_summary": content_library.get("services_summary", ""),
        "business_value_hook": content_library.get("business_value_hook", ""),
        "tagline": content_library.get("tagline", ""),
    }
    variants_summary = [
        {
            "id": v.get("id"),
            "site_name": v.get("site_name"),
            "name": v.get("name"),
            "tagline": v.get("tagline"),
            "description": v.get("description"),
            "design_vibe": v.get("design_vibe"),
            "ideal_client": v.get("ideal_client"),
        }
        for v in variants
    ]

    prompt = (
        f"You are helping select a website template for a new client.\n\n"
        f"CLIENT INFO:\n{json.dumps(client_context, indent=2)}\n\n"
        f"AVAILABLE TEMPLATE VARIANTS:\n{json.dumps(variants_summary, indent=2)}\n\n"
        "Choose the variant that best fits this client based on their business "
        "characteristics, brand voice, and target audience. Return ONLY a JSON "
        "object like: {\"site_name\": \"...\", \"reason\": \"one short sentence\"}"
    )

    try:
        message = claude.messages.create(
            model="claude-sonnet-5",
            max_tokens=300,
            thinking={"type": "disabled"},
            messages=[{"role": "user", "content": prompt}],
        )
        raw = getattr(message.content[0], "text", "").strip()
        # Simple JSON extraction
        start = raw.find("{")
        end = raw.rfind("}") + 1
        if start >= 0 and end > start:
            parsed = json.loads(raw[start:end])
            chosen = parsed.get("site_name", "")
            reason = parsed.get("reason", "")
            valid_names = {v.get("site_name") for v in variants}
            if chosen in valid_names:
                log.info(f"Claude selected variant {chosen} — {reason}")
                return chosen
            log.warning(f"Claude returned invalid site_name '{chosen}'; using first variant.")
    except Exception as e:
        log.exception(f"Template selection via Claude failed: {e}")

    # Fallback to first variant in the collection
    return variants[0].get("site_name") or FALLBACK_TEMPLATE_SITE


# ---------------------------------------------------------------------------
# Duda API
# ---------------------------------------------------------------------------
def _slug_from_url(url: str) -> str:
    """Extract a subdomain slug from an existing website URL.

    Examples:
      https://www.nexusplumbing.com/       -> nexusplumbing
      http://NexusPlumbing.com/about       -> nexusplumbing
      https://nexus-plumbing.godaddysites.com/ -> nexus-plumbing
    """
    import re
    if not url:
        return ""
    s = url.strip()
    s = re.sub(r"^https?://", "", s, flags=re.IGNORECASE)
    s = re.sub(r"^www\.", "", s, flags=re.IGNORECASE)
    s = re.split(r"[/?#]", s, 1)[0]      # drop path/query/fragment
    s = s.split(".")[0]                   # drop TLD and any trailing labels
    s = re.sub(r"[^a-z0-9-]", "", s.lower())
    return s[:40]


def _slug_from_business_name(name: str) -> str:
    """Build a clean slug from the business name, no spaces or hyphens.

    Example: 'Nexus Plumbing' -> 'nexusplumbing'
    """
    import re
    if not name:
        return ""
    return re.sub(r"[^a-z0-9]", "", name.lower())[:40]


def duda_create_site(business_name: str, template_site: str, existing_url: str = "") -> str:
    """Create a new Duda site by duplicating the given template.

    Slug priority for the new site's default subdomain:
      1. Slug derived from the client's existing website URL, if provided.
      2. Slug derived from the business name (spaces/punctuation stripped).
      3. Literal 'client-site' as a last resort.

    Dashboard display name priority:
      1. Domain from the client's existing URL (e.g. 'nexusplumbing.com').
      2. The business name as submitted.

    Returns the new site_name, or empty string on failure.
    """
    slug = (
        _slug_from_url(existing_url)
        or _slug_from_business_name(business_name)
        or "client-site"
    )

    url = f"{DUDA_BASE}/sites/multiscreen/duplicate/{template_site}"
    log.info(f"Creating new Duda site from template {template_site} with slug '{slug}'")
    try:
        r = duda_session.post(url, params={"new_default_domain": slug}, timeout=60)
    except Exception as e:
        log.exception(f"Duda create site request failed: {e}")
        return ""

    if not r.ok:
        log.error(f"Duda create site failed: {r.status_code}: {r.text}")
        return ""

    try:
        new_site_name = r.json().get("site_name", "")
    except Exception:
        log.error(f"Duda create site returned non-JSON: {r.text}")
        return ""

    if new_site_name:
        log.info(f"New site created: {new_site_name}")
        # Update the subdomain prefix so the dashboard shows the client's
        # domain slug or business name instead of the inherited template
        # name (e.g. "plumbing-modern-template-1b16d6…").
        # Priority: currentSiteUrl slug → businessName slug
        dashboard_slug = (
            _slug_from_url(existing_url)
            or _slug_from_business_name(business_name)
            or ""
        )
        if dashboard_slug:
            _duda_update_site_label(new_site_name, dashboard_slug)

    return new_site_name


def _duda_update_site_label(site_name: str, subdomain_prefix: str) -> None:
    """Update the default_domain_prefix shown in the Duda dashboard.

    The Duda Update Site endpoint (POST /sites/multiscreen/update/{site_name})
    accepts `default_domain_prefix` (4-44 chars, alphanumeric + hyphens).
    This is what the dashboard displays as the site label/subdomain.
    """
    url = f"{DUDA_BASE}/sites/multiscreen/update/{site_name}"
    # Enforce Duda's 4-44 char constraint on default_domain_prefix.
    clean = subdomain_prefix.strip()[:44]
    if len(clean) < 4:
        log.warning(
            f"[{site_name}] Subdomain prefix '{clean}' too short (<4 chars), skipping rename."
        )
        return
    payload = {"default_domain_prefix": clean}
    log.info(f"[{site_name}] Updating default_domain_prefix to '{clean}'")
    try:
        r = duda_session.post(url, json=payload, timeout=15)
        if r.ok:
            log.info(f"[{site_name}] Site label updated successfully.")
        else:
            # Non-fatal — the site is still usable, just has the template name.
            log.error(f"[{site_name}] Site label update failed: {r.status_code}: {r.text}")
    except Exception as e:
        log.exception(f"[{site_name}] Site label update request failed: {e}")


def duda_update_business_info(site_name: str, data: dict) -> None:
    base_url = f"{DUDA_BASE}/sites/multiscreen/{site_name}/content"
    payload: dict[str, Any] = {}

    if data.get("business_name"):
        payload["business_data"] = {"name": data["business_name"]}

    location: dict[str, Any] = {}

    if data.get("phone"):
        location["phones"] = [{"phoneNumber": data["phone"], "label": "Phone"}]
    if data.get("email"):
        location["emails"] = [{"emailAddress": data["email"], "label": "Email"}]

    # NOTE: Duda's `business_hours` field expects a structured array like
    #   [{"days": ["MON","TUE",...], "from": "09:00", "to": "17:00"}]
    # not a freeform string. Passing raw form input either silently corrupts
    # existing hours or is rejected. Skipping until a hours-string parser
    # is written; the intake team can populate hours manually.
    # if data.get("hours"):
    #     location["business_hours"] = parse_hours_string(data["hours"])

    address: dict = {}
    if data.get("street"):
        address["streetAddress"] = data["street"]
    if data.get("city"):
        address["city"] = data["city"]
    if data.get("state"):
        address["region"] = data["state"]
    if data.get("zip"):
        address["postalCode"] = data["zip"]
    if address:
        location["address"] = address

    socials: dict = {}
    if data.get("facebook"):
        socials["facebook"] = _extract_social_handle(data["facebook"])
    if data.get("instagram"):
        socials["instagram"] = _extract_social_handle(data["instagram"])
    if data.get("linkedin"):
        socials["linkedin"] = _extract_social_handle(data["linkedin"])
    if data.get("google"):
        # NOTE: `google_plus` is Duda's legacy key. Verify this still maps to
        # the field your templates reference; if you use GBP separately, you
        # may want to route this to a custom content library field instead.
        socials["google_plus"] = _extract_social_handle(data["google"])
    # Drop any empty handles that _extract_social_handle couldn't parse.
    socials = {k: v for k, v in socials.items() if v}
    if socials:
        location["social_accounts"] = socials

    if location:
        payload["location_data"] = location

    if not payload:
        log.info(f"[{site_name}] No business info to update.")
        return

    log.info(f"[{site_name}] Updating business info: fields={list(payload.keys())}")
    r = duda_session.post(base_url, json=payload, timeout=15)
    if r.ok:
        log.info(f"[{site_name}] Business info updated.")
    else:
        log.error(f"[{site_name}] Business info update failed: {r.status_code}: {r.text}")


def duda_update_content_library(site_name: str, custom_texts: list) -> None:
    payload = {"site_texts": {"custom": custom_texts}}
    labels = [t["label"] for t in custom_texts]
    log.info(f"[{site_name}] Updating content library: labels={labels}")
    r = duda_session.post(
        f"{DUDA_BASE}/sites/multiscreen/{site_name}/content",
        json=payload, timeout=15,
    )
    if r.ok:
        log.info(f"[{site_name}] Content library updated.")
    else:
        log.error(f"[{site_name}] Content library update failed: {r.status_code}: {r.text}")


# ---------------------------------------------------------------------------
# Claude rewrite
# ---------------------------------------------------------------------------
REWRITE_SYSTEM_PROMPT = """
You are a professional copywriter for local service business websites.
Rewrite raw client-submitted content to be polished, professional, and compelling.
Rules:
- NEVER invent details not in the original input
- Improve grammar, tone, and clarity
- Warm, trustworthy, and professional tone
- Plain text only — no HTML, no markdown, no bullet symbols
- services_summary: 2-3 short paragraphs max
- business_value_hook: 1-2 punchy sentences
- tagline: short and memorable, 10 words max
- business_industry: short descriptive phrase only
- service_area and target_audience: clean, natural phrasing
Respond with ONLY valid JSON, no preamble, no markdown fences.
"""


def _parse_claude_json(raw: str) -> dict:
    """Extract a JSON object from Claude's response.

    Tolerant of leading/trailing prose or ```json fences even though the
    system prompt forbids them — safer to parse defensively than to fail
    a whole submission on a stray backtick.
    """
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lower().startswith("json"):
            raw = raw[4:]
        raw = raw.strip()
    if not raw.startswith("{"):
        start = raw.find("{")
        end = raw.rfind("}") + 1
        if start == -1 or end <= start:
            raise ValueError("no JSON object found in Claude response")
        raw = raw[start:end]
    return json.loads(raw)


def rewrite_with_claude(content_library: dict) -> dict:
    """Rewrite rewritable fields via Claude. Returns original content on failure."""
    to_rewrite = {
        k: v for k, v in content_library.items()
        if k in REWRITE_KEYS and v and len(v) > 5
    }
    if not to_rewrite:
        log.info("Nothing to rewrite, skipping Claude.")
        return content_library

    log.info(f"Sending to Claude for rewrite: fields={list(to_rewrite.keys())}")

    user_prompt = (
        "Rewrite the following client-submitted content professionally.\n\n"
        + json.dumps(to_rewrite, indent=2)
        + "\n\nReturn ONLY a JSON object with the same keys and rewritten values. "
        "Only include keys that were provided. Do not add or remove keys."
    )

    try:
        message = claude.messages.create(
            model="claude-sonnet-5",
            max_tokens=1500,
            # Adaptive thinking is on by default in Sonnet 5 and eats into
            # max_tokens. This is a straight copy rewrite — no reasoning
            # needed — so disable to keep output within budget and cost low.
            thinking={"type": "disabled"},
            system=REWRITE_SYSTEM_PROMPT,
            messages=[{"role": "user", "content": user_prompt}],
        )
        raw = getattr(message.content[0], "text", "").strip()
        rewritten = _parse_claude_json(raw)
    except Exception as e:
        log.exception(f"Claude rewrite failed, falling back to original content: {e}")
        return content_library

    # Only overwrite keys Claude actually returned; keep originals for the rest.
    return {**content_library, **rewritten}


# ---------------------------------------------------------------------------
# SES notifications
# ---------------------------------------------------------------------------
def send_notification(site_name: str, business_info: dict, content_library: dict) -> None:
    """Send an internal submission notification email via SES."""
    business_name = business_info.get("business_name") or content_library.get("owner_name") or "Unknown"
    owner = content_library.get("owner_name", "N/A")
    phone = business_info.get("phone", "N/A")
    email = business_info.get("email", "N/A")
    industry = content_library.get("business_industry", "N/A")
    service_area = content_library.get("service_area", "N/A")
    services = content_library.get("services_summary", "N/A")
    hook = content_library.get("business_value_hook", "N/A")
    pages = content_library.get("required_pages", "N/A")
    logo = content_library.get("logo_link", "N/A")
    images = content_library.get("images_link", "N/A")
    notes = content_library.get("designer_notes", "N/A")

    subject = f"New Onboarding Submission: {business_name}"
    body = f"""New client onboarding form submitted.

SITE: {site_name}

--- BUSINESS INFO ---
Business Name:  {business_name}
Owner:          {owner}
Phone:          {phone}
Email:          {email}
Industry:       {industry}
Service Area:   {service_area}

--- SERVICES ---
{services}

--- VALUE HOOK ---
{hook}

--- WEBSITE SETUP ---
Required Pages: {pages}
Logo:           {logo}
Images:         {images}

--- DESIGNER NOTES ---
{notes}
"""
    try:
        ses_client.send_email(
            Source=NOTIFICATION_SENDER,
            Destination={
                "ToAddresses": NOTIFICATION_RECIPIENTS,
                "BccAddresses": [NOTIFICATION_BCC],
            },
            ReplyToAddresses=[REPLY_TO],
            Message={
                "Subject": {"Data": subject},
                "Body": {"Text": {"Data": body}},
            },
        )
        log.info(f"[{site_name}] Internal notification email sent.")
    except Exception as e:
        log.exception(f"[{site_name}] Failed to send notification email: {e}")


def send_welcome_email(site_name: str, client_email: str, owner_name: str) -> None:
    """Send a welcome email to the client via SES."""
    if not client_email:
        log.warning(f"[{site_name}] No client email found, skipping welcome email.")
        return
    if not _WELCOME_EMAIL_TEMPLATE:
        log.warning(f"[{site_name}] Welcome email template not loaded, skipping.")
        return

    display_name = owner_name.split()[0] if owner_name else "there"
    html_body = _WELCOME_EMAIL_TEMPLATE.replace("{{owner_name}}", display_name)

    try:
        ses_client.send_email(
            Source=NOTIFICATION_SENDER,
            Destination={
                "ToAddresses": [client_email],
                "BccAddresses": [NOTIFICATION_BCC],
            },
            ReplyToAddresses=[REPLY_TO],
            Message={
                "Subject": {"Data": "Welcome to Backdraft Marketing — We've Got You!"},
                "Body": {
                    "Html": {"Data": html_body},
                    "Text": {"Data": (
                        f"Hi {display_name},\n\n"
                        "Thanks for submitting your onboarding form! We've received everything "
                        "and we're already getting to work on your new website.\n\n"
                        "What happens next:\n"
                        "1. We'll build out your site based on your answers.\n"
                        "2. A project coordinator will reach out within 2-3 business days with a preview link.\n"
                        "3. If you have a logo, please email it to backdraftmarketingllc@gmail.com\n\n"
                        "Have questions? Just reply to this email.\n\n"
                        "The Backdraft Marketing Team\n"
                        "backdraftmarketingllc@gmail.com"
                    )},
                },
            },
        )
        log.info(f"[{site_name}] Welcome email sent to {client_email}.")
    except Exception as e:
        log.exception(f"[{site_name}] Failed to send welcome email: {e}")


# ---------------------------------------------------------------------------
# Pipeline (runs in worker invocation, not the webhook invocation)
# ---------------------------------------------------------------------------
def process_form_submission(site_name: str, form_data: list) -> None:
    log.info(f"[{site_name or 'NEW'}] Pipeline started.")
    try:
        business_info, content_library = parse_form_fields(form_data)
        log.info(
            f"[{site_name or 'NEW'}] Parsed: "
            f"business_info_fields={list(business_info.keys())} "
            f"content_fields={list(content_library.keys())}"
        )

        # If no site_name provided, create a new one from the best-matching template.
        if not site_name:
            business_name = business_info.get("business_name") or "client-site"
            # Only use the client's existing URL if they said they have one.
            has_existing = (content_library.get("has_existing_site", "") or "").strip().lower()
            existing_url = ""
            if has_existing in ("yes", "y", "true", "1"):
                existing_url = content_library.get("current_site_url", "") or ""
            template_site = select_template(business_info, content_library)
            site_name = duda_create_site(business_name, template_site, existing_url)
            if not site_name:
                log.error("Failed to create Duda site; aborting pipeline.")
                return

        if business_info:
            duda_update_business_info(site_name, business_info)

        if content_library:
            rewritten = rewrite_with_claude(content_library)
            custom_texts = [
                {"label": key, "text": value}
                for key, value in rewritten.items()
                if value
            ]
            if custom_texts:
                duda_update_content_library(site_name, custom_texts)

        client_email = business_info.get("email", "")
        owner_name = content_library.get("owner_name", "")
        send_notification(site_name, business_info, content_library)
        send_welcome_email(site_name, client_email, owner_name)

        log.info(f"[{site_name}] Pipeline complete.")
    except Exception as e:
        log.exception(f"[{site_name}] Pipeline error: {e}")


# ---------------------------------------------------------------------------
# Lambda handler — two paths, one function
# ---------------------------------------------------------------------------
def _handle_worker(event: dict) -> dict:
    """Async worker path — invoked by the webhook handler."""
    site_name = event["site_name"]
    form_data = event["form_data"]
    process_form_submission(site_name, form_data)
    return {"status": "processed", "site_name": site_name}


def _handle_webhook(event: dict, context) -> dict:
    """Sync webhook path — verify, enqueue, return 200."""
    method = event.get("requestContext", {}).get("http", {}).get("method", "")
    if method == "OPTIONS":
        return response(200, {"status": "ok"})

    path = event.get("rawPath", event.get("path", "/"))
    if path == "/health" or (not event.get("body") and not event.get("event_type")):
        return response(200, {"status": "ok"})

    body_raw = event.get("body", "{}")
    if event.get("isBase64Encoded"):
        try:
            body_raw = base64.b64decode(body_raw).decode()
        except Exception:
            return response(400, {"error": "invalid base64"})
    if not isinstance(body_raw, str):
        body_raw = json.dumps(body_raw)

    # Verify BEFORE parsing — signature covers the raw bytes.
    if not verify_duda_signature(body_raw, event.get("headers", {})):
        log.warning("Rejected webhook: invalid signature.")
        return response(401, {"error": "invalid signature"})

    try:
        body = json.loads(body_raw)
    except Exception:
        return response(400, {"error": "invalid JSON"})

    event_type = body.get("event_type")
    site_name = body.get("resource_data", {}).get("site_name", "") or ""
    log.info(f"Webhook received: event_type={event_type} site_name={site_name or '(none - will create new site)'}")

    if event_type != "FORM_SUBMITTED":
        return response(200, {"status": "ignored", "event_type": event_type})

    form_data = body.get("resource_data", {}).get("form_data", [])
    if not form_data:
        return response(200, {"status": "ignored", "reason": "empty form_data"})

    # Async self-invoke — returns immediately, worker runs on its own budget.
    try:
        lambda_client.invoke(
            FunctionName=context.function_name,
            InvocationType="Event",
            Payload=json.dumps({
                "_internal_task": "process_form",
                "site_name": site_name,
                "form_data": form_data,
            }).encode(),
        )
    except Exception as e:
        log.exception(f"Failed to enqueue worker for site {site_name}: {e}")
        return response(500, {"error": "enqueue failed"})

    return response(200, {"status": "accepted", "site_name": site_name})


def handler(event, context):
    # Worker path — recognized by internal marker set at self-invoke time.
    if isinstance(event, dict) and event.get("_internal_task") == "process_form":
        log.info(f"Worker invocation: site={event.get('site_name')}")
        return _handle_worker(event)

    # Webhook path — NOTE: do not log full event; it contains PII.
    log.info(
        f"Webhook invocation: "
        f"path={event.get('rawPath', event.get('path', '/'))} "
        f"method={event.get('requestContext', {}).get('http', {}).get('method', '')}"
    )
    return _handle_webhook(event, context)