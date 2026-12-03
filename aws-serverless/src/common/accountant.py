"""Where things go in the accountant's shared Dropbox - one file, accountant.json.

Read by the Booking.com invoice Lambda and by the laptop's Airbnb invoice robot,
so the folder name is written down once.
"""
import json
from pathlib import Path

_CONFIG = json.loads(Path(__file__).with_name("accountant.json").read_text(encoding="utf-8"))


def received_invoices_folder(year: int) -> str:
    """The "received invoices" (prejeti računi) folder for invoices covering `year`."""
    return _CONFIG["received_invoices_folder"].format(year=year)
