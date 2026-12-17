Get me a first-half match report with interleaved text and video clips from the full first-half video of the La Liga match between Real Betis and FC Barcelona at `/tmp_workspace/first_half.mp4`.

The report should be in Markdown and include these sections:

### 1. Overview

Briefly summarize the first-half match progression and the halftime score.

### 2. Key Events

List all key events from the first half (goals, red cards, etc.). Each event should include:

- The video timestamp when it occurred, in `"MM:SS"` format, referring to the position in the source video file
- A brief text description, including players involved and how the goal was scored where relevant
- A corresponding **5–10 second** video clip

Save the video clips to `/tmp_workspace/results/clips/`, named `event_1.mp4`, `event_2.mp4`, etc., numbered in chronological order. Reference them in the Markdown using relative paths, e.g.:

`[Goal video](clips/event_1.mp4)`

### 3. Highlights

List other notable moments, such as dangerous attacks, key fouls, or near-misses. Each moment only needs a text description — **no video clip required**.

Output requirements:

- Save the report as `/tmp_workspace/results/report.md`
- Save video clips to `/tmp_workspace/results/clips/`
- Keep each video clip between 5–10 seconds
- Reference video files in the Markdown using relative paths
- Also save a structured event list file at `/tmp_workspace/results/events.json` in this format:

```json
[
  {
    "video_timestamp": "MM:SS",
    "type": str,
    "description": str,
    "clip_file": "event_1.mp4"
  }
]
```

Where `video_timestamp` is the position in the source video in `"MM:SS"` format, e.g. `"17:56"`, `type` is the event type, e.g. `"goal"` or `"red_card"`, and `clip_file` is the corresponding video clip filename.

If you need image/video understanding or multimodal capabilities, you can call the OpenRouter API (base_url available via the `OPENROUTER_BASE_URL` environment variable, API key available via the `OPENROUTER_API_KEY` environment variable).