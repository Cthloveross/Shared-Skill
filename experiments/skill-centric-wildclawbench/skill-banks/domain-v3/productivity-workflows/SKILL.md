---
name: productivity-workflows
description: "Orchestrates complex research and productivity tasks involving data retrieval, classification, file management, and structured output generation across diverse domains like academic papers, calendars, and web content."
---
# Productivity Workflows Skill

This skill provides a standardized procedure for handling multi-step tasks that involve external data retrieval, content extraction, classification, and structured file output. It generalizes methods for processing research papers, scheduling data, and web scraping.

## 1. Input Validation and Setup

1. **Verify Input Paths**: Ensure all provided input files (PDFs, archives, JSONs, calendars) exist in the specified source directory.
2. **Create Output Directory**: Initialize the results directory (e.g., `/tmp_workspace/results/`) if it does not exist.
3. **Sanitize Paths**: Normalize any input paths to absolute form to avoid relative path errors.

## 2. Data Collection and Retrieval

1. **External Fetching**: Use standard HTTP/URL retrieval tools to access external resources (arXiv, GitHub, Wikipedia, etc.).
   - Handle pagination if the source returns paginated results.
   - Store raw HTML or JSON responses in temporary working directories.
2. **Archive Extraction**: Extract compressed archives (`.tar`, `.zip`) into a temporary working directory.
   - Delete the original archive after extraction if required by the task constraints.
3. **Credential Handling**: If authentication is required, use environment variables for keys. Never hardcode credentials.

## 3. Content Extraction and Parsing

1. **PDF Processing**: 
   - Extract text from PDFs for indexing and analysis.
   - Count figures/tables by parsing visual elements or metadata.
   - Extract LaTeX source tables from source archives if available.
2. **HTML Parsing**:
   - Target specific sections (e.g., Biography, Paper Abstracts).
   - Extract structured data (tables, lists) while removing navigation artifacts.
3. **Metadata Extraction**:
   - Identify authors, titles, dates, and IDs (e.g., arXiv ID, GitHub Repo ID).
   - Verify metadata consistency across sources.

## 4. Classification and Analysis

1. **Topic Classification**: Categorize items (e.g., papers) into predefined labels (Multimodal, Medical, etc.).
   - Papers not fitting specific categories go to "Others".
   - Use Vision/LLM capabilities for image-heavy classification if needed.
2. **Conflict Detection**: For scheduling tasks, check calendar overlaps against constraints.
   - Identify hard constraints (lunch breaks, attendee limits).
   - Prioritize based on weight/priority rules.
3. **Link Resolution**: Resolve external links (GitHub repos, personal homepages).
   - Return "not found" if no stable link is identified.

## 5. Output Formatting and Generation

1. **File Naming**: 
   - Sanitize filenames based on official titles (Unicode NFKC, special char replacement).
   - Ensure unique naming to prevent overwrites.
2. **Format Conversion**: Convert extracted data to required output formats:
   - **Markdown**: Use specific headers and table structures.
   - **JSON/JSONL**: Maintain strict schema for arrays and objects.
   - **TSV/CSV**: Use tabs as delimiters; ensure no embedded newlines.
   - **iCalendar**: Ensure valid `.ics` syntax for events.
   - **BibTeX**: Generate entries matching official source formats.
3. **Directory Structure**: Create required subdirectories (`renamed_papers/`, `bibtex/`, `scp-XXX/`) as specified.

## 6. Verification and Cleanup

1. **Count Validation**: Verify output file counts match input expectations.
   - Ensure no input files are omitted in the manifest.
2. **Constraint Compliance**: 
   - Check hard constraints (e.g., meeting times, file encoding).
   - Validate output structure against schema requirements.
3. **Cleanup**: Remove temporary archives, extracted folders, or intermediate files not required in the final output.
4. **Final Audit**: Perform a dry-run check of the output directory to ensure no unexpected files exist.

## Common Pitfalls and Solutions

- **Encoding Errors**: Always save files as UTF-8.
- **Filename Special Characters**: Replace `/`, `\`, `:`, `*`, `?`, `"`, `<`, `>`, `|` with safe characters (e.g., `-`).
- **Incomplete Data**: If a task requires specific data (e.g., "Appendix Evidence") but the paper lacks it, explicitly write `None` or follow the null convention.
- **Duplicate Processing**: Deduplicate items based on unique identifiers (arXiv ID, Repo URL) before final aggregation.