"""Dropbox upload and folder listing via the HTTP API (rclone can't run in Lambda).

Uses a long-lived OAuth refresh token to mint a short-lived access token on
each call, then uploads a file to a fixed path with the Dropbox v2 content
API, or lists a folder's entry names. Requires a "Full Dropbox" scoped app (the target folder is a shared
folder outside any /Apps/ sandbox), with dropbox_app_key/dropbox_app_secret/
dropbox_refresh_token set in the config secret.
"""
import json
import logging

import requests

from . import config

log = logging.getLogger()

TOKEN_URL = "https://api.dropboxapi.com/oauth2/token"
UPLOAD_URL = "https://content.dropboxapi.com/2/files/upload"
LIST_URL = "https://api.dropboxapi.com/2/files/list_folder"
LIST_CONTINUE_URL = "https://api.dropboxapi.com/2/files/list_folder/continue"


def _access_token():
    resp = requests.post(TOKEN_URL, data={
        "grant_type": "refresh_token",
        "refresh_token": config.require("dropbox_refresh_token"),
        "client_id": config.require("dropbox_app_key"),
        "client_secret": config.require("dropbox_app_secret"),
    }, timeout=15)
    resp.raise_for_status()
    return resp.json()["access_token"]


def upload_file(data: bytes, remote_path: str):
    """Upload bytes to a Dropbox path (root-relative), overwriting if present."""
    headers = {
        "Authorization": f"Bearer {_access_token()}",
        "Dropbox-API-Arg": json.dumps({
            "path": remote_path,
            "mode": "overwrite",
            "autorename": False,
            "mute": True,
        }),
        "Content-Type": "application/octet-stream",
    }
    resp = requests.post(UPLOAD_URL, headers=headers, data=data, timeout=60)
    resp.raise_for_status()
    log.info("Uploaded to Dropbox: %s", remote_path)
    return resp.json()


def list_names(folder: str) -> list[str]:
    """Names of the entries directly in a Dropbox folder; [] if it does not exist yet."""
    headers = {"Authorization": f"Bearer {_access_token()}"}
    resp = requests.post(LIST_URL, headers=headers, json={"path": folder}, timeout=30)
    # Only "no such folder" means empty (a new year's folder before its first
    # file); every other error must stay an error, never an empty listing.
    if resp.status_code == 409 and resp.json().get("error_summary", "").startswith("path/not_found"):
        return []
    resp.raise_for_status()
    body = resp.json()
    names = [e["name"] for e in body["entries"]]
    while body["has_more"]:
        resp = requests.post(LIST_CONTINUE_URL, headers=headers,
                             json={"cursor": body["cursor"]}, timeout=30)
        resp.raise_for_status()
        body = resp.json()
        names += [e["name"] for e in body["entries"]]
    return names
