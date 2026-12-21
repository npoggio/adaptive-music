# Music taste board

A local, private page that shows how your music taste moves over the day and
over time. It uses **every song you played**, not only the ones you checked in
on; check-ins add a mood layer on top.

## Open it

Double-click `start_taste_board.cmd`, or from the repo folder:

```
python taste/taste.py          # open http://127.0.0.1:8790
python taste/taste.py demo     # try it with a made-up listener
python taste/taste.py status   # what the board can see
```

No pip packages needed. The server listens on 127.0.0.1, so only this computer
can open it. Until real plays exist, the board shows demo data with a banner.
Reload the page to pick up new plays.

## What's on it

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
2. **Spotify Extended Streaming History**: drop the zip (or the
   `Streaming_History_Audio_*.json` files) into `taste/inbox/`, or import it
   with `python pairs.py --history FOLDER`. Both work together.
3. **Check-ins** (`checkins` table, answered only).

Where history and the logger saw the same play (same song, starts within 3
minutes) it counts once. Plays under 30 seconds count as skips and starts,
not as listening time. Colours: the top 7 artists in the range get a colour
(keeping their all-time colour where possible), the rest are grey "Other".
