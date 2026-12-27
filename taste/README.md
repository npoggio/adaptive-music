# Music taste board

A local, private page that shows how your music taste moves over the day and
over time. It uses **every song you played**, not only the ones you checked in
on; check-ins add a mood layer on top.

## Open it

Double-click `start_taste_board.cmd`, or from the repo folder:

```
python taste/taste.py          # open http://127.0.0.1:8790 (charts: /stats)
python taste/taste.py demo     # try it with a made-up listener
python taste/taste.py status   # what the board can see
python taste/taste.py covers   # download covers now (also happens by itself)
```

**On the Raspberry Pi (open it from your phone):** from the laptop run
`powershell -ExecutionPolicy Bypass -File pi\taste_to_pi.ps1 -PiHost npoggio02@nicos-pi.local`.
It copies the board to the Pi, starts it as the `adaptive-music-taste` service
(port 8790, open to your home Wi-Fi) and prints a link with a secret `?key=`.
Open that link once on your phone; after that the key is remembered. Without the
key the board answers "forbidden", so others on the same Wi-Fi can't see it.
On the Pi the board reads the live database, so "Now" shows what is playing.
Run `bash pi/taste_service.sh` on the Pi to see the link again.

No pip packages needed. The server listens on 127.0.0.1, so only this computer
can open it. Until real plays exist, the board shows demo data with a banner.
Reload the page to pick up new plays.

## The animated view (opens first)

A full-screen show of your own covers, floating and flying between seven
scenes. It plays by itself, or click a scene name at the bottom (arrow keys
work too, space pauses). Point at any cover for its numbers, or click it to
open the song in Spotify.

| Scene | What you see |
|---|---|
| Universe | Your most-played songs as one swirling cloud. Bigger cover = more listening. |
| Your day | A 24-hour time-lapse with a moving sun and sky. At each hour the songs that belong to that hour float up, and the caption names your morning / afternoon / evening / night artist. |
| Through time | Month by month (or week by week), your top songs fly in and the older ones drift away behind them. |
| Obsessions | Your five most intense songs, one at a time, pulsing: how many plays in how few weeks, and whether it faded. |
| Artists | Your top artists as orbiting planets. |
| Feelings | Check-in feelings as glowing words with the songs that gave them. |
| Now | What's playing now (or last), with the songs before it trailing off. |

Covers come from Spotify's public oEmbed links (no sign-in), are downloaded
in the background the first time, and are kept in `taste/data/covers/`
(git-ignored). Until a cover is downloaded, and in demo mode, a made-up cover
is drawn instead. `python taste/taste.py covers` downloads them up front.
History-only artists have no Spotify ID, so they show their top song's cover.

**Play along** (top right, real data only): plays a ~30-second preview of the
song each scene is about right in the page, blending (crossfading) from one song
into the next, at most one new song every 12 seconds. Tap a cover while it's on
to hear that one; Pause also pauses the music. Previews come from Apple's free
iTunes Search API, looked up by the board's server (`previews.py`) and cached in
`taste/data/previews/`. Matching is strict (same artist, same title once extras
like "(feat. ...)" are removed): no match means it stays quiet, never a wrong
song. Spotify and your phone are not touched, so nothing lands in the logger.

(An earlier version played songs on Spotify itself. Those plays are in the
`board_playback` table, and `events.py` and the board leave them out.)

The charts are still there: **Charts** button, or http://127.0.0.1:8790/stats.

## What's on the charts page

| Panel | What it shows |
|---|---|
| Listening clock | Every play as an arc on a spiral: one ring per day (newest outside), clock position = time of day, colour = artist. Click an artist to spotlight it. |
| Your day, hour by hour | Which artists fill each hour, plus your "signatures": the artist and song you play far more in the morning, afternoon, evening or night than the rest of the day. |
| Taste river | Listening time per artist over time (day, week or month bins depending on the range). |
| Obsessions | Your 10 most intense songs as ridges: when each took over and how fast it faded. |
| Weekly rhythm | Weekday × hour heatmap of listening time, or of skip rate. |
| Mood clock | Check-ins by time of day and energy, coloured by GEMS factor (Sublime, Vital, Uneasy). A ring = "this song has a memory". |
| Songs during workouts | Heart rate around every song that started during a workout, compared with the workout's own drift, so exercise effort isn't read as the song's effect. A timeline per workout, the average response to a new song, and a per-song table (point at a song to see its own curve). Computed by `workout_songs.py` in the repo folder, which explains the method. |
| Exploring vs. comfort | Share of listening time on songs you heard for the first time. |

The range buttons (30 days, 90 days, 1 year, all time) apply to everything.
Times are shown in your computer's time zone; the data stays in UTC.

## Where the data comes from

Everything is read only; the board never writes to `data/listening.db`.

1. **Logger** (`snapshots` table): plays are derived in memory with the same
   logic as `events.py`.
2. **Spotify's downloaded history**: drop the zip into `taste/inbox/`. The
   extended history and the smaller "Account data" package both work, also
   together. The account data covers one year, has no skip information (plays
   under 30 seconds are shown as skips) and lacks song IDs, so songs that are not
   in your logs, playlists or library have no Spotify link or cover.
3. **Check-ins** (`checkins` table, answered only).

Where history and the logger saw the same play (same song, starts within 3
minutes) it counts once. Plays under 30 seconds count as skips and starts,
not as listening time. Colours: the top 7 artists in the range get a colour
(keeping their all-time colour where possible), the rest are grey "Other".
