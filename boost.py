"""Find songs that will probably boost you too, starting from the few you tagged.

  python boost.py                 songs like the ones tagged "unstoppable"
  python boost.py --mood wallow   the same for another mood
  python boost.py --limit 30

Spotify doesn't give new apps tempo or energy, and its data may not be used to
train models. So this is plain counting on your own listening and answers:

  nearby    you play it within 3 songs of a tagged song, in the same session
  playlist  you play it from the same playlist or album as a tagged song
  artist    it is by the artist of a tagged song
  check-in  you answered "power" or "joyful activation" for it ("sadness" for
            wallow, "peacefulness" for peaceful, "joyful activation" for uplifted)

Each clue gives 0 to 1 times its weight below. Resemblance to songs you tagged
with a different mood counts against it. Songs you usually skip drop down, and
songs you already tagged are left out. The result is a list of guesses to test,
not labels: nothing is stored.
"""
import argparse
from collections import Counter, defaultdict

from checkin import ensure_schema
from common import connect_db
from pairs import SESSION_GAP, plays_from_events, plays_from_history
from wanted import MOODS

WEIGHTS = {"nearby": 3, "playlist": 2, "artist": 2, "check-in": 3}
WINDOW = 3              # songs before/after that count as "nearby"
MIN_TAGGED = 3          # fewer tagged songs than this is too little to go on
MIN_PLAYS = 2           # don't suggest songs you've hardly played
FEELINGS = {"unstoppable": {"power", "joyful activation"}, "wallow": {"sadness"},
            "peaceful": {"peacefulness"}, "uplifted": {"joyful activation"}}


def load_plays(conn):
    """All plays, oldest first. Same rule as pairs.py: history only up to the first log."""
    plays = plays_from_events(conn)
    cutoff = min((p["start"] for p in plays), default=None)
    history = [h for h in plays_from_history(conn) if cutoff is None or h["start"] < cutoff]
    return sorted(history + plays, key=lambda p: p["start"])


def count_neighbours(plays):
    """track -> Counter of the tracks played within WINDOW songs of it."""
    near = defaultdict(Counter)
    for i, a in enumerate(plays):
        last = a
        for b in plays[i + 1:i + 1 + WINDOW]:
            if b["start"] - max(last["end"], last["start"]) > SESSION_GAP:
                break
            if a["track_id"] != b["track_id"]:
                near[a["track_id"]][b["track_id"]] += 1
                near[b["track_id"]][a["track_id"]] += 1
            last = b
    return near


def artist_names(text):
    return {a.strip().lower() for a in (text or "").split(", ") if a.strip()}


def rank(plays, contexts, tags, feelings, mood):
    """Rank untagged songs by how much they resemble the songs tagged `mood`.

    contexts: track -> set of playlists/albums it was played from
    tags:     track -> mood you gave it
    feelings: track -> list of check-in emotions
    """
    info, n_plays, skips = {}, Counter(), Counter()
    for p in plays:
        t = p["track_id"]
        info[t] = (p["name"], p["artists"])
        n_plays[t] += 1
        skips[t] += 0 < p["ms"] < 30_000
    near = count_neighbours(plays)

    def resemblance(track, group):
        if not group:
            return {"nearby": 0, "playlist": 0, "artist": 0}
        total = sum(near[track].values())
        mine = artist_names(info[track][1])
        return {
            # Share of its neighbours that are tagged songs; a third is already a lot.
            "nearby": min(1, 3 * sum(near[track][g] for g in group) / total) if total else 0,
            "playlist": float(any(contexts.get(track, set()) & contexts.get(g, set())
                                  for g in group)),
            "artist": float(any(mine & artist_names(info[g][1]) for g in group if g in info)),
        }

    same = {t for t, m in tags.items() if m == mood}
    other = {t for t, m in tags.items() if m != mood}
    result = []
    for t in info:
        if not t or t in tags or n_plays[t] < MIN_PLAYS:
            continue
        clues, against = resemblance(t, same), resemblance(t, other)
        answers = feelings.get(t, [])
        clues["check-in"] = (sum(e in FEELINGS[mood] for e in answers) / len(answers)
                             if answers else 0)
        score = sum(WEIGHTS[k] * (v - against.get(k, 0)) for k, v in clues.items())
        score *= 1 - skips[t] / n_plays[t]
        if score > 0:
            result.append({"track_id": t, "name": info[t][0], "artists": info[t][1],
                           "score": score, "plays": n_plays[t],
                           "why": [k for k, v in clues.items() if v > 0]})
    result.sort(key=lambda r: (r["score"], r["plays"]), reverse=True)
    return result


def load_tags(conn):
    """track -> mood. If you tagged a song twice, the latest tag wins."""
    return {r["track_id"]: r["song_gives"] for r in conn.execute(
        "SELECT track_id, song_gives FROM checkins WHERE song_gives IS NOT NULL"
        " AND track_id IS NOT NULL ORDER BY prompted_at_utc")}


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mood", choices=[m for m in MOODS if m != "same"], default="unstoppable")
    parser.add_argument("--limit", type=int, default=15)
    args = parser.parse_args()
    conn = connect_db()
    ensure_schema(conn)
    tags = load_tags(conn)
    tagged = sum(m == args.mood for m in tags.values())
    if tagged < MIN_TAGGED:
        print(f"{tagged} song(s) tagged '{args.mood}' so far. Tag at least {MIN_TAGGED} first.")
        return
    contexts, feelings = defaultdict(set), defaultdict(list)
    for r in conn.execute("SELECT DISTINCT track_id, context_uri FROM snapshots"
                          " WHERE track_id IS NOT NULL AND context_uri IS NOT NULL"):
        contexts[r["track_id"]].add(r["context_uri"])
    for r in conn.execute("SELECT track_id, emotion FROM checkins"
                          " WHERE track_id IS NOT NULL AND emotion IS NOT NULL"):
        feelings[r["track_id"]].append(r["emotion"])
    found = rank(load_plays(conn), contexts, tags, feelings, args.mood)[:args.limit]
    if not found:
        print("Nothing resembles your tagged songs yet. More listening will help.")
        return
    print(f"Probably '{args.mood}' too, judging by {tagged} tagged songs:\n")
    for r in found:
        song = f"{r['name']} - {r['artists']}"[:55]
        print(f"  {r['score']:4.1f}  {song:<55} {r['plays']:>4} plays  {', '.join(r['why'])}")


if __name__ == "__main__":
    main()
