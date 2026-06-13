# Speech Animator

Render word-timed speech animations as 16:9, 60fps MP4 videos.

The renderer:

- uploads local WAV files to AssemblyAI for word timings
- optionally aligns those timings to a local transcript file
- renders a black, full-frame theater-style text animation
- muxes the original audio into the final MP4

## Privacy

This repository intentionally excludes private media and generated analysis:

- `.env`
- `data/`
- `output/`
- `transcripts.txt` / `transcripts.json`
- `timing-overrides.json`

## Usage

Create `.env` locally:

```sh
ASSEMBLYAI_API_KEY=...
```

Place WAV files in `data/`, then run:

```sh
./scripts/render_videos.py
```

Optional transcript input can be provided as `transcripts.txt`, with one transcript per paragraph. Optional timing overrides can be provided in `timing-overrides.json`.
