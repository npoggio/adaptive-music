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

## Raspberry Pi (always on) + phone check-ins

The Pi runs `logger.py` and `phone_checkin.py` as systemd services, so logging
works with the PC off and check-ins arrive as iPhone/Apple Watch notifications
through the free ntfy app.

- First time / code update, from the PC: `powershell -ExecutionPolicy Bypass -File pi\copy_to_pi.ps1 -PiHost user@raspberrypi.local`, then on the Pi `bash pi/setup.sh`.
- Status on the Pi: `systemctl status adaptive-music-logger adaptive-music-checkin`
- Logs on the Pi: `tail -f data/logger.log data/phone_checkin.log`
- A check-in right now: `.venv/bin/python phone_checkin.py --now`

Tap a check-in notification to open a one-screen page (`docs/checkin.html`,
served by GitHub Pages) with all nine GEMS feelings, mood, energy and words.
Or hold it (or use the Apple Watch) for three quick buttons, one per GEMS
factor: Sublime, Vital, Uneasy. Ignore it and it times out after 20 minutes.

Optional iPhone Shortcut to pause: action "Get contents of URL", URL
`https://ntfy.sh/<your topic>-reply`, method POST, request body (File/Text)
`pause 3`. Make similar ones with `resume` or `now`.

## Files

- `logger.py` polls Spotify every 5 s and stores raw snapshots (`snapshots` table).
- `events.py` derives song start/end, skip, replay, seek, pause/resume, volume and device changes (`events` table, rebuilt each run).
- `checkin.py` PC popup check-ins while music plays and you're at the PC (`checkins` table).
- `phone_checkin.py` the same check-ins as phone notifications, used on the Pi.
- `docs/checkin.html` the phone check-in page (GitHub Pages: Settings > Pages > main, /docs).
- `pi/` Pi setup (`setup.sh`) and the copy script (`copy_to_pi.ps1`).
- `common.py` shared helpers. `check_auth.py` sign-in test.

All data lives in `data/listening.db` (SQLite, git-ignored). All timestamps are UTC.
