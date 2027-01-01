
#!/usr/bin/env python3

import os
import re
import json
import time
import smtplib
import ssl
import urllib.request
import urllib.parse
from pathlib import Path
from html.parser import HTMLParser
from email.message import EmailMessage

# ==================================================
# CEnT-S WATCH 2.0
# ==================================================

CALENDAR_URL = (
    "https://testcisia.it/calendario.php"
    "?tolc=cents&l=gb&lingua=inglese"
)

STATE_FILE = Path("cents_state.json")

RETRIES = 3
TIMEOUT = 30

NTFY_TOPIC = os.getenv("NTFY_TOPIC", "").strip()

SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USERNAME = os.getenv("SMTP_USERNAME", "").strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
EMAIL_FROM = os.getenv("ALERT_EMAIL_FROM", "").strip()
EMAIL_TO = os.getenv("ALERT_EMAIL_TO", "").strip()

GITHUB_SUMMARY = os.getenv("GITHUB_STEP_SUMMARY", "")


# ==================================================
# HTML TABLE PARSER
# ==================================================

class TableParser(HTMLParser):

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables = []
        self.rows = []
        self.row = []
        self.cell = None

    def handle_starttag(self, tag, attrs):

        tag = tag.lower()

        if tag == "tr":
            self.row = []

        elif tag in ("td", "th"):
            self.cell = []

        elif tag == "br" and self.cell is not None:
            self.cell.append(" ")

    def handle_data(self, data):

        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):

        tag = tag.lower()

        if tag in ("td", "th") and self.cell is not None:

            value = " ".join(self.cell)
            value = re.sub(r"\s+", " ", value).strip()

            self.row.append(value)
            self.cell = None

        elif tag == "tr":

            if self.row:
                self.rows.append(self.row)

            self.row = []

        elif tag == "table":

            if self.rows:
                self.tables.append(self.rows)

            self.rows = []


# ==================================================
# HTTP REQUEST WITH RETRIES
# ==================================================

def http_request(url, data=None, headers=None):

    last_error = None

    for attempt in range(RETRIES):

        try:

            request = urllib.request.Request(
                url,
                data=data,
                headers=headers or {
                    "User-Agent": "Mozilla/5.0 CEnT-S-Watch/2.0"
                }
            )

            with urllib.request.urlopen(
                request, timeout=TIMEOUT
            ) as response:

                return response.read()

        except Exception as error:

            last_error = error

            print(
                f"HTTP attempt {attempt + 1}/{RETRIES} failed: "
                f"{error}"
            )

            if attempt < RETRIES - 1:
                time.sleep(2 ** attempt)

    raise RuntimeError(f"HTTP request failed: {last_error}")


# ==================================================
# CALENDAR FETCH
# ==================================================

def normalize(value):

    return re.sub(
        r"\s+",
        " ",
        value.strip().upper()
    )


def fetch_slots():

    print("Fetching CISIA calendar...")

    raw = http_request(CALENDAR_URL)

    page = raw.decode("utf-8", errors="replace")

    if len(page) < 500:
        raise RuntimeError("Unexpectedly short calendar response")

    parser = TableParser()
    parser.feed(page)
    parser.close()

    required = {
        "FORMAT",
        "UNIVERSITY",
        "CITY",
        "STATE",
        "DATE"
    }

    selected_rows = None
    header_map = None

    for table in parser.tables:

        for index, row in enumerate(table):

            headers = [normalize(x) for x in row]

            if required.issubset(set(headers)):

                selected_rows = table[index + 1:]

                header_map = {
                    name: headers.index(name)
                    for name in required
                }

                break

        if selected_rows is not None:
            break

    if selected_rows is None:
        raise RuntimeError(
            "CISIA calendar headers were not found. "
            "Check whether the website structure changed."
        )

    slots = {}

    for row in selected_rows:

        if len(row) <= max(header_map.values()):
            continue

        values = {
            name: row[index].strip()
            for name, index in header_map.items()
        }

        test_format = normalize(values["FORMAT"])

        # Only monitor CEnT entries.
        if not test_format.startswith("CENT"):
            continue

        state = normalize(values["STATE"])

        # Only the explicit AVAILABLE state counts.
        # NOT LONGER AVAILABLE and NOT BOOKABLE
        # must never be treated as available.
        available = state == "AVAILABLE"

        identity = [
            values["FORMAT"],
            values["UNIVERSITY"],
            values.get("CITY", ""),
            values["DATE"]
        ]

        key = "|".join(
            normalize(x) for x in identity
        )

        if key in slots:
            raise RuntimeError(
                f"Duplicate calendar entry: {key}"
            )

        slots[key] = {
            "label": (
                f"{values['FORMAT']} | "
                f"{values['UNIVERSITY']} | "
                f"{values['CITY']} | "
                f"{values['DATE']}"
            ),
            "state": state,
            "open": available
        }

    if not slots:
        raise RuntimeError(
            "No CEnT entries found. "
            "Refusing to report a successful check."
        )

    print(f"CEnT entries found: {len(slots)}")

    for slot in slots.values():
        print(
            f"{slot['label']} -> {slot['state']}"
        )

    return slots


# ==================================================
# STATE MANAGEMENT
# ==================================================

def load_state():

    if not STATE_FILE.exists():
        return {}

    try:

        data = json.loads(
            STATE_FILE.read_text(encoding="utf-8")
        )

        if data == {}:
            return {}

        if (
            isinstance(data, dict)
            and data.get("schema_version") == 2
            and isinstance(data.get("slots"), dict)
        ):
            return data["slots"]

        print(
            "Old state format detected. "
            "Creating a fresh version-2 state."
        )

        return {}

    except Exception as error:

        raise RuntimeError(
            f"Unable to read state safely: {error}"
        )


def save_state(slots):

    data = {
        "schema_version": 2,
        "slots": slots
    }

    temporary = STATE_FILE.with_suffix(".tmp")

    temporary.write_text(
        json.dumps(
            data,
            indent=2,
            ensure_ascii=False
        ),
        encoding="utf-8"
    )

    temporary.replace(STATE_FILE)


# ==================================================
# NOTIFICATION RETRY
# ==================================================

def retry_delivery(operation):

    last_error = None

    for attempt in range(RETRIES):

        try:

            operation()
            return True

        except Exception as error:

            last_error = error

            print(
                f"Delivery attempt {attempt + 1}/{RETRIES} "
                f"failed: {error}"
            )

            if attempt < RETRIES - 1:
                time.sleep(2 ** attempt)

    print(f"Delivery permanently failed: {last_error}")

    return False


# ==================================================
# NTFY NOTIFICATION
# ==================================================

def send_ntfy(title, message):

    if not NTFY_TOPIC:
        raise RuntimeError("NTFY_TOPIC is missing")

    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", NTFY_TOPIC):
        raise RuntimeError("Invalid NTFY_TOPIC format")

    url = "https://ntfy.sh/" + urllib.parse.quote(
        NTFY_TOPIC, safe=""
    )

    http_request(
        url,
        data=message.encode("utf-8"),
        headers={
            "User-Agent": "CEnT-S-Watch/2.0",
            "Title": title,
            "Priority": "urgent",
            "Tags": "bell,rotating_light",
            "Click": CALENDAR_URL
        }
    )

    print("ntfy delivery successful")


# ==================================================
# EMAIL NOTIFICATION
# ==================================================

def send_email(title, message):

    required = [
        SMTP_HOST,
        SMTP_USERNAME,
        SMTP_PASSWORD,
        EMAIL_FROM,
        EMAIL_TO
    ]

    if not all(required):
        raise RuntimeError("Email secrets are incomplete")

    email = EmailMessage()

    email["Subject"] = title
    email["From"] = EMAIL_FROM
    email["To"] = EMAIL_TO

    email.set_content(
        message + "\n\nCISIA calendar:\n" + CALENDAR_URL
    )

    context = ssl.create_default_context()

    if SMTP_PORT == 465:

        with smtplib.SMTP_SSL(
            SMTP_HOST,
            SMTP_PORT,
            timeout=TIMEOUT,
            context=context
        ) as server:

            server.login(SMTP_USERNAME, SMTP_PASSWORD)
            server.send_message(email)

    else:

        with smtplib.SMTP(
            SMTP_HOST,
            SMTP_PORT,
            timeout=TIMEOUT
        ) as server:

            server.ehlo()
            server.starttls(context=context)
            server.ehlo()

            server.login(SMTP_USERNAME, SMTP_PASSWORD)
            server.send_message(email)

    print("Email delivery successful")


# ==================================================
# GITHUB ACTIONS SUMMARY
# ==================================================

def send_github(title, message):

    summary = (
        f"## {title}\n\n"
        f"{message}\n\n"
        f"[Open CISIA calendar]({CALENDAR_URL})\n\n"
        "---\n"
    )

    if not GITHUB_SUMMARY:
        raise RuntimeError(
            "GitHub Actions summary is unavailable"
        )

    with open(
        GITHUB_SUMMARY,
        "a",
        encoding="utf-8"
    ) as file:

        file.write(summary)

    print("GitHub summary updated")


# ==================================================
# MAIN WATCHER
# ==================================================
def run_notification_test():

    print("Starting notification channel tests...")

    title = "CEnT-S Watch 2.0 - TEST"
    message = (
        "This is a TEST notification.\n\n"
        "Your CEnT-S Watch notification system "
        "is being tested.\n\n"
        "This is NOT a real slot opening."
    )

    channels = {
        "ntfy": lambda: send_ntfy(title, message),
        "email": lambda: send_email(title, message),
        "github": lambda: send_github(title, message)
    }

    failures = []

    for name, operation in channels.items():

        print(f"Testing {name}...")

        if retry_delivery(operation):
            print(f"{name}: TEST SUCCESS")
        else:
            print(f"{name}: TEST FAILED")
            failures.append(name)

    if failures:
        raise RuntimeError(
            "Notification tests failed: "
            + ", ".join(failures)
        )

    print("ALL THREE NOTIFICATION TESTS PASSED!")
def main():

    if os.getenv("TEST_NOTIFICATIONS", "").lower() == "true":
        run_notification_test()
        return

    print("=" * 45)
    print("CEnT-S WATCH 2.0")
    print("=" * 45)

    old_slots = load_state()

    current_slots = fetch_slots()

    # Detect newly opened or reopened entries.
    for key, current in current_slots.items():

        previous = old_slots.get(key, {})

        was_open = previous.get("open", False)

        if current["open"] and not was_open:

            print("NEW SLOT DETECTED:", current["label"])

            current["notified"] = {
                "ntfy": False,
                "email": False,
                "github": False
            }

        elif current["open"]:

            current["notified"] = previous.get(
                "notified",
                {
                    "ntfy": False,
                    "email": False,
                    "github": False
                }
            )

        else:

            current["notified"] = previous.get(
                "notified",
                {
                    "ntfy": False,
                    "email": False,
                    "github": False
                }
            )

    # Preserve entries temporarily missing from the page.
    for key, previous in old_slots.items():

        if key not in current_slots:

            current_slots[key] = previous

    # Persist detection before delivery.
    save_state(current_slots)

    failures = []

    # Deliver every newly opened slot through all channels.
    for key, slot in current_slots.items():

        if not slot.get("open", False):
            continue

        notified = slot["notified"]

        title = "CEnT-S SLOT AVAILABLE!"

        message = (
            "A new or reopened CEnT-S slot was detected.\n\n"
            f"Details: {slot['label']}\n"
            f"State: {slot['state']}\n\n"
            "Please verify availability on the official CISIA "
            "calendar before booking."
        )

        channels = {
            "ntfy": lambda: send_ntfy(title, message),
            "email": lambda: send_email(title, message),
            "github": lambda: send_github(title, message)
        }

        for channel, operation in channels.items():

            if notified.get(channel, False):
                continue

            success = retry_delivery(operation)

            if success:
                notified[channel] = True
            else:
                failures.append(
                    f"{slot['label']} - {channel}"
                )

            # Save delivery status after every channel.
            save_state(current_slots)

    open_count = sum(
        1 for slot in current_slots.values()
        if slot.get("open", False)
    )

    print("=" * 45)
    print(f"Calendar entries: {len(current_slots)}")
    print(f"Currently available: {open_count}")
    print(f"Delivery failures: {len(failures)}")
    print("=" * 45)

    if failures:

        for failure in failures:
            print("PENDING:", failure)

        raise RuntimeError(
            "Some notification deliveries failed. "
            "They remain pending for the next run."
        )

    print("CEnT-S check completed successfully.")


if __name__ == "__main__":

    main()
