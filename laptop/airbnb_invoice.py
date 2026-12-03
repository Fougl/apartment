"""Airbnb VAT invoice -> the accountant's Dropbox. Runs on the owner's laptop.

Airbnb mails no invoices and has no API for them, so a real Chrome with its own
profile (logged in to Airbnb once by the owner, --login) opens Account settings >
Taxes > Tax documents > Invoices, picks the month, PDF, Download. Not in AWS:
Airbnb distrusts logins from data centres; the laptop is a device it knows.
Windows Task Scheduler starts it on the 4th-7th of each month, and at the next
start-up when the laptop was off then (install-airbnb-task.ps1).

Each run files every one of the last `months_back` months whose invoice is not
yet in the accountant's "received invoices" folder, as "AIRBNB MM YYYY.pdf"
(the accountant's own naming; it adds a "PRxx " prefix, so "filed" = a file name
holding "AIRBNB MM YYYY"). When all are filed it ends before opening Chrome.

Emails the owner for each upload and on any failure; when Airbnb has logged
the robot out, the email says to run airbnb-login.cmd.

    python airbnb_invoice.py                 # the scheduled run
    python airbnb_invoice.py --login         # log in to Airbnb in the robot's window
    python airbnb_invoice.py --dry-run       # download + check only, saved under the data dir
    python airbnb_invoice.py --month 2026-10 # one given month
"""
import argparse
import calendar
import io
import json
import logging
import os
import subprocess
import sys
import time
import traceback
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
os.environ.setdefault("AWS_DEFAULT_REGION", "eu-central-1")
os.environ.setdefault("CONFIG_SECRET_ARN", "apartment/config")
sys.path.insert(0, str(HERE.parent / "aws-serverless" / "src"))

from paths import data_path  # noqa: E402  (pc_install's shared data-folder module)
from playwright.sync_api import TimeoutError as PlaywrightTimeout  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402
from pypdf import PdfReader  # noqa: E402

from common import accountant, dropbox, email_alert, timeutil  # noqa: E402

log = logging.getLogger("airbnb_invoice")

LOGIN_HELP = (
    "Double-click airbnb-login.cmd in the apartment repo's laptop folder, log in to "
    "Airbnb in the window that opens, then close that window. The robot tries again "
    "on its next run (the 4th-7th), or run it now with: python laptop/airbnb_invoice.py"
)


class LoggedOut(Exception):
    """Airbnb showed its login page instead of the tax documents."""


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point; returns the process exit code."""
    args = _parse_args(argv)
    cfg = _load_config()
    _setup_logging()
    if args.login:
        login(cfg)
        return 0
    months = [args.month] if args.month else months_due(timeutil.today_berlin(), cfg["months_back"])
    try:
        run(cfg, months, args.dry_run)
        return 0
    except LoggedOut:
        log.exception("Airbnb logged the robot out")
        if not args.dry_run:
            email_alert.send("Airbnb invoice robot: please log in to Airbnb again", LOGIN_HELP)
        return 2
    except Exception:
        log.exception("Airbnb invoice robot failed")
        if not args.dry_run:
            email_alert.send("Airbnb invoice robot FAILED",
                             f"{traceback.format_exc()}\nIf Airbnb logged it out: {LOGIN_HELP}")
        return 1


def months_due(today: date, months_back: int) -> list[tuple[int, int]]:
    """The last `months_back` completed months before `today`, oldest first."""
    months, day = [], today
    for _ in range(months_back):
        year, month = timeutil.previous_month(day)
        months.insert(0, (year, month))
        day = date(year, month, 1)
    return months


def file_name(cfg: dict, year: int, month: int) -> str:
    """The name the invoice gets in the accountant's folder."""
    return cfg["file_name"].format(year=year, month=month)


def is_filed(names: list[str], cfg: dict, year: int, month: int) -> bool:
    """True when a file in the folder already holds this month's invoice."""
    tag = Path(file_name(cfg, year, month)).stem.lower()
    return any(tag in name.lower() for name in names)


def run(cfg: dict, months: list[tuple[int, int]], dry_run: bool) -> None:
    """File every month in `months` that the accountant's folder does not have yet."""
    missing = []
    for year, month in months:
        if is_filed(dropbox.list_names(accountant.received_invoices_folder(year)), cfg, year, month):
            log.info("%02d/%d already filed", month, year)
        else:
            missing.append((year, month))
    if not missing:
        log.info("Nothing to do")
        return
    pdfs = download(cfg, missing)
    for (year, month), pdf in pdfs.items():
        check_pdf(pdf, year, month)
        path = f"{accountant.received_invoices_folder(year)}/{file_name(cfg, year, month)}"
        if dry_run:
            saved = data_path(__file__, "dry-run", file_name(cfg, year, month))
            saved.parent.mkdir(parents=True, exist_ok=True)
            saved.write_bytes(pdf)
            log.info("DRY RUN - %d bytes saved to %s, would upload %s", len(pdf), saved, path)
            continue
        dropbox.upload_file(pdf, path)
        email_alert.send(f"Airbnb invoice {month:02d}/{year} is in the accountant's Dropbox",
                         f"The Airbnb VAT invoice for {month:02d}/{year} was put in the "
                         f"accountant's Dropbox:\n{path}\n\nNothing to do.")


def check_pdf(pdf: bytes, year: int, month: int) -> None:
    """Refuse a download that is not an Airbnb invoice: hosts report the export
    sometimes comes out blank. A real one says "Airbnb Service Fee" on page 1."""
    if not pdf.startswith(b"%PDF-"):
        raise ValueError(f"Airbnb's download for {month:02d}/{year} is not a PDF "
                         f"({len(pdf)} bytes, starts {pdf[:8]!r})")
    first_page = PdfReader(io.BytesIO(pdf)).pages[0].extract_text() or ""
    if "service fee" not in first_page.lower():
        raise ValueError(f"Airbnb's PDF for {month:02d}/{year} has no 'Service Fee' on page 1 "
                         f"- blank or not an invoice ({len(first_page)} characters of text)")


def download(cfg: dict, months: list[tuple[int, int]]) -> dict[tuple[int, int], bytes]:
    """Download each month's invoice PDF in the robot's own Chrome window."""
    with sync_playwright() as pw:
        ctx = _launch(pw, cfg, off_screen=True)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            return {(y, m): _download_month(page, cfg, y, m) for y, m in months}
        finally:
            ctx.close()


def login(cfg: dict) -> None:
    """Open the robot's profile on Airbnb's login page and wait until it is closed.

    A plain Chrome, not one Playwright drives: Google refuses "Continue with
    Google" in a browser under automation ("This browser or app may not be
    secure", seen 2026-12-03). The robot later reuses the Airbnb session only.
    """
    print("Log in to Airbnb in the window that opens, then close the window.")
    subprocess.run([os.path.expandvars(cfg["chrome_exe"]), f"--user-data-dir={_profile(cfg)}",
                    "--no-first-run", "--new-window", cfg["login_url"]], check=True)
    log.info("Login window closed")


def _download_month(page, cfg: dict, year: int, month: int) -> bytes:
    page.goto(cfg["tax_documents_url"], wait_until="domcontentloaded")
    bulk = page.get_by_text("Download tax invoices in bulk")
    try:
        bulk.wait_for(timeout=45_000)
    except PlaywrightTimeout:
        if "login" in page.url or "authenticate" in page.url:
            raise LoggedOut(page.url) from None
        raise
    bulk.click()
    dialog = page.get_by_role("dialog", name="Tax invoices")
    dialog.get_by_role("combobox").select_option(label=f"{calendar.month_name[month]} {year}")
    dialog.get_by_text("PDF File").click()
    with page.expect_download(timeout=120_000) as info:
        dialog.get_by_role("button", name="Download").click()
    pdf = Path(info.value.path()).read_bytes()
    log.info("Downloaded %02d/%d: %d bytes (%s)", month, year, len(pdf), info.value.suggested_filename)
    return pdf


def _launch(pw, cfg: dict, off_screen: bool):
    args = [f"--window-position={cfg['window_position']}"] if off_screen else []
    return pw.chromium.launch_persistent_context(
        str(_profile(cfg)), channel="chrome", headless=False, accept_downloads=True, args=args)


def _profile(cfg: dict) -> Path:
    profile = Path(os.path.expandvars(cfg["profile_dir"]))
    profile.mkdir(parents=True, exist_ok=True)
    return profile


def _load_config() -> dict:
    return json.loads(HERE.joinpath("airbnb_invoice.json").read_text(encoding="utf-8"))


def _setup_logging() -> None:
    log_file = data_path(__file__, "airbnb_invoice.log")
    log_file.parent.mkdir(parents=True, exist_ok=True)
    handlers = [logging.FileHandler(log_file, encoding="utf-8")]
    if sys.stderr is not None:  # pythonw (the scheduled run) has no console
        handlers.append(logging.StreamHandler())
    logging.Formatter.converter = time.gmtime
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format="%(asctime)s UTC %(levelname)s %(message)s")


def _parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--login", action="store_true", help="log in to Airbnb in the robot's window")
    mode.add_argument("--month", type=_year_month, help="one month, YYYY-MM")
    parser.add_argument("--dry-run", action="store_true", help="download and check only")
    return parser.parse_args(argv)


def _year_month(text: str) -> tuple[int, int]:
    year, month = (int(p) for p in text.split("-"))
    return year, month


if __name__ == "__main__":
    sys.exit(main())
