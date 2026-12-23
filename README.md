# NBA Video Clip Generator

A Python-based toolkit for downloading NBA game footage from YouTube, analyzing it with AI vision models, and automatically generating highlight clips matched to play-by-play data.

## Overview

This project uses computer vision (via Ollama LLMs) to read game scoreboards from video frames and match them with NBA Stats play-by-play through `nba_api`, enabling automatic generation of individual play clips from full game footage.

## Web apps

The project has two independently built apps sharing the existing Neon database:

- **CLIP** (`frontend/`, `src/app.py`): private upload/download, splice, and processes workspace. Run `python3 src/app.py`, then `cd frontend && npm ci && npm run dev`. UI: http://localhost:5173; API: port 5008.
- **Eye Test** now lives in the standalone [eyetest project](../eyetest/README.md), with its own frontend, API, scripts and tests. UI: http://localhost:5174; API: port 5009.

See [Eye Test setup and deployment](../eyetest/README.md) for database access, rate limits, and production hosting. Ollama is only required for CLIP's matching workflow.

Match Timestamps skips timeouts and substitutions before grouping plays. Existing clips for those events are left untouched.

Rerunning Match Timestamps updates matched clips in place, preserving their IDs and player links. New matches get new IDs. Clips missed by a scan keep their previous windows. Use the same play-by-play file for reruns, since a changed source requires separate reconciliation.

## Focused Workflow Docs

- [Clip Generation and Labeling Pipeline](docs/clip-generation-labeling-pipeline.md)

## Requirements

### System Dependencies
- **Python 3.12 (matches the dependency locks)**
- **ffmpeg** - Required for video processing
- **Node.js or Deno** - Required by yt-dlp for YouTube downloads (see JS Runtime below)
- **Ollama** - Local LLM server for vision analysis (see setup below)

### JavaScript Runtime

**yt-dlp requires a JavaScript runtime (Node.js or Deno) to download from YouTube.**

Install one of the following:

**Node.js** (recommended):
```bash
# macOS
brew install node

# Ubuntu/Debian
sudo apt install nodejs

# Check installation
node --version
```

**Deno** (alternative):
```bash
# macOS
brew install deno

# Linux
curl -fsSL https://deno.land/install.sh | sh

# Check installation
deno --version
```

The download script auto-detects Node.js or Deno (node is preferred when both are present). Runtime is not configurable via environment or CLI.

### Ollama

Install from https://ollama.ai or via Homebrew:

```bash
brew install ollama
```

Start the server (on macOS the Ollama app usually runs this automatically; use this if the API is not reachable):

```bash
ollama serve
```

Pull the vision model used for scoreboard reading:

```bash
ollama pull qwen3-vl:4b       # recommended
# ollama pull llava           # faster, less accurate alternative
```

Verify Ollama is running and the model is available:

```bash
ollama list
curl http://localhost:11434/api/tags
```

The backend expects Ollama at `http://localhost:11434`. The Web UI status bar shows online/offline status.

### Python Packages
```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes -r requirements.lock
# development tools (pytest, ruff, ...):
pip install -r requirements-dev.txt
```

If the app still needs an older Python, install the downloader separately.
The download script prefers `.venv/ytdlp/bin/python` when present. Repeat the
install command after changing either yt-dlp pin.

```bash
test -d .venv/ytdlp || uv venv --python 3.12 .venv/ytdlp
awk '/^[^ ]/ {keep = /^yt-dlp/} keep' requirements.lock |
  uv pip install --python .venv/ytdlp/bin/python --require-hashes -r -
```

Required packages:
- `yt-dlp` - YouTube video downloading
- `requests` - HTTP requests for Ollama API
- `nba-api` - NBA Stats game lookup and play-by-play

## Workflow

### Step 1: Download Video from YouTube

Download NBA game footage as H.264 in MP4:

```bash
python3 src/download_video.py "https://www.youtube.com/watch?v=VIDEO_ID"
```

**Output:** `film/<video title>.mp4`

**Configuration:**

The downloader selects H.264 video and AAC audio for mobile playback and saves
them in MP4. The default resolution limit is 720p. Downloads up to 200 MB skip
re-encoding. For larger files, FFmpeg uses libx264 to target 200 MB while
preserving frame rate and copying the AAC audio. Downloads fail if YouTube
offers no matching format.

You can configure the maximum resolution:

```bash
# Via command-line argument
python3 src/download_video.py "URL" --resolution 1080

# Via environment variable (export it in the shell; the CLI does not load .env)
export YTDLP_MAX_RES=1080
python3 src/download_video.py "URL"
```

Default resolution is **720p** (good balance of quality and file size). Valid range: 144-4320 (144p to 8K).

**JavaScript Runtime:**

The script will auto-detect Node.js or Deno (required for YouTube downloads). To verify availability:

```bash
node --version  # or
deno --version
```

**Options:**
- `--resolution N` - Maximum resolution in pixels (default: 720, valid range: 144-4320)
- `--output-folder PATH` - Output folder (default: film)

---

### Step 2: Fetch NBA play-by-play

From the project root, use the local date/home key or the ten-digit NBA game ID.

```bash
.venv/bin/python src/scrape_playbyplay.py 202511110PHI
.venv/bin/python src/scrape_playbyplay.py 0022500209 --format json
```

Both identify the same game. NBA JSON and CSV files live under
`playbyplay/nba/` using the local game key. Events include the NBA action ID,
period, precise game clock, running visitor–home score, and NBA description.
The matcher can still read the original Basketball Reference files.

To preview a database backfill, fetch the NBA files for the catalog games,
then run `.venv/bin/python src/backfill_nba_catalog.py`. Add `--apply` to
commit. The migration preserves clip IDs, linked players, original event
metadata and prior video offsets. Unmatched legacy rows retain their source
and use negative indexes to avoid collisions with NBA events.

Changed clocks require footage review. Pass `--footage-review FILE` when
applying verified cuts. The JSON object is keyed by clip ID. Each entry
records the local game key, NBA action ID, NBA clock, previous video window,
review status and optional replacement window in seconds.

---

### Step 3: Match Video Timestamps to Plays

Use LLM vision to read scoreboards from video frames and match them to play-by-play data:

```bash
python3 src/match_play_timestamps.py \
  film/YOUR_VIDEO.mkv \
  playbyplay/nba/GAME_ID.json \
  --buffer 5 \
  --max-plays 10 \
  --start-time 10 \
  --sample-interval 1
```

**Output:** `output/cliptimestamps/VIDEO_timestamps_TIMESTAMP.json`

**Important Options:**
- `--buffer N` - Seconds before/after play to include in clip (default: 5)
  - **⚠️ NOTE: You will likely need to adjust this buffer!** 
  - Test with a few clips first to find the right timing
  - Increase buffer to capture more context before/after the play
  - Decrease buffer for tighter, shorter clips
- `--max-plays N` - Limit number of plays to process (for testing)
- `--start-time N` - Skip first N seconds (useful for pre-game footage)
- `--sample-interval N` - Seconds between frame samples (default: 10)
- `--model NAME` - Ollama model to use (default: qwen3-vl:4b)

**How it works:**
1. Samples frames at regular intervals from the video
2. Uses Ollama vision model to read scoreboard (quarter, time, score)
3. Matches scoreboard data to play-by-play entries
4. Generates timestamp ranges with buffer for each play

**Debugging:**
- Raw LLM output is printed to console
- Processed frames are saved to `output/debug_frames/TIMESTAMP/`

---

### Step 4: Generate Video Clips

Extract individual play clips from the original full-quality video:

```bash
python3 src/generate_clips.py \
  film/YOUR_VIDEO.mkv \
  output/cliptimestamps/VIDEO_timestamps_TIMESTAMP.json
```

**Output:** `output/clips/TIMESTAMP/`
- Individual clips named: `clip_INDEX_TEAM_QQUARTER_TIME.{format}`
- `clips_metadata.json` - Metadata for all generated clips

**Options:**
- `--output-dir PATH` - Custom output directory
- `--no-audio` - Generate clips without audio
- `--re-encode` - Re-encode for compatibility (slower)
- `--format FORMAT` - Output format (default: mp4, supports mkv, webm)

**Features:**
- MP4/MOV clips are re-encoded to H.264/AAC unless ffprobe reports the source is already H.264+AAC; other output formats may stream-copy
- Generates descriptive filenames based on play data
- Creates organized timestamped output directories
- Includes detailed metadata JSON
- Supports MKV, MP4, and WebM input/output formats

---

## Complete Example Workflow

```bash
# 1. Download video
python3 src/download_video.py "https://www.youtube.com/watch?v=EXAMPLE_ID"

# 2. Scrape play-by-play data
.venv/bin/python src/scrape_playbyplay.py 202511110PHI

# 3. Match timestamps (start with small test)
python3 src/match_play_timestamps.py \
  film/CELTICS_vs_76ERS.mkv \
  playbyplay/nba/202511110PHI.json \
  --buffer 5 \
  --max-plays 5 \
  --start-time 10

# 4. Review the clips and adjust buffer if needed, then generate more
python3 src/match_play_timestamps.py \
  film/CELTICS_vs_76ERS.mkv \
  playbyplay/nba/202511110PHI.json \
  --buffer 7 \
  --max-plays 20 \
  --start-time 10

# 5. Generate clips
python3 src/generate_clips.py \
  film/CELTICS_vs_76ERS.mkv \
  output/cliptimestamps/CELTICS_vs_76ERS_timestamps_*.json
```

---

## Tips & Best Practices

### Buffer Timing ⚠️
- **Start with `--buffer 5`** and generate a few test clips
- Watch the clips to see if they capture:
  - Lead-up to the play (passes, dribbling)
  - The actual play (shot, dunk, etc.)
  - Follow-through (reaction, celebrations)
- **Adjust the buffer** based on results:
  - Too short? Clips feel abrupt → Increase to 7-10 seconds
  - Too long? Extra dead time → Decrease to 3-4 seconds
- Different play types may need different buffers (fast breaks vs. set plays)

### Model Selection
- **qwen3-vl:4b** (recommended) - Reads the scoreboard on current Ollama
- **llava** - Faster but less accurate for text recognition

### Processing Speed
- Use `--max-plays 5` for initial testing
- Full game processing can take 10-30+ minutes depending on:
  - Number of plays
  - Sample interval
  - Model speed

### Highlight Videos
- Use `--start-time 10` to skip intro/pre-game footage
- Highlight reels may not match chronologically with play-by-play
- The matcher handles this by finding the first valid match

### Troubleshooting
- **LLM returns empty `{}`:** Scoreboard not visible, increase `--start-time`
- **No matches found:** Check that video teams match play-by-play teams
- **Clips cut off early:** Increase `--buffer`
- **Slow processing:** Reduce `--sample-interval` or use `llava` model

---

## Output Directory Structure

```
clip/
├── frontend/                      # React UI (see frontend/README.md)
│   └── dist/                      # Production build (served by Flask)
├── film/                          # Downloaded videos
│   └── GAME_NAME.mkv
├── playbyplay/                    # Scraped play-by-play data
│   ├── GAME_ID.json
│   └── GAME_ID.csv
├── output/
│   ├── cliptimestamps/           # Matched timestamps
│   │   └── VIDEO_timestamps_TIMESTAMP.json
│   ├── clips/                    # Generated video clips
│   │   └── TIMESTAMP/
│   │       ├── clip_0_TEAM_Q1_TIME.{format}
│   │       ├── clip_1_TEAM_Q2_TIME.{format}
│   │       └── clips_metadata.json
│   └── debug_frames/             # Debug frames from matching
│       └── TIMESTAMP/
└── scripts...
```

---

## License

This project is for educational and personal use only. Respect YouTube's Terms of Service and the NBA's usage policies when downloading and scraping data.


### S3 game storage

Uploads send the original local file unchanged: no codec conversion, resizing,
audio removal, remuxing, or size-targeted encoding. Existing stored games are unchanged.

The download size budget includes audio and container overhead. Encoded files
allow a 2% tolerance above 200 MB, with one retry if oversized.

Generated MP4 clips currently use H.264/AAC when the source requires conversion.

## Daily NBA setup

In Splice, choose **Find yesterday’s games** (Eastern time) or load a date.
CLIP checks ESPN for completed games and compares both teams and the date
against the latest 150 uploads from the NBA YouTube channel. For missing
matches, use the search link and paste a highlight URL. Standard NBA highlight
filenames enable automatic local film detection. Other filenames may require
manual selection in Splice.

Start downloads as you browse. Once a film appears, choose **Upload & open Splice** to start a private bucket upload and immediately open that local film. Upload status appears below the Splice steps. You can also skip uploading. Fetch
missing play-by-play, and use **Match plays** to mark the scoreboard and adjust
buffer and sample interval. Start the job before opening another film.
Unsubmitted settings are not saved across films. Track jobs in Processes.

For the same results as JSON, run `python3 src/daily_games.py` with an optional
ISO date such as `2026-11-30`.

### G League imports

Apply Eye Test's `migrations/003_game_leagues.sql` to the shared database before using
the updated importer. In Download, paste the YouTube URL. For official NBA G League channel videos, CLIP matches
the teams and game date in the title to the league schedule. For undated titles,
the upload date selects the season and rules out later games. Multiple completed
meetings require the official game URL. For ambiguous matchups or other
channels, paste the official game URL into the optional G League field. Select the resulting film in Upload and Game data as usual.

From the CLIP root, the same workflow for Westchester at Raptors 905 is:

```sh
python src/download_video.py 'https://www.youtube.com/watch?v=rupokiV2GXY'
python src/scrape_playbyplay.py 2052600082
python src/upload_game.py "film/Westchester Knicks at Raptors 905 - 2026-11-20 [2052600082].mp4"
```

Use the extension printed by the downloader. The uploader reads the official ID
from the filename, gets the game date and both teams from NBA Stats, and writes league
`20`. Play-by-play uses the same nba_api PlayByPlayV3 endpoint as NBA games.

### Backfill compound clip timing for one game

From the CLIP root, run a read-only comparison with the current matcher groups.

```sh
.venv/bin/python src/backfill_clip_timing.py --game 202612010PHI > output/plan.json
cp output/plan.json output/reviewed.json
```

Keep the original plan for its previous windows and grouping metadata. For each
group with a `verified_at_s` field, check the period, clock and action in the
original footage. Use `candidates_s` as starting points. Check nearby frames in
`output/debug_frames/<scan timestamp>/frame_<second>.jpg` for clock stops and
highlight cuts. Set only `verified_at_s` to the confirmed video second. Leave it
null to keep the entire group unchanged if the action is missing or uncertain.

```sh
.venv/bin/python src/backfill_clip_timing.py --game 202612010PHI --apply output/reviewed.json
```

Apply rechecks the source and plan under row locks on the guarded database.
Verified groups use five seconds before the sample and one after. Groups with
the same anchor and window get metadata changes only. Excluded events such
as timeouts retain their old rows. No clips are created or removed. Run a new
comparison after applying to see unresolved groups.
