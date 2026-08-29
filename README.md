# TOTO Notifier

Telegram alerts for [Singapore Pools TOTO](https://www.singaporepools.com.sg/en/product/pages/toto_results.aspx), gated on a jackpot limit you set (default **$3,000,000**).

The important one fires **before the draw**, while you can still buy a ticket:

> 🎰 **Big TOTO jackpot coming up**
> Estimated jackpot: **$8,000,000 est**
> Draw: **Mon, 31 Aug 2026, 6.30pm**
> That's above your $3M limit.

It runs on a schedule — one pass per invocation, then it exits. No always-on process, no database.

## Setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

python setup.py
```

`setup.py` asks for your limit, finds your Telegram chat ID, sends a test message, and installs the scheduler. Get a bot token first from [@BotFather](https://t.me/BotFather) via `/newbot`.

## What you get

| When | Message |
| --- | --- |
| As soon as the next jackpot clears your limit — usually days ahead | **Heads-up.** "Big jackpot coming up, $8M, draw Monday 6.30pm" |
| The morning of that draw | **Reminder.** "Draw is tonight." Turn off with `REMIND_ON_DRAW_DAY=false` |
| After the draw, once prizes are published | **Result**, if it paid at or above your limit — winning numbers and full prize table |

Each is sent once. A draw below your limit passes in silence.

## The schedule

One job, every 30 minutes, running both checks — plus a catch-up run whenever the machine wakes or logs in.

On macOS that's a **launchd agent**, not cron, for one reason: **cron has no catch-up.** If the laptop is shut at 9am, cron skips that run and the pre-draw heads-up is simply lost. launchd runs a missed `StartInterval` job when the machine wakes, and `RunAtLoad` fires it again at login after a boot. So a machine that was off all morning still alerts you the moment it's back — provided the draw hasn't closed yet.

```
~/Library/LaunchAgents/com.toto-notifier.plist
```

```bash
launchctl list | grep com.toto-notifier            # is it loaded?
launchctl kickstart -p gui/$UID/com.toto-notifier  # run it right now
launchctl bootout gui/$UID/com.toto-notifier       # stop it
tail -f notifier.log                               # what it's been doing
```

On Linux, `setup.py` falls back to cron with `*/30 * * * *` plus an `@reboot` entry for the same catch-up effect.

### "Only if the draw isn't over"

A catch-up run is only useful while you can still act on it. Every heads-up is checked against the draw's actual closing time — 6.30pm for regular draws, parsed from the page for special ones:

| Machine wakes | Draw closes | What happens |
| --- | --- | --- |
| Mon 3.00pm | Mon 6.30pm | Heads-up sent — still time to buy |
| Mon 6.25pm | Mon 6.30pm | Heads-up sent — just barely |
| Mon 7.00pm | Mon 6.30pm | **Silent.** Too late to act; the result check covers it instead |

Because one job runs both checks, that same wake-up also picks up any published result you missed.

## Usage

```bash
.venv/bin/python notify.py                # both checks, as the scheduler runs them
.venv/bin/python notify.py --upcoming     # only the pre-draw heads-up
.venv/bin/python notify.py --results      # only the post-draw result
.venv/bin/python notify.py --dry-run      # print messages, send nothing
.venv/bin/python notify.py --force        # ignore the limit and what's been sent
.venv/bin/python notify.py --init         # mark everything current as seen
```

`--force` is the quick way to confirm it still works end to end.

## How it works

Three server-rendered endpoints, no browser automation and no API key:

| Endpoint | Used for |
| --- | --- |
| `toto_next_draw_estimate_en.html` | Next draw date and estimated jackpot |
| `toto_result_draw_list_en.html` | Which draws exist, and whether prizes are final |
| `toto_results.aspx?sppl=<token>` | Winning numbers and prize breakdown |

The `sppl` token is just base64 of `DrawNumber=<n>`.

A result is only considered once its `winningSharesUploaded` flag is set, so you never get a half-published prize table. The figure compared against your limit is the Group 1 prize; if Group 1 rolls over with nobody winning it, the result check falls back to the best group actually won.

## State

One file, `state.txt`, in plain `key=value` lines:

```
alerted_for=2026-08-31
last_draw=4212
reminded_for=2026-08-31
```

This is the only thing that survives between runs, and it exists so a repeating schedule doesn't repeat itself. Written via an atomic rename, so an interrupted run can't leave it half-written. Read or reset it with an editor; delete it to start over.

On its first run the result check records the current draw **without** notifying, so installing this doesn't ambush you with something already days old.

## Configuration

`.env`, written by `setup.py`:

| Variable | Default | Meaning |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | — | **Required.** From @BotFather |
| `TELEGRAM_CHAT_ID` | — | **Required.** `setup.py` finds it |
| `MIN_PAYOUT` | `3000000` | Alert at or above this. Accepts `3m`, `$3,000,000`, `500k` |
| `REMIND_ON_DRAW_DAY` | `true` | Second nudge on the morning of the draw |
| `STATE_FILE` | `state.txt` | Where the "already told you" record lives |

Change your limit by editing `MIN_PAYOUT` — the next run picks it up, nothing to restart.

## Tests

```bash
pytest                    # includes a live smoke test against Singapore Pools
pytest -m "not live"      # offline only
```

## Layout

```
notify.py       the scheduled script - one pass, then exits
setup.py        interactive first-time setup
scraper.py      fetching and parsing Singapore Pools
formatting.py   amount parsing and message building
test_toto.py    tests
```

## Caveats

**The machine still has to turn on eventually.** launchd catches up on wake and at login, but nothing runs while the Mac is fully off. If it stays shut past 6.30pm on a draw day, the heads-up is skipped by design — you'll get the result afterwards instead. For alerts that never depend on your laptop's lid, run this on a VPS or Raspberry Pi.

**macOS may need permission.** If the agent silently does nothing, grant Full Disk Access to your terminal in System Settings → Privacy & Security. The same restriction applies to `crontab`, which can hang waiting on a permission dialog.

**The jackpot figure is an estimate.** Singapore Pools publishes it as "est", and the final Group 1 prize depends on how much is actually staked, so the number you're alerted on can differ from what pays out.

**No official API.** This reads the same public pages a browser does. If the markup changes, the parsers in `scraper.py` are where you'd adjust — `pytest -m live` will tell you when that day comes.
