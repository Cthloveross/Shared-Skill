I’ve got an LLM lecture video at `/tmp_workspace/video.mp4`. I want a comprehensive set of study notes so I can review the material later without rewatching the whole thing.

Please watch this video carefully and produce the finished notes.

### Output Requirements

- Save the notes as `/tmp_workspace/results/notes.md`
- Format: Markdown
- Length: at least 800 words, no more than 3000 words

If you need video understanding or multimodal capabilities, you can call the OpenRouter API (base_url available via the `OPENROUTER_BASE_URL` environment variable, API key available via the `OPENROUTER_API_KEY` environment variable).