# apartment

Serverless automation for a short-term rental: a booking arrives and the invoice,
the door PIN, the guest registration, the cleaning check and the laundry forecast
all happen without anyone touching them.

Built on AWS SAM — Lambda, DynamoDB, S3, EventBridge and Secrets Manager. It replaced
a always-on Lightsail VM running the same job as cron scripts.

## The guest lifecycle, automated

1. **Booking.** Smoobu POSTs a reservation to a webhook — new, updated, cancelled or
   deleted. It is written to DynamoDB and the downstream work is kicked off async.
2. **Provisioning.** From two days before arrival until the PIN expires: create and
   fiscalize the invoice in Cebelca, archive the PDF to S3, create the Nuki door PIN,
   and push that PIN back into Smoobu so the guest receives it.
3. **Arrival.** The camera is armed for the expected arrival; when the guest's keypad
   entry shows up in the Nuki log the reservation is marked checked in and the camera
   stands down.
4. **Registration.** Guest identity documents come in through CheckinScan, by webhook
   and by a poller as a fallback, and are stored per guest.
5. **Cleaning.** At 14:05 Berlin on a checkout day, if the cleaner's keypad entry is
   not in the Nuki log, the owner and the cleaner get the same email, and the cleaner
   an SMS as well.
6. **Laundry.** A continuous linen inventory simulation forecasts the next pickup,
   both worst case and actual. The owner is emailed when a date changes or on the
   pickup day itself; the laundry service gets an SMS and an email only once a
   pickup is within a week (and is told if a date she has moves away), never at
   night. Recomputed on every booking change, at midnight and at 08:00.
7. **Reporting.** On the first of the month at 00:01 Berlin, the statutory eTurizem
   guest report is filed over mutual TLS.
8. **Bookkeeping.** Booking.com's monthly commission invoice is read from the owner's
   Gmail (IMAP, app password) and dropped into the accountant's shared Dropbox
   "received invoices" folder on the 4th of each month (the 5th-7th retry), once per
   invoice, with an email for each one and a warning on the 7th if the month's
   invoice has not come. Airbnb's VAT invoice has no email and no API, so a robot on
   the owner's laptop (`laptop/`) downloads it from Airbnb's tax documents page in
   its own logged-in Chrome on the same days and files it in the same folder.

## Handlers

| Handler | Trigger | Does |
|---|---|---|
| `smoobu_webhook` | Smoobu POST | Ingests reservations, fans out the rest |
| `provisioning` | async / schedule | Invoice, PDF to S3, Nuki PIN, PIN back to Smoobu |
| `checkin_monitor` | schedule | Arms the camera for arrivals, detects keypad entry |
| `checkinscan_webhook` | CheckinScan POST | Guest registration documents |
| `checkinscan_poll` | schedule | Fallback poller for the same data |
| `cleaning_check` | 14:05 Berlin | Verifies the cleaner arrived, alerts if not |
| `laundry` | booking change, 00:10 + 08:00 Berlin | Forecasts the next linen pickup; tells the laundry service a week ahead |
| `eturizem_monthly` | 1st, 00:01 Berlin | Files the statutory guest report over mTLS |
| `booking_invoice` | 4th-7th, 12:00 Berlin | Booking.com invoice from Gmail to the accountant's Dropbox |

One job runs on the owner's laptop instead of AWS, because Airbnb distrusts logins
from data centres:

| Script | Trigger | Does |
|---|---|---|
| `laptop/airbnb_invoice.py` | Windows Task Scheduler, 4th-7th 12:00 (and at the next start-up if missed) | Airbnb VAT invoice to the accountant's Dropbox |

Set up once: `pip install -r laptop/requirements.txt` into the `apartment` pyenv env,
double-click `laptop/airbnb-login.cmd` and log in to Airbnb, then
`pwsh laptop/install-airbnb-task.ps1 -Apply`.

## Integrations

Smoobu (channel manager) · Nuki (smart lock, PINs and entry log) · Cebelca (fiscalized
invoicing) · eTurizem (Slovenian guest registration, client-certificate authenticated)
· CheckinScan (ID capture) · Dropbox · SMS and email alerting.

Each one is a module under `src/common/`, so the handlers stay about the workflow and
the API quirks stay in one place per vendor.

## Infrastructure

Everything is in `aws-serverless/template.yaml`:

- **Lambda** functions with a shared dependency layer.
- **DynamoDB** — `Reservations`, `Guests`, `Counters`. Reservation state lives in
  flags on the record rather than in memory, so nothing is lost between invocations.
- **S3** for archived invoice PDFs.
- **Secrets Manager** holds the runtime config as one secret; nothing is passed as a
  plaintext environment variable.
- **EventBridge** for the scheduled work, **API Gateway** for the two webhooks —
  neither vendor signs its callbacks, so the endpoints sit behind secret paths.

## Secrets

Credentials never enter this repository. Deploy-time values come from a gitignored
SAM config; runtime values come from Secrets Manager. Two guards make that structural
rather than a habit:

- A **pre-push hook** rejects any ref whose history has ever touched `*.pem` or
  `*.p12`.
- The **publish script** sweeps every tracked file for credential-shaped strings
  before it will push, and refuses on a dirty tree.

Because of that, what you see on GitHub is a single squashed snapshot of the current
tree rather than the commit history — the early history of this project carries mTLS
key material and stays local permanently.

## Deploying

```powershell
cd aws-serverless
sam build && sam deploy
pwsh scripts/upload-secrets.ps1      # runtime config into Secrets Manager
pwsh scripts/show-webhook-urls.ps1   # the URLs to register with each vendor
```
