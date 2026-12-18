# Sabarimala Virtual Queue Availability Notifier

A small, defensive Telegram notifier for the **public** Sabarimala virtual-queue availability response. It checks once per run and sends a message when it sees a newly available date (or only dates you explicitly watch).

> **Important:** this project is an availability monitor, not a booking bot. It does not sign in, submit bookings, solve CAPTCHA challenges, replay cookies/tokens, impersonate a browser, or attempt to bypass rate limits or bot protection. If the operator requires an interactive login, OTP, or CAPTCHA, complete that step yourself on the official site/app or request a supported API from the operator.

## What was wrong with the old script

The original `main.py` had several reliability and safety problems:

- It hard-coded the API URL, so the `API_URL` GitHub secret described in the workflow was silently ignored.
- It disabled TLS certificate verification with `verify=False` and hid the resulting warnings.
- It had no connection timeout, response-shape validation, retry policy, or useful handling for 401/403/405/429 responses.
- It sent a Telegram message every run—even when no dates were available—rather than alerting on a change.
- It did not retain the prior result locally, so it could not suppress duplicate alerts.

The replacement fixes these issues without trying to circumvent any access control.

## Security first

- Never put a Sabarimala account password in `.env`, GitHub Secrets for this project, source code, logs, or Telegram.
- The login password previously shared in chat is **not used by this update**. Reset it in the official service because it has been exposed, and enable any account security options the service provides.
- Store only the Telegram bot token and chat ID as secrets. The included `.env.example` contains placeholders only.
- The notifier performs booking **verification and booking manually** in the official website/app after it sends an alert.

## Requirements

- Python 3.9+
- A Telegram bot token and destination chat ID

Install dependencies:

```bash
python -m pip install -r requirements.txt
```

Copy the safe template and fill in only Telegram values:

```bash
cp .env.example .env
```

Required configuration:

```env
TELEGRAM_BOT_TOKEN=your_telegram_bot_token
CHAT_ID=your_telegram_chat_id
```

`BOT_TOKEN` is still accepted for compatibility with the old GitHub Secret name, but `TELEGRAM_BOT_TOKEN` is preferred.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `SLOTS_API_URL` | the legacy public availability endpoint | Replace only with a current **officially supported** endpoint. `API_URL` is also accepted for backward compatibility. |
| `TELEGRAM_BOT_TOKEN` | — | Telegram bot token (legacy `BOT_TOKEN` also works). |
| `CHAT_ID` | — | Telegram chat/channel recipient ID. |
| `WATCH_DATES` | empty | Optional comma-separated dates, for example `2026-12-20,2026-12-21`. Empty alerts on any available date. |
| `STATE_FILE` | `.state/sabarimala-availability.json` | File used to remember the most recent successful result. |
| `NOTIFY_ON_EVERY_RUN` | `false` | Set to `true` only when repeated reminders are wanted. |
| `REQUEST_TIMEOUT_SECONDS` | `20` | Per-request timeout. |
| `DRY_RUN` | `false` | Print a prospective alert without contacting Telegram or writing state. |

Run it once:

```bash
python main.py
```

To confirm the availability parsing and message rendering without contacting Telegram or changing state:

```bash
python main.py --dry-run
```

For durable duplicate suppression, run it from a machine/container with a persistent filesystem, for example with cron:

```cron
*/15 * * * * cd /path/to/sabarimala_vqueue && /usr/bin/python3 main.py >> notifier.log 2>&1
```

A 15-minute interval is intentionally conservative. Do not increase the polling rate to work around a 429 response or an access challenge.

## Telegram behavior

On a successful check the program saves the matching dates in `STATE_FILE`:

- First observation of an open matching date → sends one alert.
- Same date still open on the next run → sends no duplicate alert.
- No matching dates → updates state to empty.
- A date opens again after being observed closed → sends a new alert.

If Telegram delivery fails, state is not updated, so the next successful run can try again.

## GitHub Actions

The included workflow runs every 15 minutes and also supports **Run workflow** from the Actions tab. Configure these repository secrets:

- `BOT_TOKEN` (or change the workflow to use `TELEGRAM_BOT_TOKEN`)
- `CHAT_ID`
- Optional: `API_URL` if the official operator publishes a replacement endpoint

You can create a repository variable named `WATCH_DATES` for an optional comma-separated target list.

GitHub-hosted runners are ephemeral, so a state file does not survive from one scheduled run to the next. That means an open date can notify again on each scheduled run. This is intentional rather than using cookies or an unsupported mutable cache as a pseudo-database. For change-only alerts, use a persistent runner/cron job, or provide a legitimate persistent store under your control.

## Diagnosing failures

The program does not log response bodies, cookies, tokens, passwords, bot tokens, or chat IDs.

| Result | Meaning | Correct next step |
| --- | --- | --- |
| `401` or `403` / `ACCESS RESTRICTED` | The official service requires authorization or an interactive challenge. | Do not scrape/replay browser sessions. Use the official app/site manually or ask the service operator for API access. |
| `405` | The endpoint/method changed. | Confirm a current official endpoint before changing `SLOTS_API_URL` or the client. |
| `429` | The notifier is rate-limited. | Slow the scheduler and wait; do not retry aggressively. |
| Non-JSON response | The endpoint changed or returned an interactive page. | Treat it as a service change and use the official route. |
| Telegram delivery error | The availability check worked but the message was not accepted. | Verify the Telegram bot token, chat ID, and that the bot can post to the target. |

## Tests

The unit tests use mocked HTTP responses; they do not call Sabarimala or Telegram.

```bash
python -m unittest discover -s tests -v
```

## Project layout

```text
main.py                    # Availability client, state handling, Telegram delivery
.env.example               # Safe configuration template
.github/workflows/check_api.yml
tests/test_main.py         # Parsing, protection, state, and duplicate-alert tests
```
