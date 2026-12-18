"""Monitor the public Sabarimala virtual-queue availability response.

This program intentionally uses only the documented/public availability endpoint.  It
never logs in, solves a CAPTCHA, reuses browser cookies, or tries to evade an access
control.  If the service starts requiring an interactive login or CAPTCHA, a person
must complete that process on the official site instead of automating around it.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence, Set
from zoneinfo import ZoneInfo

import dotenv
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

DEFAULT_API_URL = "https://sabarimalaonline.org/api/eDarshan/darshansummary/100001"
DEFAULT_STATE_FILE = ".state/sabarimala-availability.json"
RETRYABLE_STATUS_CODES = (429, 500, 502, 503, 504)
DATE_KEYS = ("date", "darshanDate", "dateOfVisit", "bookingDate", "dateString")

LOG = logging.getLogger("sabarimala_notifier")


class NotifierError(RuntimeError):
    """Base class for errors that can be presented without exposing secrets."""


class ConfigurationError(NotifierError):
    """The local configuration is incomplete or invalid."""


class AvailabilityResponseError(NotifierError):
    """The availability endpoint did not return the expected JSON shape."""


class AccessRestrictedError(NotifierError):
    """The official service denied automated access or requires an interactive step."""


class ServiceRequestError(NotifierError):
    """The remote service could not be contacted successfully."""


class TelegramDeliveryError(NotifierError):
    """Telegram rejected or did not receive an alert."""


@dataclass(frozen=True)
class Settings:
    """Runtime configuration loaded from environment variables."""

    api_url: str
    bot_token: Optional[str]
    chat_id: Optional[str]
    request_timeout_seconds: float
    watch_dates: Set[str]
    state_file: Path
    notify_on_every_run: bool
    dry_run: bool


def parse_bool(value: Optional[str], *, default: bool) -> bool:
    """Parse an environment boolean and fail clearly for typoed values."""

    if value is None or not value.strip():
        return default

    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ConfigurationError(
        "Expected a boolean value (true/false) but received an invalid setting."
    )


def parse_watch_dates(value: Optional[str]) -> Set[str]:
    """Return a normalized set from a comma-separated ISO-date list."""

    if not value:
        return set()
    return {part.strip() for part in value.split(",") if part.strip()}


def load_settings(*, dry_run: bool = False) -> Settings:
    """Load settings without ever printing sensitive values."""

    dotenv.load_dotenv()

    timeout_text = os.getenv("REQUEST_TIMEOUT_SECONDS", "20")
    try:
        timeout = float(timeout_text)
    except ValueError as exc:
        raise ConfigurationError("REQUEST_TIMEOUT_SECONDS must be a number.") from exc
    if timeout <= 0:
        raise ConfigurationError("REQUEST_TIMEOUT_SECONDS must be greater than zero.")

    # TELEGRAM_BOT_TOKEN is the preferred name. BOT_TOKEN remains supported so
    # existing GitHub Secrets continue to work after this update.
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("BOT_TOKEN")
    api_url = os.getenv("SLOTS_API_URL") or os.getenv("API_URL") or DEFAULT_API_URL

    return Settings(
        api_url=api_url.strip(),
        bot_token=bot_token.strip() if bot_token else None,
        chat_id=os.getenv("CHAT_ID", "").strip() or None,
        request_timeout_seconds=timeout,
        watch_dates=parse_watch_dates(os.getenv("WATCH_DATES")),
        state_file=Path(os.getenv("STATE_FILE", DEFAULT_STATE_FILE)),
        notify_on_every_run=parse_bool(
            os.getenv("NOTIFY_ON_EVERY_RUN"), default=False
        ),
        dry_run=dry_run or parse_bool(os.getenv("DRY_RUN"), default=False),
    )


def build_http_session() -> requests.Session:
    """Create a conservative HTTP client for transient network failures.

    The retry policy is deliberately limited.  In particular, 401/403 responses are
    never retried because retrying cannot complete an interactive login or CAPTCHA.
    """

    retry = Retry(
        total=2,
        connect=2,
        read=2,
        status=2,
        backoff_factor=1,
        status_forcelist=RETRYABLE_STATUS_CODES,
        allowed_methods=frozenset({"POST"}),
        raise_on_status=False,
        respect_retry_after_header=True,
    )
    session = requests.Session()
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.headers.update(
        {
            "Accept": "application/json",
            "Content-Type": "application/json",
            # Use an honest identifier rather than pretending to be a browser.
            "User-Agent": "SabarimalaAvailabilityNotifier/2.0",
        }
    )
    return session


def _find_date_list(payload: Any) -> Optional[Any]:
    """Find the date-list field in known response envelopes."""

    if isinstance(payload, list):
        return payload
    if not isinstance(payload, Mapping):
        return None

    if "availableDatesList" in payload:
        # Older responses used null to mean that no dates were available.
        value = payload["availableDatesList"]
        return [] if value is None else value

    for wrapper_key in ("data", "result", "response"):
        wrapped = payload.get(wrapper_key)
        if isinstance(wrapped, Mapping) and "availableDatesList" in wrapped:
            value = wrapped["availableDatesList"]
            return [] if value is None else value
        if isinstance(wrapped, list):
            return wrapped
    return None


def extract_available_dates(payload: Any) -> list[str]:
    """Extract and normalize dates from the public endpoint's JSON response."""

    raw_dates = _find_date_list(payload)
    if raw_dates is None:
        raise AvailabilityResponseError(
            "The response did not contain an availableDatesList field. "
            "The official API response may have changed."
        )
    if not isinstance(raw_dates, list):
        raise AvailabilityResponseError("availableDatesList was not a JSON list.")

    dates: Set[str] = set()
    for item in raw_dates:
        if isinstance(item, str):
            candidate = item
        elif isinstance(item, Mapping):
            candidate = next(
                (
                    item[key]
                    for key in DATE_KEYS
                    if key in item and isinstance(item[key], (str, int, float))
                ),
                None,
            )
        else:
            candidate = None

        if candidate is None:
            LOG.warning("Skipping an availability entry without a recognizable date.")
            continue

        date_text = str(candidate).strip()
        if date_text:
            dates.add(date_text)

    return sorted(dates)


def fetch_available_dates(
    settings: Settings, session: Optional[requests.Session] = None
) -> list[str]:
    """Fetch availability once and turn predictable service responses into guidance."""

    client = session or build_http_session()
    try:
        response = client.post(
            settings.api_url,
            json={},
            timeout=settings.request_timeout_seconds,
        )
    except requests.RequestException as exc:
        raise ServiceRequestError(
            "Could not reach the availability service. Check the API URL and network "
            "connection, then try again."
        ) from exc

    if response.status_code in {401, 403}:
        raise AccessRestrictedError(
            "The official service returned {code}. It now requires authorized or "
            "interactive access; this notifier will not bypass login, CAPTCHA, cookies, "
            "or bot protection. Use the official site/app manually or ask the service "
            "operator for a supported availability API."
            .format(code=response.status_code)
        )
    if response.status_code == 405:
        raise AvailabilityResponseError(
            "The availability endpoint returned 405 Method Not Allowed. Verify SLOTS_API_URL "
            "against the current official service before changing the request method."
        )
    if response.status_code == 429:
        raise ServiceRequestError(
            "The availability service rate-limited this notifier (429). Reduce the schedule "
            "frequency and wait before trying again."
        )
    if not response.ok:
        raise ServiceRequestError(
            "The availability service returned HTTP {code}. No response body was logged "
            "because it can contain transient tokens."
            .format(code=response.status_code)
        )

    try:
        payload = response.json()
    except ValueError as exc:
        raise AvailabilityResponseError(
            "The availability service returned non-JSON content. It may have changed or "
            "shown an interactive challenge."
        ) from exc
    return extract_available_dates(payload)


def load_previous_dates(state_file: Path) -> Optional[Set[str]]:
    """Load the last successful result, or None when no local state exists yet."""

    if not state_file.exists():
        return None
    try:
        payload = json.loads(state_file.read_text(encoding="utf-8"))
        dates = payload["available_dates"]
        if not isinstance(dates, list) or not all(isinstance(item, str) for item in dates):
            raise ValueError("available_dates is not a list of strings")
        return set(dates)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        LOG.warning("Ignoring unreadable state file %s: %s", state_file, exc)
        return None


def save_dates(state_file: Path, dates: Iterable[str]) -> None:
    """Atomically save state only after a successful check/delivery."""

    state_file.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "available_dates": sorted(set(dates)),
        "checked_at": datetime.now(tz=ZoneInfo("Asia/Kolkata")).isoformat(),
    }
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=state_file.parent, delete=False
    ) as temp_file:
        json.dump(payload, temp_file, indent=2, sort_keys=True)
        temp_file.write("\n")
        temporary_path = Path(temp_file.name)
    temporary_path.replace(state_file)


def select_dates(available_dates: Iterable[str], watch_dates: Set[str]) -> Set[str]:
    """Apply the optional target-date filter."""

    available = set(available_dates)
    return available & watch_dates if watch_dates else available


def build_message(dates: Sequence[str]) -> str:
    """Build a plain-text Telegram alert for a human to act on manually."""

    checked_at = datetime.now(tz=ZoneInfo("Asia/Kolkata")).strftime(
        "%Y-%m-%d %I:%M %p IST"
    )
    date_lines = "\n".join("• {date}".format(date=date) for date in sorted(dates))
    return (
        "Sabarimala virtual queue availability\n\n"
        "New matching date(s):\n{dates}\n\n"
        "Checked: {checked_at}\n"
        "Please open the official booking site/app yourself to verify and book."
    ).format(dates=date_lines, checked_at=checked_at)


def send_telegram_message(
    settings: Settings, message: str, session: Optional[requests.Session] = None
) -> None:
    """Send one alert and treat Telegram API failures as delivery failures."""

    if not settings.bot_token or not settings.chat_id:
        raise ConfigurationError(
            "TELEGRAM_BOT_TOKEN (or legacy BOT_TOKEN) and CHAT_ID are required to send alerts."
        )

    # Do not reuse the availability client's POST retry policy here: a network
    # timeout after Telegram accepted a message could otherwise create duplicates.
    client = session or requests.Session()
    endpoint = "https://api.telegram.org/bot{token}/sendMessage".format(
        token=settings.bot_token
    )
    try:
        response = client.post(
            endpoint,
            json={"chat_id": settings.chat_id, "text": message},
            timeout=settings.request_timeout_seconds,
        )
    except requests.RequestException as exc:
        raise TelegramDeliveryError("Could not reach Telegram to deliver the alert.") from exc

    if not response.ok:
        raise TelegramDeliveryError(
            "Telegram returned HTTP {code}; the alert was not marked as delivered."
            .format(code=response.status_code)
        )

    try:
        telegram_payload = response.json()
    except ValueError as exc:
        raise TelegramDeliveryError("Telegram returned an invalid JSON response.") from exc
    if not telegram_payload.get("ok", False):
        raise TelegramDeliveryError("Telegram rejected the alert; check the bot/chat settings.")


def run(settings: Settings) -> int:
    """Check once, alert only for newly observed matching dates, and persist state."""

    available_dates = fetch_available_dates(settings)
    matching_dates = select_dates(available_dates, settings.watch_dates)
    previous_dates = load_previous_dates(settings.state_file)
    new_dates = matching_dates if previous_dates is None else matching_dates - previous_dates

    if matching_dates and (new_dates or settings.notify_on_every_run):
        dates_to_alert = sorted(matching_dates if settings.notify_on_every_run else new_dates)
        message = build_message(dates_to_alert)
        if settings.dry_run:
            print("DRY RUN: Telegram alert would be sent:\n\n{message}".format(message=message))
        else:
            send_telegram_message(settings, message)
            print("Sent an alert for: {dates}".format(dates=", ".join(dates_to_alert)))
    elif matching_dates:
        print("Matching dates unchanged; no duplicate Telegram alert sent.")
    elif settings.watch_dates:
        print("None of the watched dates are currently available.")
    else:
        print("No available dates were returned by the official endpoint.")

    # A dry run should have no external or local side effects.
    if not settings.dry_run:
        save_dates(settings.state_file, matching_dates)
    return 0


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Monitor the public Sabarimala virtual-queue availability endpoint."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and print a prospective notification without contacting Telegram or saving state.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(), format="%(message)s")
    try:
        args = parse_args(argv)
        return run(load_settings(dry_run=args.dry_run))
    except AccessRestrictedError as exc:
        LOG.error("ACCESS RESTRICTED: %s", exc)
        return 2
    except NotifierError as exc:
        LOG.error("NOTIFIER ERROR: %s", exc)
        return 1
    except Exception:  # pragma: no cover - preserves a traceback for unexpected bugs
        LOG.exception("Unexpected notifier failure")
        return 1


if __name__ == "__main__":
    sys.exit(main())
