"""AJPES eTurizem SOAP reporting - port of insert_to_eturizem().

mTLS client cert + key are loaded from Secrets Manager (base64) and written to
/tmp by config.eturizem_cert_paths(). The zst sequence number is an atomic
DynamoDB counter instead of the old SQLite rowid+52.
"""
import logging
import os

import lxml.etree as ET
import pycountry
from requests import Session
from zeep import Client
from zeep.transports import Transport

from . import config, store

log = logging.getLogger()

WSDL = "https://www.ajpes.si/wsrno/eTurizem/wsETurizemPorocanje.asmx?WSDL"
ZST_COUNTER = "eturizem_zst"
ZST_START = int(os.environ.get("ETURIZEM_ZST_START", "53"))
ID_NO = os.environ.get("ETURIZEM_IDNO", "")

doc_type_map = {
    "Passport": "P",
    "DNI - Spanish ID (identification) card": "I",
    "Foreigner ID (identification) card": "I",
}

# 3-letter -> 2-letter country codes.
_ccodes = {c.alpha_3: c.alpha_2 for c in pycountry.countries}


def _nationality(country_3):
    if country_3 == "RKS":
        return "XK"
    return _ccodes.get(country_3, "XX")


def report_guest(guest, cas_prihoda, cas_odhoda):
    """Report a single guest to eTurizem. Returns True on success or if already
    reported; False if the report failed (so the caller does not mark done)."""
    ime = guest["firstName"]
    pri = guest["lastName"]

    # De-dup: only the first successful report should go through.
    if not store.guest_seen_before(ime, pri, cas_prihoda):
        log.info("eTurizem: %s %s already reported for %s", ime, pri, cas_prihoda)
        return True

    cert_path, key_path = config.eturizem_cert_paths()
    if not cert_path:
        log.error("eTurizem cert/key not configured in secret - cannot report")
        store.forget_guest(ime, pri, cas_prihoda)
        return False

    zst = store.next_counter(ZST_COUNTER, ZST_START)

    root = ET.Element("knjigaGostov")
    ET.SubElement(root, "row", {
        "idNO": ID_NO,
        "zst": str(zst),
        "ime": ime,
        "pri": pri,
        "sp": guest["sex"],
        "dtRoj": guest["dateOfBirth"][:10],
        "drzava": _nationality(guest["nationalityCountry"]),
        "vrstaDok": doc_type_map.get(guest["documentType"], "P"),
        "idStDok": guest["documentId"],
        "casPrihoda": cas_prihoda,
        "casOdhoda": cas_odhoda,
        "ttObracun": "0",
        "ttVisina": "3.130",
        "status": "1",
    })

    session = Session()
    session.cert = (cert_path, key_path)
    transport = Transport(session=session)
    try:
        client = Client(WSDL, transport=transport)
        resp = client.service.oddajPorocilo(
            uName=config.require("eturizem_username"),
            pwd=config.require("eturizem_password"),
            data=root,
            format=1,
        )
        log.info("eTurizem response: %s", resp)
        root_resp = ET.fromstring(resp.encode() if isinstance(resp, str) else resp)
        if root_resp.attrib.get("success") == "1":
            return True
        log.warning("eTurizem report rejected for %s %s", ime, pri)
    except Exception:
        log.exception("eTurizem report failed for %s %s", ime, pri)

    # Roll back the de-dup marker so a later run can retry.
    store.forget_guest(ime, pri, cas_prihoda)
    return False


def report_monthly(year, month, nights_sold, open_days):
    """Submit the monthly accommodation report (knjigaGostovMesecnoPorocilo)."""
    cert_path, key_path = config.eturizem_cert_paths()
    if not cert_path:
        log.error("eTurizem cert/key not configured - cannot submit monthly report")
        return False

    status_por = "11" if nights_sold > 0 else "12"
    root = ET.Element("knjigaGostovMesecnoPorocilo")
    ET.SubElement(root, "row", {
        "idNO": ID_NO,
        "leto": str(year),
        "mesec": str(month),
        "statusPor": status_por,
        "stDodatnihlezisc": "0",
        "stProdanihNE": str(nights_sold),
        "odprtDni": str(open_days),
    })

    session = Session()
    session.cert = (cert_path, key_path)
    transport = Transport(session=session)
    try:
        client = Client(WSDL, transport=transport)
        resp = client.service.oddajPorocilo(
            uName=config.require("eturizem_username"),
            pwd=config.require("eturizem_password"),
            data=root,
            format=1,
        )
        log.info("eTurizem monthly response: %s", resp)
        root_resp = ET.fromstring(resp.encode() if isinstance(resp, str) else resp)
        if root_resp.attrib.get("success") == "1":
            log.info("eTurizem monthly report accepted: %d-%02d, %d nights", year, month, nights_sold)
            return True
        log.warning("eTurizem monthly report rejected: %s", resp)
    except Exception:
        log.exception("eTurizem monthly report failed for %d-%02d", year, month)
    return False
