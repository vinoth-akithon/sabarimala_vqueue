import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import main


class FakeResponse:
    def __init__(self, status_code=200, payload=None, json_error=False):
        self.status_code = status_code
        self._payload = payload
        self._json_error = json_error

    @property
    def ok(self):
        return 200 <= self.status_code < 400

    def json(self):
        if self._json_error:
            raise ValueError("not JSON")
        return self._payload


class FakeSession:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def post(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.response


class ExtractDatesTests(unittest.TestCase):
    def test_extracts_strings_and_object_dates_from_a_nested_response(self):
        payload = {
            "data": {
                "availableDatesList": [
                    "2026-12-20",
                    {"darshanDate": "2026-12-21"},
                    {"date": "2026-12-20"},
                    {"unrelated": "ignored"},
                ]
            }
        }

        self.assertEqual(
            main.extract_available_dates(payload), ["2026-12-20", "2026-12-21"]
        )

    def test_missing_date_list_is_reported_as_a_response_change(self):
        with self.assertRaises(main.AvailabilityResponseError):
            main.extract_available_dates({"success": True})

    def test_null_date_list_is_treated_as_no_availability(self):
        self.assertEqual(main.extract_available_dates({"availableDatesList": None}), [])

    def test_403_is_not_treated_as_an_authentication_problem_to_bypass(self):
        settings = make_settings(Path("unused.json"))
        with self.assertRaises(main.AccessRestrictedError):
            main.fetch_available_dates(settings, FakeSession(FakeResponse(status_code=403)))


class StateAndNotificationTests(unittest.TestCase):
    def test_notifies_once_for_a_new_date_and_remembers_the_result(self):
        with tempfile.TemporaryDirectory() as directory:
            state_file = Path(directory) / "state.json"
            settings = make_settings(state_file)

            with patch.object(
                main, "fetch_available_dates", return_value=["2026-12-20"]
            ), patch.object(main, "send_telegram_message") as send:
                self.assertEqual(main.run(settings), 0)
                self.assertEqual(main.run(settings), 0)

            send.assert_called_once()
            self.assertEqual(
                json.loads(state_file.read_text(encoding="utf-8"))["available_dates"],
                ["2026-12-20"],
            )

    def test_a_date_alerts_again_after_it_was_observed_as_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            state_file = Path(directory) / "state.json"
            settings = make_settings(state_file)

            with patch.object(main, "send_telegram_message") as send, patch.object(
                main,
                "fetch_available_dates",
                side_effect=[["2026-12-20"], [], ["2026-12-20"]],
            ):
                main.run(settings)
                main.run(settings)
                main.run(settings)

            self.assertEqual(send.call_count, 2)

    def test_watch_dates_filters_an_available_calendar(self):
        self.assertEqual(
            main.select_dates(
                ["2026-12-20", "2026-12-21"], {"2026-12-21", "2026-12-22"}
            ),
            {"2026-12-21"},
        )


def make_settings(state_file):
    return main.Settings(
        api_url="https://example.invalid/availability",
        bot_token="test-token",
        chat_id="test-chat",
        request_timeout_seconds=5,
        watch_dates=set(),
        state_file=state_file,
        notify_on_every_run=False,
        dry_run=False,
    )


if __name__ == "__main__":
    unittest.main()
