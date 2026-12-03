"""Configuration + secrets loading.

All third-party API tokens live in one Secrets Manager secret (JSON). This
module loads it once per warm Lambda container and caches it. It also
materialises the eTurizem mTLS client cert/key to /tmp on demand.
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import uuid
from datetime import datetime, timezone

import boto3

log = logging.getLogger()
log.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

_secret_cache = None
_CERT_PATH = "/tmp/eturizem_cert.pem"
_KEY_PATH = "/tmp/eturizem_key.pem"


def _load_secret():
    global _secret_cache
    if _secret_cache is None:
        arn = os.environ["CONFIG_SECRET_ARN"]
        client = boto3.client("secretsmanager")
        raw = client.get_secret_value(SecretId=arn)["SecretString"]
        _secret_cache = json.loads(raw)
    return _secret_cache


def get(key, default=None):
    """Return a single value from the config secret."""
    return _load_secret().get(key, default)


def require(key):
    val = get(key)
    if val in (None, ""):
        raise RuntimeError(f"Missing required config value: {key}")
    return val


# ---- convenience headers / values used across modules --------------------

def smoobu_signed_headers(method, path, query_string="", body=""):
    """HMAC-SHA256 signed headers for the Smoobu API.

    Replaces the legacy Api-Key header (sunset 2026-09-25). Canonical string
    and header names per https://docs.smoobu.com/#hmac-authentication - the
    `path` must be the real request path (e.g. "/api/reservations"), and
    `query_string` must be exactly what's sent on the wire (sorted key=value
    pairs joined by "&", or "" if none).
    """
    api_key = require("smoobu_api_key")
    api_secret = require("smoobu_api_secret")
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    nonce = str(uuid.uuid4())
    body_hash = hashlib.sha256(body.encode()).hexdigest()
    canonical = "\n".join([method, path, query_string, timestamp, nonce, body_hash, api_key])
    signature = base64.b64encode(
        hmac.new(api_secret.encode(), canonical.encode(), hashlib.sha256).digest()
    ).decode()
    return {
        "X-API-Key": api_key,
        "X-Timestamp": timestamp,
        "X-Nonce": nonce,
        "X-Signature": signature,
        "Cache-Control": "no-cache",
    }


def checkinscan_header():
    return {
        "X-DEVELOPER-UUID": require("checkinscan_developer_uuid"),
        "X-API-KEY": require("checkinscan_api_key"),
        "Cache-Control": "no-cache",
    }


def nuki_authorization():
    """Nuki wants 'Bearer <token>'. The token is stored without the prefix."""
    return f"Bearer {require('nuki_token')}"


def nuki_header():
    return {"accept": "application/json", "authorization": nuki_authorization()}


def nuki_header_json():
    return {**nuki_header(), "Content-Type": "application/json"}


def cebelca_auth():
    return (require("cebelca_token"), "x")


def sms_recipients():
    """Parse "+38640000001,+38640000002" into ["+38640000001", "+38640000002"]."""
    raw = get("sms_recipients", "") or ""
    return [p.strip() for p in raw.split(",") if p.strip()]


def cleaning_sms_recipients():
    """SMS recipients of the cleaning alert - the cleaning lady ONLY.

    The owner no longer gets this (or any) alert by SMS - owner alerts go by
    email now (see common/email_alert.py). SMS is reserved for the cleaning
    lady, who needs an immediate phone ping. No fallback to the owner list, so
    a misconfig can't accidentally start SMSing the owner again.
    """
    raw = get("cleaning_sms_recipients", "") or ""
    return [p.strip() for p in raw.split(",") if p.strip()]


def laundry_sms_recipients():
    """SMS recipients of the short laundry pickup/delivery alert - the laundry
    lady ONLY. Owner gets the full forecast by email instead. Separate key from
    the cleaning lady's number (different person/service)."""
    raw = get("laundry_sms_recipients", "") or ""
    return [p.strip() for p in raw.split(",") if p.strip()]


def webhook_secret():
    return require("webhook_secret")


def alert_email():
    """Single verified SES identity used as both sender and recipient for
    full-detail alert emails (e.g. the laundry forecast) - SMS stays short
    for cost, email carries the full detail since it's effectively free."""
    return get("alert_email", "") or None


def laundry_email_recipients():
    """Email recipients for the laundry pickup/delivery alert - owner's
    alert_email plus any extra addresses (e.g. the laundry lady's own inbox,
    since her SMS delivery is unreliable) from laundry_email_recipients_extra.
    Owner is always included, unlike the SMS recipients which are laundry-lady-only."""
    return _owner_and_extra("laundry_email_recipients_extra")


def cleaning_email_recipients():
    """Email recipients for the "cleaner didn't enter" alert - owner's
    alert_email plus the cleaning lady's inbox from
    cleaning_email_recipients_extra (texts to Slovenian numbers don't deliver
    while the account is in the SNS SMS sandbox)."""
    return _owner_and_extra("cleaning_email_recipients_extra")


def _owner_and_extra(extra_key):
    """The owner's alert_email plus the comma-separated addresses in extra_key,
    deduplicated, owner first."""
    extra_raw = get(extra_key, "") or ""
    extra = [e.strip() for e in extra_raw.split(",") if e.strip()]
    owner = alert_email()
    recipients = ([owner] if owner else []) + extra
    seen = set()
    out = []
    for r in recipients:
        if r not in seen:
            seen.add(r)
            out.append(r)
    return out


# ---- eTurizem mTLS cert handling -----------------------------------------

def eturizem_cert_paths():
    """Write the base64-encoded client cert+key to /tmp and return the paths.

    Returns (cert_path, key_path) or (None, None) if not configured yet.
    """
    cert_b64 = get("eturizem_cert_pem_b64", "")
    key_b64 = get("eturizem_key_pem_b64", "")
    if not cert_b64 or not key_b64:
        return None, None
    if not os.path.exists(_CERT_PATH):
        with open(_CERT_PATH, "wb") as f:
            f.write(base64.b64decode(cert_b64))
    if not os.path.exists(_KEY_PATH):
        with open(_KEY_PATH, "wb") as f:
            f.write(base64.b64decode(key_b64))
    return _CERT_PATH, _KEY_PATH
