"""Increment 1: prove we can sign in to Spotify and read what's playing.

Run: python check_auth.py
The first run opens a browser to sign in; the token is then cached in .cache.
"""
from dotenv import load_dotenv
import spotipy
from spotipy.oauth2 import SpotifyOAuth

# Copies the SPOTIPY_* values from .env into environment variables.
# SpotifyOAuth reads them from there automatically.
load_dotenv()

SCOPES = [
    "user-read-playback-state",
    "user-read-currently-playing",
    "user-read-recently-played",
    "user-modify-playback-state",
]

sp = spotipy.Spotify(auth_manager=SpotifyOAuth(scope=" ".join(SCOPES)))

# current_playback() returns None when nothing is playing on any device.
playback = sp.current_playback()
if playback is None or playback.get("item") is None:
    print("Signed in, but nothing is playing. Start a song and run again.")
else:
    track = playback["item"]
    artists = ", ".join(a["name"] for a in track["artists"])
    device = playback["device"]
    print(f"Track:    {track['name']} by {artists} ({track['id']})")
    print(f"Progress: {playback['progress_ms'] / 1000:.0f}s of {track['duration_ms'] / 1000:.0f}s")
    print(f"Playing:  {playback['is_playing']}")
    print(f"Device:   {device['name']} ({device['type']}), volume {device['volume_percent']}%")
    print(f"Shuffle:  {playback['shuffle_state']}, repeat: {playback['repeat_state']}")
