"""Quick standalone check: is CheckinScan's API actually returning 500?

Same developer UUID / API key the Lambda uses (apartment/config secret),
fetched here so this runs with no hardcoded credentials in the repo.
"""
import json

import boto3
import requests

REGION = "eu-central-1"
SECRET_ID = "apartment/config"

sm = boto3.client("secretsmanager", region_name=REGION)
secret = json.loads(sm.get_secret_value(SecretId=SECRET_ID)["SecretString"])

headers = {
    "X-DEVELOPER-UUID": secret["checkinscan_developer_uuid"],
    "X-API-KEY": secret["checkinscan_api_key"],
    "Cache-Control": "no-cache",
}

resp = requests.get("https://api.checkinscan.com/api/v1/reservations", headers=headers, timeout=30)
print("Status code:", resp.status_code)
print("Response body:")
print(resp.text)
