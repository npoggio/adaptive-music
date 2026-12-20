# Adaptive Music Project

Personal research prototype: music that adapts to the listener's real, complex emotional state and can gently steer mood (e.g. uplift, nostalgia), using songs the listener already loves. Everything is personalised per user, since the same song affects people (and the same person at different times) differently.

**Current phase: Phase 1, data collection.** No modelling yet. Build simple, reliable loggers and let them run for ~3 weeks.

## Working agreement for Claude Code

- I want to understand and own this code. Explain design choices briefly, keep things simple, and let me write parts myself when I ask.
- Prefer small, working increments over big scaffolding.
- Python, SQLite for storage, timestamps in UTC everywhere so all data sources can be aligned later.
- Never commit secrets. Spotify client ID/secret go in a `.env` file that is git-ignored.

## Phase 1 tasks

1. **Spotify listening logger** (start here)
   - Spotify Web API via `spotipy`, OAuth with scopes: `user-read-playback-state`, `user-read-currently-playing`, `user-read-recently-played`, `user-modify-playback-state`.
   - Redirect URI on loopback, e.g. `http://127.0.0.1:8888/callback`.
   - Poll the currently playing track every few seconds. Log per event: track ID, artist, title, timestamps, progress, device, volume, shuffle/repeat state.
   - Derive events: song start, song end, skip (ended well before its duration), replay, volume change, pause/resume.
   - Store in SQLite. Should run in the background and recover from network errors and expired tokens.
2. **Quick check-ins (experience sampling)**
   - About 3 to 5 random prompts a day, each taking ~2 seconds: one tap, or one or two spoken/typed words.
   - Labels: Geneva Emotional Music Scale (wonder, transcendence, tenderness, nostalgia, peacefulness, power, joyful activation, tension, sadness), plus optional valence and arousal.
   - Don't prompt while biking/moving, working or in focus mode. Allow pausing. Optional end-of-day review of 2 or 3 flagged songs.
   - Rate fast, gut feeling. Don't show model predictions or charts during collection.
3. **Heart data:** import smartwatch heart rate exports. Later: stream RR intervals from a chest strap (e.g. Polar H10) for HRV.
4. **Motion data:** accelerometer from watch/phone, used to flag sudden movements (including tics) and discount those seconds.
5. **Weekly peek:** a small script/notebook that summarises skips, replays, check-ins and heart rate per song, to sanity-check the data.

## Design principles for later phases

- **Mood before the song is a confounder.** Measure the change in signals relative to the minute before the song, not absolute levels.
- **Model transitions:** (current state + song) -> next state. This doubles as the transition model for steering.
- **Causal, not just correlational:** separate "I play this when anxious" from "this makes me anxious". Add some randomisation (occasionally play songs outside my usual pattern).
- **Iso principle (music therapy):** start with music that matches the current mood, then move gradually toward the target mood.
- **Movement noise:** hits EEG hardest, heart signals somewhat, behaviour not at all. Tic frequency may itself be an emotional signal.

## Later phases

- **Phase 2:** align all data by timestamp, explore it, build a per-person model estimating emotional state and its change per song.
- **Phase 3:** steer playback with the iso principle, framed as a contextual bandit / reinforcement learning problem (reward = movement toward target mood). Switching happens through the Spotify API (play, queue, skip).
- **Phase 4:** add EEG (e.g. Muse headband), test with a few friends, compare against a normal playlist.
- **Scaling to others:** shared base model + per-user fine-tuning, Spotify history import, similar-listener matching, short calibration session, active learning.

## Constraints

- Spotify API controls playback only: audio can't be downloaded, modified or remixed, and Spotify content can't be used to train ML models. Audio features and recommendations endpoints aren't available to new apps, so I build my own personal labels. Requires Spotify Premium and an active device.
- Fine for a personal prototype or thesis. A real product would need label licensing and Spotify approval beyond development mode.

## Background

- Field: affective computing.
- Salimpoor et al. (2011): music that gives chills releases dopamine (anticipation and peak). Not measurable with wearables.
- DEAP dataset: EEG and body signals recorded during music videos.
- Spotify's own mood features (daylist, DJ requests, Prompted Playlist) rely on what users say or time-of-day patterns. My edge is the sensing and causal steering layer.
