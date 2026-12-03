# Apartment automation — serverless (AWS SAM)

Serverless port of `smoobu_data_new.py` and `checkinscan_data.py`. The two
infinite polling loops become event-driven Lambdas:

* **Smoobu webhooks** create/update/cancel reservations in real time.
* **EventBridge schedules** drive the time-based jobs (Nuki PINs, Cebelca
  invoices, check-in detection, cleaning check, eTurizem reporting).
* **DynamoDB** replaces the in-memory `future_bookings` dicts and the SQLite
  `guest.db`.
* **Secrets Manager** holds every API token (no more hardcoding).
* **S3** archives invoice PDFs (replaces the rclone→Dropbox upload).
* Cleaning alerts go out over **WhatsApp via CallMeBot** (replaces SMSFactor).

---

## What runs where

| Function | Trigger | Replaces |
|---|---|---|
| `apartment-smoobu-webhook` | `POST /smoobu/{secret}` | `get_bookings()` (reservation CRUD) |
| `apartment-provisioning` | Smoobu webhook (async) + hourly | `create_nuki_pin()`, `upload_to_cebelca()`, `insert_pin_to_smoobu()`, PIN cleanup |
| `apartment-checkin-monitor` | every 5 min, 08–22 Berlin | `populate_checkin_queue()`, `update_checkins_from_nuki_logs()` |
| `apartment-cleaning-check` | 14:05 Berlin daily | `check_cleaning()` |
| `apartment-checkinscan-poll` | every 10 min | all of `checkinscan_data.py` |
| `apartment-checkinscan-webhook` | `POST /checkinscan/{secret}` | optional immediate trigger of the poll |

Tables: `apartment-reservations` (state), `apartment-guests` (eTurizem
de-dup), `apartment-counters` (eTurizem `zst` sequence).

---

## Prerequisites (one time)

1. **AWS CLI** — already installed (`aws --version`). Configure credentials:
   ```powershell
   aws configure
   ```
2. **AWS SAM CLI**:
   ```powershell
   pip install aws-sam-cli
   sam --version
   ```
3. **No Docker needed.** One dependency (`lxml`, via `zeep`) is a compiled C
   library that must match Lambda's Linux. Rather than compile it, we just
   download the prebuilt Linux wheel with `scripts/build-layer.ps1` (see Deploy
   step 1 below).

---

## Deploy

From this folder (`aws-serverless/`):

```powershell
# 1. download the Linux dependencies into the layer (once, no Docker)
./scripts/build-layer.ps1

# 2. build + deploy
sam build
sam deploy --guided
```

`--guided` asks for the stack name (accept `apartment-automation`), region
(default `eu-central-1` = Frankfurt), and each parameter below. Answers are
saved to `samconfig.toml` for next time.

> ⚠️ `--guided` writes your token values into `samconfig.toml` in plaintext.
> That file is **not** in `.gitignore` by default content — do not push it to a
> public repo. (`.aws-sam/` and `*.pem` already are ignored.)

### Parameters you'll be asked for

| Parameter | Where to get it |
|---|---|
| `SmoobuApiKey` | Smoobu → Settings → For developers |
| `CheckinscanDeveloperUuid` / `CheckinscanApiKey` | CheckinScan API credentials |
| `NukiToken` | Nuki Web → API → token (paste **without** `Bearer `) |
| `CebelcaToken` | Cebelca API token |
| `EturizemUsername` / `EturizemPassword` | AJPES eTurizem login |
| `EturizemZstStart` | last used `zst` + 1 (old code started at 53) |
| `NukiDoorSmartlockId` / `NukiCmSmartlockId` | defaults match your current script |
| `CallmebotRecipients` | leave blank for now (set in step 2 below) |

After deploy, note the **Outputs** (`SmoobuWebhookBaseUrl`, `ConfigSecretArn`,
`InvoiceBucketName`).

---

## Post-deploy: 3 things to finish

### 1. Upload the eTurizem cert + key (and CallMeBot recipients)

The mTLS client cert/key are too big for CloudFormation parameters, so they go
into the secret afterwards. From `aws-serverless/`:

```powershell
./scripts/upload-secrets.ps1 `
    -CertPath ..\cert.pem `
    -KeyPath  ..\key.pem `
    -CallmebotRecipients "+38640000001:APIKEY1,+38640000002:APIKEY2"
```

(Your `cert.pem` / `key.pem` are in the parent `apartment/` folder.)

### 2. Activate CallMeBot for each phone

On each recipient's phone:
1. Save CallMeBot's WhatsApp number (currently **+34 644 51 95 23** — confirm on
   callmebot.com if it has changed) as a contact.
2. Send it: `I allow callmebot to send me messages`
3. It replies with that number's **API key**.

Put the `phone:apikey` pairs into `-CallmebotRecipients` in step 1 (re-run the
script if you do this after the first upload).

### 3. Register the Smoobu webhook

Print your webhook URLs:

```powershell
./scripts/show-webhook-urls.ps1
```

Paste the **Smoobu** URL into Smoobu → Settings → For developers → Webhooks.
The CheckinScan URL is optional (the poller runs every 10 min regardless).

---

## Turn off the old scripts

Once you've confirmed a real booking flows through (see below), stop the old
`smoobu_data_new.py` / `checkinscan_data.py` loops so they don't double-process.

## Verify it works

1. In Smoobu, create a test reservation (or edit one) → CloudWatch logs for
   `apartment-smoobu-webhook` should show the upsert, and
   `apartment-reservations` in DynamoDB should get the row.
2. For a reservation arriving within 2 days, `apartment-provisioning` should
   create the Nuki PIN, the Cebelca invoice (PDF in the S3 bucket), and the
   Smoobu `nukiPin` placeholder.
3. Tail logs live:
   ```powershell
   sam logs --stack-name apartment-automation --name ProvisioningFn --tail
   ```

---

## Cost

At one apartment's volume this sits almost entirely in the AWS free tier —
expect well under **$1/month** (DynamoDB on-demand, a few thousand Lambda
invocations, tiny S3 + Secrets Manager). Secrets Manager is the main fixed
cost (~$0.40/secret/month).

## Updating code later

```powershell
sam build && sam deploy
```

## Tear down

```powershell
sam delete --stack-name apartment-automation
```

**Note:** this deletes the DynamoDB tables too. Reservation state rebuilds
itself from Smoobu on the next sync, but the eTurizem de-dup table and the
`zst` counter would reset — if you tear down and redeploy, set
`EturizemZstStart` to your real next value to avoid sequence collisions.

---

## Caveats / things to know

* **Nuki has no webhooks** — check-in detection is necessarily a 5-minute poll
  (`apartment-checkin-monitor`), same logic as before.
* **CheckinScan webhook support is unconfirmed.** The scheduled poller is the
  reliable path; the webhook endpoint just triggers it early if CheckinScan
  ends up supporting webhooks.
* The Cebelca, Nuki, eTurizem and CallMeBot logic is ported **faithfully** from
  your scripts, but it talks to live third-party APIs that can't be tested here.
  Watch CloudWatch logs on the first real booking and adjust if a response shape
  differs.
* Times use EventBridge Scheduler with `Europe/Berlin`, so DST is handled for
  you — no manual UTC math.
