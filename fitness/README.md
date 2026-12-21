# Fitness board

A private, local dashboard for Apple Watch workouts: workouts over time,
types, durations, heart rate zones and a map of routes. It is separate from
the music project: own folder, own database (`fitness/data/fitness.db`), no
shared code. It only *reads* `data/health_inbox/` and the `heart_rate` view
in `data/listening.db`.

## Open it

Double-click `start_fitness_board.cmd`, or:

```
python fitness/fitness.py          # import new files, open http://127.0.0.1:8780
python fitness/fitness.py demo     # try it with made-up data
python fitness/fitness.py status   # what has been imported
python fitness/fitness.py import path\to\export.zip
```

No pip packages needed (Python standard library only; Leaflet for the map is
in `vendor/`). The server listens on 127.0.0.1, so only this computer can
open it. Until real workouts exist, the board shows demo data with a banner.

## Getting data in

1. **Full history (free, one-off):** iPhone Health app > your picture >
   Export All Health Data. Copy `export.zip` into `fitness/inbox/` and press
   "Check for new data". Reads every workout, all-day heart rate (for zones)
   and the GPS routes in `workout-routes/*.gpx`. Your birth date, if set,
   gives the default max heart rate (220 minus age).
2. **Ongoing (Health Auto Export, paid tier):** add a second REST API
   automation with Data Type *Workouts*, *Include Route Data* on, JSON
   format, same URL as the heart rate one (`python heart_import.py --url`).
   Uploads land in `data/health_inbox/` and are picked up from there.
3. Single `.gpx` or Health Auto Export `.json` files can also go in
   `fitness/inbox/`. A GPX track is attached to the workout it overlaps in
   time, or becomes its own workout.

Re-importing is safe. The same workout from two sources (same start minute)
is merged into one row.

## Privacy

Routes are stored as raw GPS in `fitness/data/`, which git ignores (so is
`fitness/inbox/`). The map draws routes on a blank background. The "Street
map" checkbox loads tiles from OpenStreetMap, which then sees the area you
are viewing; it is off by default.

## Notes

- The Health Auto Export workout JSON format follows the app's usual
  v2 shape and tolerates older field names, but has not been checked against
  a real upload yet. If a real file imports 0 workouts, look at it and adjust
  `read_auto_export()`.
- Heart rate zones use % of max heart rate (Z1 under 60%, Z2 60-70, Z3 70-80,
  Z4 80-90, Z5 90+). Change max HR on the board; it is remembered.
