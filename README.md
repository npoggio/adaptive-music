# adaptive-music

Personal research prototype: music that adapts to how I feel. See `CLAUDE.md` for the plan.
Currently in Phase 1: collecting data.

## Setup (once)

```
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env      # then fill in your Spotify app's client ID and secret
python check_auth.py        # opens the browser once to sign in to Spotify
```

## Daily use

| What | Command |
|---|---|
| Run logger + phone check-ins in the background at every logon | `powershell -ExecutionPolicy Bypass -File autostart.ps1` |
| Same, but with the PC popup instead of the phone | `powershell -ExecutionPolicy Bypass -File autostart.ps1 -Popup` |
| Phone check-in right now / test notification | `python phone_checkin.py --now` / `--test` |
| Stop / remove the background tasks | `powershell -ExecutionPolicy Bypass -File autostart.ps1 -Uninstall` |
| PC popup check-in right now | `python checkin.py --now` |
| No check-ins for 3 hours | `python checkin.py --pause 3` (or the popup's "Pause 3h") |
| Rebuild events and see today's summary | `python events.py` |
| Evening review right now (normally 21:30) | `python phone_checkin.py --review` |
| Song pairs ("after X you play Y") | `python pairs.py` |
| Use Spotify's downloaded history (extended or account data) | put its zip in `taste\inbox\`, then `python history.py` to check |

## Raspberry Pi (always on) + phone check-ins

The Pi runs `logger.py` and `phone_checkin.py` as systemd services, so logging
works with the PC off and check-ins arrive as iPhone/Apple Watch notifications
through the free ntfy app.

- First time / code update, from the PC: `powershell -ExecutionPolicy Bypass -File pi\copy_to_pi.ps1 -PiHost user@raspberrypi.local`, then on the Pi `bash pi/setup.sh`.
- Status on the Pi: `systemctl status adaptive-music-logger adaptive-music-checkin`
- Logs on the Pi: `tail -f data/logger.log data/phone_checkin.log`
- A check-in right now: `.venv/bin/python phone_checkin.py --now`

Tap a check-in notification to open a one-screen page (`docs/checkin.html`,
served by `phone_checkin.py` on port 8770, so the phone must be on the same
Wi-Fi) with all nine GEMS feelings, mood, energy and words.
Or hold it (or use the Apple Watch) for three quick buttons, one per GEMS
factor: Sublime, Vital, Uneasy. Ignore it and it times out after 20 minutes.

Optional iPhone Shortcut to pause: action "Get contents of URL", URL
`https://ntfy.sh/<your topic>-reply`, method POST, request body (File/Text)
`pause 3`. Make similar ones with `resume` or `now`.

## Apple Watch heart rate (no Mac needed)

The iPhone app **Health Auto Export** (Premium) sends heart data as JSON
straight to the laptop over home Wi-Fi (REST API automation), or via iCloud
Drive + iCloud for Windows. `heart_import.py` adds it to `data/listening.db`
(`health_samples` table, `heart_rate` view). Re-importing is safe: duplicates
are skipped. Raw Wi-Fi uploads are also kept in `data/health_inbox/`.

| What | Command |
|---|---|
| Receive uploads + check the iCloud folder in the background at logon (prints the URL for the app) | `powershell -ExecutionPolicy Bypass -File heart_autostart.ps1` (`-Uninstall` to remove) |
| Show the URL for the app again | `python heart_import.py --url` |
| Import new files from the iCloud folder now + today's summary | `python heart_import.py` |
| Import the Health app's "Export All Health Data" zip (history) | `python heart_import.py C:\path\to\export.zip` |

Wi-Fi route: port 8771 (`HEALTH_PORT`), token `HEALTH_TOKEN` in `.env` (made by
`heart_autostart.ps1`), and a firewall rule for port 8771 (the script adds it
when run as admin, otherwise prints the command). iCloud folder:
`%USERPROFILE%\iCloudDrive\Health Auto Export` unless `HEALTH_EXPORT_DIR` is set.

## Place and activity (iPhone Shortcuts, no GPS stored)

iPhone Shortcuts automations send one-line events (`arrive home`, `leave gym`,
`start drive`, `stop bike`, `cell <hash>`) to the ntfy topic `<NTFY_TOPIC>-ctx`.
`context.py --watch` picks them up once a minute (ntfy keeps them 12 hours, so
this works away from home) and stores them in `context_events`. The "Where am I"
Shortcut sends only a salted hash of your position rounded to ~100 m, so the
data says "new / occasional / familiar place", never where. Check-ins are
skipped while driving, biking or running.

| What | Command |
|---|---|
| Collect events in the background at logon | `powershell -ExecutionPolicy Bypass -File context_autostart.ps1` (`-Uninstall` to remove) |
| Send the Shortcut URL + salt to the phone (copy them from the ntfy app) | `python context.py --setup` |
| Current place/activity + last events | `python context.py` |
| Fake an event to test | `python context.py --test "start bike"` |

## Wanted moods and song tags

Check-ins ask, optionally, "How do you want to feel?". You can also tag at any
moment, also away from home, by opening a URL from an iPhone Shortcut (so Siri
works too): `https://ntfy.sh/<NTFY_TOPIC>-reply/publish?message=` plus

- `song+unstoppable`: the song playing now makes me feel that
- `want+wallow`: that's how I want to feel now

Moods: `unstoppable`, `wallow`, `calm`, `uplifted` (and `same` for `want`).
Tags are stored in `checkins` (`source='tag'`). If the laptop was asleep, the
song is looked up afterwards in Spotify's recently played list (last 50 songs);
if that isn't conclusive the tag is kept without a song.

| What | Command |
|---|---|
| Send ready-made Shortcut URLs to the phone (ntfy app) | `python wanted.py --setup` |
| Show the latest tags | `python wanted.py` |
| Guess which other songs will boost you (needs 3+ tagged songs) | `python boost.py` (`--mood wallow` etc.) |

## Files

- `logger.py` polls Spotify every 5 s and stores raw snapshots (`snapshots` table).
- `events.py` derives song start/end, skip, replay, seek, pause/resume, volume and device changes (`events` table, rebuilt each run).
- `checkin.py` PC popup check-ins while music plays and you're at the PC (`checkins` table).
- `phone_checkin.py` the same check-ins as phone notifications, used on the Pi.
- `wanted.py` wanted moods and on-demand song tags (`wanted` and `song_gives` in `checkins`).
- `boost.py` ranks untagged songs by how much they resemble the tagged ones, by counting your own listening.
- `context.py` place/activity events from iPhone Shortcuts (`context_events` table); `context_at()` gives the context at any moment.
- `docs/checkin.html` the phone check-in page, served by `phone_checkin.py`.
  Windows needs inbound port 8770 allowed once (admin PowerShell):
  `New-NetFirewallRule -DisplayName "Adaptive Music check-in" -Direction Inbound -Protocol TCP -LocalPort 8770 -Action Allow -Profile Private`
- `pairs.py` finds songs that tend to follow each other (your logs plus Spotify's history).
- `history.py` reads the history you download from Spotify, for `pairs.py`, `boost.py` and the taste board.
- `pi/` Pi setup (`setup.sh`) and the copy script (`copy_to_pi.ps1`).
- `heart_import.py` imports Apple Watch heart rate, resting HR and HRV (`health_samples` table). `heart_autostart.ps1` runs it at logon.
- `common.py` shared helpers. `check_auth.py` sign-in test.

All data lives in `data/listening.db` (SQLite, git-ignored). All timestamps are UTC.
