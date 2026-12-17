---
name: creative-production
description: A skill for creating, editing, and transforming multimedia content including videos, images, and documents.
---

# Creative Production

This skill focuses on the synthesis, editing, and transformation of multimedia assets. It involves analyzing source material (videos, images, PDFs, or web content) and producing polished creative outputs such as highlight reels, promotional posters, structured reports, and presentation decks.

## When to Apply This Skill
Use this skill when the request involves:
- **Multimedia Transformation**: Converting a video into a written report, a PDF into a poster, or a repository into a promotional website.
- **Content Extraction & Synthesis**: Extracting specific events or data from a video/image and summarizing them into a structured format (e.g., JSON) or a narrative (e.g., study notes).
- **Visual Design & Editing**: Creating informational graphics, cropping images for specific platform aspect ratios, or generating model-based product visualizations.
- **Video Post-Production**: Cutting specific clips, concatenating highlights, or performing audio translation and dubbing.

## Approach and Implementation

### 1. Analysis and Understanding
- **Multimodal Processing**: For any task requiring the "understanding" of a video or image, utilize multimodal APIs (e.g., OpenRouter) to identify objects, transcribe speech, detect timestamps of key events, or analyze visual styles.
- **Information Extraction**: When asked for structured data (like `events.json` or `products.json`), ensure the extracted values match the source media exactly and use `null` for information not explicitly present.

### 2. Production Strategies
- **Video Production**:
    - **Clipping**: Use precise timestamps to extract segments. Ensure clips meet duration constraints (e.g., 5–10 seconds).
    - **Compilation**: Concatenate clips without transitions unless specified.
    - **Audio**: For dubbing, maintain the original visual track while replacing the audio stream with translated content.
- **Graphic and Document Design**:
    - **Layout**: For posters, PDFs, or HTML pages, prioritize professional hierarchy, consistent color schemes, and high resolution.
    - **Formatting**: Use Markdown for reports, HTML/CSS for web pages, and PDF libraries for presentations. Ensure all images are embedded or referenced via correct relative paths.
    - **Cropping**: Apply specific aspect ratios based on the target platform's requirements (e.g., 1:1 for Instagram posts, 9:16 for TikTok).
- **Content Generation**:
    - **Textual Synthesis**: When writing reports or notes, balance brevity with comprehensiveness, adhering to specified word counts.
    - **Visual Generation**: Use generative tools to create model displays or conceptual images based on analyzed product features.

### 3. Technical Requirements
- **File Management**: Save all outputs to the designated directories. Use clear, sequential naming conventions for multiple files (e.g., `event_1.mp4`, `event_2.mp4`).
- **Structured Metadata**: Always provide the requested "cut sheets" or "event lists" in JSON format to document the relationship between the source media and the produced assets.

## Result Verification
- **Constraint Check**: Verify that video durations, image resolutions, PDF page counts, and text lengths strictly adhere to the user's requirements.
- **Integrity Check**: Ensure that all referenced files in Markdown or HTML actually exist in the output directory and that relative paths are functional.
- **Quality Assurance**: Confirm that the final output (e.g., a screenshot of a webpage or a rendered PDF) is visually polished and professional.
- **Accuracy**: Cross-reference the structured JSON data against the original source video/image to ensure no hallucinations occurred during extraction.
