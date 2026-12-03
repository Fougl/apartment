"""Nuki Web API helpers - door auths (PINs), logs, and the CM toggle.

Smartlock ids come from env vars (NUKI_DOOR_SMARTLOCK_ID, NUKI_CM_SMARTLOCK_ID).
"""
import logging
import os
import time

import requests

from . import config

log = logging.getLogger()

BASE = "https://api.nuki.io"
DOOR_ID = os.environ.get("NUKI_DOOR_SMARTLOCK_ID", "")
CM_ID = os.environ.get("NUKI_CM_SMARTLOCK_ID", "")

# Keypad code auth type used in the original script.
KEYPAD_TYPE = 13

# Opener lock actions (Nuki Web API SmartlockAction, device type 2).
CM_ACTIVATE = 6
CM_DEACTIVATE = 7

# Smartlock.State.mode for an Opener: 2 = door (default), 3 = continuous.
MODE_CONTINUOUS = 3

# Smartlock.serverState: 0 = ok, 1 = unregistered, 2/3 = auth invalid, 4 = offline.
SERVER_STATE_OK = 0


def list_auths():
    resp = requests.get(
        f"{BASE}/smartlock/{DOOR_ID}/auth", headers=config.nuki_header(), timeout=30
    )
    if not resp.ok:
        log.error("Nuki auth list returned %s", resp.status_code)
        return None
    return resp.json()


def create_pin(name, allowed_from_iso, allowed_until_iso, pin):
    payload = {
        "name": name,
        "allowedFromDate": allowed_from_iso,
        "allowedUntilDate": allowed_until_iso,
        "allowedWeekDays": 127,
        "allowedFromTime": 0,
        "allowedUntilTime": 0,
        "accountUserId": 0,
        "remoteAllowed": True,
        "smartActionsEnabled": True,
        "type": KEYPAD_TYPE,
        "code": pin,
    }
    resp = requests.put(
        f"{BASE}/smartlock/{DOOR_ID}/auth",
        headers=config.nuki_header_json(),
        json=payload,
        timeout=30,
    )
    if resp.status_code != 204:
        log.error("Nuki PIN create failed for %s: %s %s", name, resp.status_code, resp.text[:200])
        return False
    return True


def sync(smartlock_id=None):
    """Force Nuki Web to sync pending changes down to a device (default: door).

    Auths created via the Web API sit server-side ("only in Nuki Web") until
    the next device sync, which can lag for days - and pending codes have
    been observed getting dropped entirely instead of delivered.

    Also used the other way round, on the Opener: it refreshes the cloud's
    copy of the device state, so a read-back of state.mode reflects the
    hardware rather than a stale cached value.
    """
    smartlock_id = smartlock_id or DOOR_ID
    resp = requests.post(
        f"{BASE}/smartlock/{smartlock_id}/sync", headers=config.nuki_header(), timeout=30
    )
    if resp.status_code != 204:
        log.warning("Nuki device sync failed for %s: HTTP %s", smartlock_id, resp.status_code)
        return False
    return True


def delete_auth(auth_id):
    resp = requests.delete(
        f"{BASE}/smartlock/{DOOR_ID}/auth/{auth_id}",
        headers=config.nuki_header(),
        timeout=30,
    )
    return resp.ok


def get_logs(from_date_iso_z, limit=50):
    params = {"fromDate": from_date_iso_z, "limit": limit}
    resp = requests.get(
        f"{BASE}/smartlock/{DOOR_ID}/log",
        headers=config.nuki_header(),
        params=params,
        timeout=30,
    )
    if not resp.ok:
        log.warning("Nuki log fetch failed: %s", resp.status_code)
        return None
    return resp.json()


def cm_action(action, option=0):
    """Fire a raw Opener action. action 6 = activate CM, 7 = deactivate CM.

    A 204 here means Nuki's CLOUD accepted the command - NOT that the Opener
    ever carried it out. Prefer set_cm(), which verifies. See its docstring.
    """
    payload = {"action": action, "option": option}
    resp = requests.post(
        f"{BASE}/smartlock/{CM_ID}/action",
        headers=config.nuki_header_json(),
        json=payload,
        timeout=30,
    )
    if resp.status_code != 204:
        log.warning("Nuki CM action %s failed: HTTP %s", action, resp.status_code)
        return False
    return True


def get_state(smartlock_id):
    """Return (state dict, serverState) for a smartlock, or (None, None)."""
    resp = requests.get(
        f"{BASE}/smartlock/{smartlock_id}", headers=config.nuki_header(), timeout=30
    )
    if not resp.ok:
        log.warning("Nuki smartlock %s fetch failed: HTTP %s", smartlock_id, resp.status_code)
        return None, None
    data = resp.json()
    return data.get("state") or {}, data.get("serverState")


def cm_is_active():
    """Is the Opener currently in continuous mode?

    Returns True/False when the state is known and trustworthy, or None when
    it is not - an API error, or the Opener being offline, in which case the
    cloud's cached mode says nothing about the hardware. Callers must treat
    None as "unknown, assert the mode again", never as False.
    """
    state, server_state = get_state(CM_ID)
    if state is None:
        return None
    if server_state != SERVER_STATE_OK:
        log.warning("Opener serverState=%s (4=offline) - CM state not trustworthy",
                    server_state)
        return None
    mode = state.get("mode")
    if mode is None:
        return None
    return mode == MODE_CONTINUOUS


def set_cm(active, attempts=3, settle_seconds=3):
    """Put the Opener into (or out of) continuous mode and CONFIRM it stuck.

    POST /smartlock/{id}/action answers 204 as soon as Nuki's cloud accepts
    the command; the relay down to the device is asynchronous and unreported,
    so a 204 is not evidence that anything happened. Observed live on
    2026-08-01: the activate returned 204 at 10:00 Berlin, yet both of that
    guest's doorbell rings (11:18 and 13:03) recorded activeCm=false in the
    Opener's own log and he stayed locked out of the building until the mode
    was switched on by hand in the app ~4.5h later.

    So: issue the action, force a device sync, read state.mode back, and retry
    if it did not actually change. Returns True only once the Opener is
    confirmed in the requested mode.
    """
    want = bool(active)
    action = CM_ACTIVATE if want else CM_DEACTIVATE
    for attempt in range(1, attempts + 1):
        if attempt > 1:
            time.sleep(settle_seconds)
        if not cm_action(action):
            continue
        sync(CM_ID)
        time.sleep(settle_seconds)
        observed = cm_is_active()
        if observed is not None and observed == want:
            return True
        log.warning("CM %s not confirmed (attempt %d/%d, observed %s)",
                    "activate" if want else "deactivate", attempt, attempts, observed)
    return False
