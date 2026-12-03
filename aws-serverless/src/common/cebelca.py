"""Cebelca invoicing - faithful port of upload_to_cebelca().

The only behavioural change vs the original: the finalized invoice PDF is
archived to S3 (INVOICE_BUCKET) and pushed straight to the accountant's shared
Dropbox folder via the HTTP API, instead of being piped to ``rclone rcat``
(rclone can't run in Lambda). Everything else (partner assure -> invoice-sent
insert -> line item -> fiscalized finalize) is unchanged.
"""
import json
import logging
import os
import time
from datetime import datetime

import boto3
import requests
from unidecode import unidecode

from . import config, dropbox

log = logging.getLogger()

API = "https://www.cebelca.biz/API"
PDF_API = "https://www.cebelca.biz/API-pdf"
DROPBOX_FOLDER = "/ALEŠ POGAČAR s.p Shared/izdani_racuni_upload"
_s3 = boto3.client("s3")
_BUCKET = os.environ.get("INVOICE_BUCKET")


def _post(params, data=None, headers=None):
    return requests.post(
        API, params=params, data=data,
        headers=headers or {"Content-Type": "application/x-www-form-urlencoded"},
        auth=config.cebelca_auth(), verify=True, timeout=30,
    )


def _extract_obj(text):
    """Cebelca returns '[[ {..} ]]'-wrapped JSON in several calls."""
    inner = text.split("[[")[1].split("]]")[0]
    return json.loads(inner)


def upload_invoice(name, arrival, price):
    """Create + fiscalize a Cebelca invoice for an arrival, if one doesn't exist yet.

    Returns a dict {"invoiceId", "docnum", "year"} once an invoice exists for
    that arrival date (created now or already present) - invoiceId/docnum/year
    are None if it already existed (nothing new to archive, so the caller has
    nothing to retry). Returns None on failure, so the caller can retry on the
    next scheduled run.
    """
    try:
        # 1) Has an invoice already been issued for this arrival date?
        resp = _post({"_r": "invoice-sent", "_m": "select-all"})
        if not resp.ok:
            log.error("Cebelca select-all returned %s", resp.status_code)
            return None
        conv = json.loads(resp.content.decode())
        all_dates_sent = [x["date_sent"] for x in conv[0]]

        arrival_dt = datetime.strptime(arrival, "%Y-%m-%d")
        arrival_str = arrival_dt.strftime("%d.%m.%Y")
        arrival_iso = arrival_dt.strftime("%Y-%m-%d")

        if arrival_iso in all_dates_sent:
            log.info("Cebelca invoice already exists for arrival %s", arrival_iso)
            return {"invoiceId": None, "docnum": None, "year": None}

        log.info("Inserting new Cebelca invoice for %s (%s)", name, arrival_str)

        # 2) Ensure the partner exists.
        resp = _post({"_r": "partner", "_m": "assure"}, data="name=" + unidecode(name))
        if not resp.ok:
            log.error("Cebelca partner assure returned %s", resp.status_code)
            return None
        id_gosta = _extract_obj(resp.content.decode())["id"]
        log.info("Cebelca partner id: %s", id_gosta)

        # 3) Create the invoice header.
        resp = _post(
            {"_r": "invoice-sent", "_m": "insert-into"},
            data={
                "date_sent": arrival_str,
                "date_to_pay": arrival_str,
                "date_served": arrival_str,
                "id_partner": id_gosta,
            },
        )
        if not resp.ok:
            log.error("Cebelca invoice-sent insert returned %s", resp.status_code)
            return None
        id_racuna = _extract_obj(resp.content.decode())["id"]
        log.info("Cebelca invoice id: %s", id_racuna)

        # 4) Add the line item.
        price_rounded = round(float(price), 2)
        line = (
            "title=Short-term apartment rental"
            "&qty=1&mu=kom"
            f"&price={price_rounded}"
            "&vat=0&discount=0"
            f"&id_invoice_sent={id_racuna}"
        )
        resp = _post({"_r": "invoice-sent-b", "_m": "insert-into"}, data=line)
        if not resp.ok:
            log.error("Cebelca line-item insert returned %s", resp.status_code)
            return None

        # 5) Finalize + fiscalize.
        resp = _post(
            {"_r": "invoice-sent", "_m": "finalize-invoice"},
            data={
                "id": id_racuna,
                "id_location": 2,
                "fiscalize": "1",
                "op-tax-id": "69839948",
                "op-name": "AP",
                "test_mode": "0",
            },
        )
        if not resp.ok:
            log.error("Cebelca finalize returned %s", resp.status_code)
            return None
        docnum = _extract_obj(resp.content.decode())["docnum"]
        log.info("Cebelca invoice finalized: %s", docnum)
        time.sleep(3)

        return {"invoiceId": id_racuna, "docnum": docnum, "year": arrival_dt.year}

    except Exception:
        log.exception("Cebelca upload failed")
        return None


def archive_pdf(id_racuna, docnum, year):
    """Download the fiscalized invoice PDF, archive to S3, push to Dropbox.

    Safe to call repeatedly (S3 put + Dropbox upload both overwrite). Returns
    True only once the Dropbox push is confirmed - callers should keep
    retrying (e.g. on the next scheduled run) while this returns False.
    """
    url = (
        f"{PDF_API}?id={id_racuna}&format=PDF&doctitle=Ra%C4%8Dun%20%C5%A1t."
        "&lang=en&disposition=inline&res=invoice-sent&preview=0"
    )
    try:
        resp = requests.get(
            url,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            auth=config.cebelca_auth(), verify=True, timeout=30,
        )
        resp.raise_for_status()
        if not resp.headers.get("Content-Type", "").startswith("application/pdf"):
            log.warning("Cebelca PDF response was not application/pdf for %s", docnum)
            return False
        data = resp.content
    except requests.exceptions.HTTPError as e:
        log.error("HTTP error downloading Cebelca PDF (%s): %s",
                  e.response.status_code, e.response.text[:200])
        return False
    except Exception:
        log.exception("Failed to download Cebelca PDF for %s", docnum)
        return False

    filename = f"racun_{docnum}.pdf"

    if _BUCKET:
        try:
            key = f"invoices/{year}/{filename}"
            _s3.put_object(Bucket=_BUCKET, Key=key, Body=data, ContentType="application/pdf")
            log.info("Archived invoice PDF to s3://%s/%s", _BUCKET, key)
        except Exception:
            log.exception("Failed to archive Cebelca PDF to S3 for %s", docnum)
    else:
        log.warning("INVOICE_BUCKET not set - skipping S3 archive")

    try:
        dropbox.upload_file(data, f"{DROPBOX_FOLDER}/{filename}")
        return True
    except Exception:
        log.exception("Failed to push invoice PDF to Dropbox for %s", docnum)
        return False
