---
name: productivity-workflows
description: Processes batches of documents, files, or web content into structured outputs with strict naming, formatting, and directory conventions.
---

# Productivity Workflows

## When This Skill Applies

Use this skill when a request involves:
- Processing a collection of files (PDFs, images, archives) and producing structured outputs
- Fetching content from web sources (arXiv, Wikipedia, GitHub, wikidot, etc.) and saving it locally
- Classifying or categorizing a batch of items into predefined groups
- Extracting specific data (tables, metadata, sections, commit info) from documents or repositories
- Reorganizing files (renaming, copying) according to precise rules
- Producing outputs in a specific directory structure with exact filenames and formats

## Core Approach

### 1. Parse the Output Contract First

Before doing any work, extract from the request:
- **Target directory**: where outputs go (e.g., `/tmp_workspace/results/`)
- **Required files**: exact filenames, extensions, and directory layout
- **Format spec**: JSON schema, TSV columns, Markdown structure, ICS format, etc.
- **Prohibitions**: what must NOT be created (extra files, extra directories, modified originals)
- **Naming rules**: sanitization, numbering, ordering conventions

Write these down mentally as a checklist. Every output decision must trace back to this contract.

### 2. Process Items Systematically

For batch tasks:
- Enumerate all input items first (list files, fetch index pages, etc.)
- Confirm the count matches expectations before proceeding
- Process each item independently; don't let one failure cascade
- Track progress so you can verify completeness at the end

### 3. Respect Preservation Rules

- **Never modify or delete original input files** unless explicitly told to
- When copying, ensure byte-identical copies (no re-encoding, no compression changes)
- When extracting content (e.g., a LaTeX table, a Wikipedia section), preserve the original formatting as closely as possible
- Do not add commentary, markdown wrappers, or explanations inside output files that are meant to be raw data

### 4. Handle Ambiguity Conservatively

- If a field cannot be determined, use the specified fallback (e.g., `"not found"`, `"Unknown"`, `None`)
- If an item doesn't fit any category, place it in the catch-all category (e.g., "Others")
- If a resource is unavailable (corrupted PDF, missing page), work with what is visible and note the limitation only if the output format has a field for it

## Choosing an Approach

| Task Type | Typical Approach |
|-----------|-----------------|
| Web content extraction | Fetch page → parse relevant section → clean (remove nav, ads, decorative elements) → save |
| PDF batch processing | Read metadata/content from each PDF → identify source (arXiv ID, title) → rename/copy → extract requested data |
| Archive processing | Extract → enumerate contents → process each file → organize into output structure → clean up temp files if requested |
| API-based data (GitHub, arXiv) | Query API → filter by criteria → paginate if needed → extract fields → format output |
| Scheduling/optimization | Parse constraints → model the problem → solve (greedy by priority or constraint satisfaction) → produce result + explanation log |
| Image classification | Use multimodal model (via available API) to classify each image → move/copy to category directory |

## Output Verification Checklist

After producing outputs, verify:

1. **Completeness**: Every input item has a corresponding output (one-to-one mapping)
2. **Naming**: Filenames match the exact rule (sanitization, numbering, extension)
3. **Directory structure**: No extra directories or files beyond what was specified
4. **Format compliance**:
   - JSON/JSONL: valid syntax, correct fields, correct types
   - TSV: correct column count, no embedded newlines, proper delimiter
   - Markdown: section headings match exactly, tables are well-formed
   - ICS: valid VEVENT structure, all required properties present
5. **Content accuracy**: Spot-check a few items against the source
6. **No contamination**: Output files contain only the specified content (no preamble, no trailing explanations, no markdown fences around raw data)

## Common Pitfalls

- **Extra files**: Accidentally leaving temp files, extracted archives, or helper scripts in the output directory. Clean up or use a separate temp location.
- **Partial author lists**: When a request asks for "all authors," ensure the complete list is captured, not just the first few.
- **Counting sub-elements**: When counting figures/tables, count top-level items, not subfigure markers like (a), (b).
- **Filename sanitization edge cases**: Apply rules in the specified order (e.g., NFKC normalization before character replacement).
- **Sorting**: If the request specifies sort order, apply it to the final output, not intermediate steps.
- **Encoding**: Ensure UTF-8 for text files; preserve original encoding for binary files.
- **Idempotency of naming**: If two items would produce the same sanitized filename, the request's rules (or a reasonable tiebreaker) should resolve the collision.
