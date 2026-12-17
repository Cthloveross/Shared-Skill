---
name: creative-production
description: Produces structured creative outputs (reports, video clips, images, documents, presentations) from multimedia source material by combining multimodal analysis with content generation and file manipulation.
---

# Creative Production

## When This Skill Applies

This skill is used when the user provides multimedia source material (video files, images, or audio) and asks for a produced artifact such as:

- A written report or summary derived from video content (with or without embedded video clips)
- Video clips extracted and assembled from a source video
- A designed image (product display, academic poster, social media crop)
- A structured document (PDF, HTML page, presentation slides)
- A data extraction into a structured JSON file
- A translated/dubbed audio track with video
- Study notes or structured summaries from lecture content

## Core Workflow

1. **Understand the source material.**
   - For video: use the OpenRouter API (multimodal model) to analyze frames, identify events, read on-screen text, and understand narrative flow. Sample frames at appropriate intervals or target specific timestamps.
   - For images: use the OpenRouter API (vision model) to identify objects, read text, assess composition, and extract features.
   - For audio-only: transcribe or analyze the audio track as needed.

   The OpenRouter API is accessed via:
   - Base URL: environment variable `OPENROUTER_BASE_URL`
   - API Key: environment variable `OPENROUTER_API_KEY`

   Use this API whenever you need to "see" or "hear" content that the text-only model cannot perceive directly.

2. **Plan the output structure.**
   - Parse the user's requirements for: file paths, file formats, dimensions, length constraints, naming conventions, and schema.
   - Determine which sub-tasks are needed (e.g., extract clips, generate an image, write markdown, build a PDF).

3. **Produce each artifact.**
   - **Video clips:** Use `ffmpeg` to cut segments from the source video. Verify clip duration and content.
   - **Image generation / design:** Use the OpenRouter API with an image-generation model, or compose programmatically (PIL/Pillow, reportlab, etc.) depending on the task.
   - **Documents (PDF, HTML):** Generate programmatically (reportlab, weasyprint, direct HTML) or via API.
   - **Text/JSON output:** Write directly based on analysis results.
   - **Audio translation/dubbing:** Transcribe source audio, translate, synthesize TTS, and mux with original video using `ffmpeg`.

4. **Verify outputs.**
   - Confirm files exist at the specified paths.
   - Check dimensions, duration, page count, or other hard constraints.
   - Validate JSON files parse correctly and match the required schema.
   - For video clips, confirm they play and have the expected duration.

## Approach Selection

| Task Type | Primary Tools |
|-----------|--------------|
| Video event detection & summarization | OpenRouter API (video/multimodal) + text generation |
| Video clip extraction & assembly | `ffmpeg` (cut, concat) |
| Image analysis (features, text, layout) | OpenRouter API (vision) |
| Image design / generation | OpenRouter API (image gen) or programmatic (PIL) |
| Image cropping / resizing | PIL / `ffmpeg` |
| PDF / presentation creation | reportlab, fpdf, weasyprint, or OpenRouter API |
| HTML page creation | Direct HTML/CSS authoring |
| Screenshot of rendered page | Playwright + headless Chromium |
| Structured data extraction | OpenRouter API (multimodal) + JSON serialization |
| Audio transcription / translation / TTS | Whisper (or API) + translation + TTS + `ffmpeg` mux |

## Key Principles

- **Respect exact constraints.** If the user specifies dimensions, durations, page counts, file naming, or JSON schemas, meet them precisely.
- **Use relative paths** in documents that reference other files (e.g., markdown referencing video clips).
- **Preserve source quality** when extracting clips or cropping images unless the user asks for re-encoding.
- **Do not add unrequested embellishments** (watermarks, transitions, text overlays) unless specified.
- **Work offline when instructed.** If the user says no internet access, rely solely on the provided source material.
- **Handle bilingual tasks carefully.** When the user writes in Chinese, output descriptions in Chinese unless told otherwise; when in English, output in English.

## Result Verification Checklist

- [ ] All output files exist at the exact paths specified.
- [ ] File formats match (MP4, PNG, PDF, JSON, MD, HTML, etc.).
- [ ] Numeric constraints are met (dimensions, duration, page count, word count).
- [ ] JSON files are valid and conform to the given schema.
- [ ] Video clips are within the specified duration range.
- [ ] Cross-references (e.g., markdown → clips) use correct relative paths.
