"""Query AJPES eTurizem FTP to see what's already been reported.

Downloads the latest daily guest report file and shows all entries for your
accommodation. Set ETURIZEM_IDNO to your object id (same value the stack's
EturizemIdNo parameter carries).
"""
import ftplib
import json
import io
import os
import sys
from pathlib import Path

import boto3
import lxml.etree as ET

REGION = "eu-central-1"
SECRET_ID = "apartment/config"
ID_NO = os.environ.get("ETURIZEM_IDNO", "")
if not ID_NO:
    sys.exit("Set ETURIZEM_IDNO to your AJPES accommodation object id first.")

sm = boto3.client("secretsmanager", region_name=REGION)
secret = json.loads(sm.get_secret_value(SecretId=SECRET_ID)["SecretString"])

FTP_HOST = "prenos.ajpes.si"
FTP_USER = secret["eturizem_username"]
FTP_PASS = secret["eturizem_password"]

print(f"Connecting to FTP {FTP_HOST} as {FTP_USER}...")
ftp = ftplib.FTP(FTP_HOST)
ftp.login(FTP_USER, FTP_PASS)

print("Connected. Listing /eturizem directory...")
ftp.cwd("/eturizem")
files = ftp.nlst()
print("Files found:", files)

# Look for daily guest report files (ETUR_D_*)
daily_files = sorted([f for f in files if "ETUR_D" in f], reverse=True)
monthly_files = sorted([f for f in files if "ETUR_M" in f], reverse=True)

print(f"\nDaily files (newest first): {daily_files[:5]}")
print(f"Monthly files (newest first): {monthly_files[:3]}")

if daily_files:
    latest = daily_files[0]
    print(f"\nDownloading latest daily file: {latest}")
    buf = io.BytesIO()
    ftp.retrbinary(f"RETR {latest}", buf.write)
    buf.seek(0)
    content = buf.read()
    print(f"File size: {len(content)} bytes")

    tree = ET.fromstring(content)
    rows = tree.findall(".//row[@idNO='" + ID_NO + "']")
    print(f"\nEntries for idNO={ID_NO}: {len(rows)}")
    for row in rows:
        print(f"  {row.attrib.get('ime')} {row.attrib.get('pri')} | "
              f"arrival: {row.attrib.get('casPrihoda')} | "
              f"zst: {row.attrib.get('zst')}")

ftp.quit()
