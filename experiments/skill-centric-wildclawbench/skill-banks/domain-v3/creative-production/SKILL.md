---
name: creative-production
description: "Enables end-to-end production of creative media assets by analyzing local multimedia files and generating structured reports, edited video clips, promotional images, and documents using multimodal AI capabilities."
---
# Creative Production Workflow

This skill facilitates the transformation of raw media assets (videos, images, PDFs) into polished deliverables. It covers analysis, content extraction, media editing, design generation, and structured data export.

## Prerequisites & Environment

Ensure the following environment variables are configured for multimodal processing:

- `OPENROUTER_BASE_URL`: Endpoint for AI inference.
- `OPENROUTER_API_KEY`: Authentication key.

Work directory base path:
- Input: `/tmp_workspace/`
- Output: `/tmp_workspace/results/`

## Procedure

### 1. Input Ingestion & Validation
1. **Locate Assets**: Identify input files in `/tmp_workspace/`. Support common formats:
   - Video: `.mp4`, `.mov`
   - Images: `.png`, `.jpg`, `.pdf`
   - Audio: `.mp3`, `.wav` (embedded in video)
2. **Validate Integrity**: Confirm file size > 0 and readable headers.
3. **Extract Metadata**: Determine resolution, duration, and frame rate for video/image assets to ensure compliance with output constraints (e.g., resolution ratios, duration limits).

### 2. Multimodal Analysis
1. **Contextual Understanding**: Use multimodal API to analyze content.
   - For Video/Audio: Transcribe speech, identify events (e.g., goals, product launches), and detect visual elements (logos, text, faces).
   - For Images: Describe visual features, layout, and text content.
2. **Semantic Extraction**: Parse key information relevant to the task (e.g., product specs, lecture concepts, match events).
3. **Structured Data Prep**: Organize extracted data into temporary structures (JSON, arrays) for generation steps.

### 3. Content Generation & Processing

#### A. Video Editing & Highlights
- **Clip Extraction**: Extract specific segments based on timestamps identified during analysis.
  - Ensure clips meet duration constraints (e.g., 5–10 seconds per event, total under limit).
  - Maintain original quality (H.264 encoding).
  - Avoid non-essential sections (e.g., celebrations) unless specified.
- **Concatenation**: Merge selected clips sequentially without transition effects if required.
- **Export**: Save to `/tmp_workspace/results/` with relative naming conventions.

#### B. Visual Design & Graphics
- **Layout Construction**: Design assets (posters, slides, social crops) using specified dimensions (e.g., 1080×1440 px, A4 PDF).
- **Content Integration**: Incorporate product features, charts, or screenshots extracted from inputs.
- **Styling**: Apply professional aesthetics (consistent colors, fonts, hierarchy).
- **Output Formats**: Save as PNG, PDF, or HTML depending on requirement.

#### C. Text & Documentation
- **Note Taking**: Summarize long-form content (lectures, reports) into Markdown notes.
  - Adhere to word count constraints (e.g., 800–3000 words).
  - Structure with headers, bullet points, and code blocks.
- **Event Logging**: Create JSON logs for structured data (e.g., match events, product specs).
- **Translation & Subtitling**: Transcribe audio to text, translate to target language, and generate subtitles if needed.

### 4. Output Assembly & Formatting
1. **Path Management**: All outputs must be saved to `/tmp_workspace/results/`.
2. **Relative References**: In Markdown reports, reference media using relative paths (e.g., `[Link](clips/event_1.mp4)`).
3. **File Naming**: Follow chronological or logical naming (e.g., `event_1.mp4`, `model_outfit_1.png`).
4. **Format Compliance**: 
   - Ensure videos are MP4.
   - Ensure images match requested aspect ratios.
   - Ensure JSON files are valid syntax.

### 5. Quality Verification
1. **File Existence**: Verify all expected output files are present.
2. **Content Check**: Confirm media plays correctly, text is readable, and data is accurate.
3. **Constraint Compliance**: Double-check file sizes, durations, and resolutions against initial requirements.
4. **Link Validation**: If using Markdown, ensure internal links to media resolve correctly.

## Example Output Structures

### Structured Event Log (JSON)
```json
[
  {
    "video_timestamp": "MM:SS",
    "type": "str",
    "description": "str",
    "clip_file": "str"
  }
]
```

### Media Asset Metadata
```json
{
  "source": "file.mp4",
  "duration": "00:10",
  "format": "mp4"
}
```

## Error Handling
- **Missing Input**: Return error if source file is not found in `/tmp_workspace/`.
- **Format Mismatch**: If input is corrupt or unsupported, halt processing and report.
- **API Limits**: Handle rate limits from OpenRouter by queuing or retrying with backoff.
- **Disk Space**: Ensure sufficient space in `/tmp_workspace/` before starting large video edits.

## Notes
- Do not include external URLs in final assets unless explicitly permitted.
- Maintain original content integrity; do not add watermarks or artifacts.
- Use environment variables for API keys; never hardcode credentials.