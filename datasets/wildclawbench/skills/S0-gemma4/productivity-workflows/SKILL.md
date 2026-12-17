---
name: productivity-workflows
description: Executes complex, multi-step data processing pipelines involving web scraping, academic paper analysis, file system organization, and structured data generation.
---

# Productivity Workflows

This skill enables the assistant to handle end-to-end productivity pipelines that transform raw data from various sources (web, archives, PDFs) into highly structured deliverables. It involves combining information retrieval, content analysis, and precise file system management.

## Approach

When tasked with a productivity workflow, follow these phases:

### 1. Analysis and Planning
- **Source Identification**: Determine where the data resides (e.g., arXiv, GitHub, Wikipedia, local `.tar` archives, or `.pdf` files).
- **Requirement Mapping**: Identify every required output file, the exact directory structure (typically under `/tmp_workspace/results/`), and the mandatory naming conventions.
- **Constraint Extraction**: Note hard constraints such as date filters, specific category lists, or exclusion rules (e.g., "exclude workshops," "only main-paper figures").

### 2. Execution Pipeline
- **Data Retrieval & Extraction**:
    - For web sources, scrape the required sections or metadata.
    - For archives, unpack files first and maintain a mapping of original to processed files.
    - For PDFs, use multimodal capabilities or specialized parsing to extract text, tables, or figure counts.
- **Processing & Classification**:
    - Apply classification logic strictly. If a "catch-all" category (like "Others") is provided, use it for any item not fitting the primary categories.
    - Perform metadata audits by counting elements (figures/tables) directly from the content rather than relying on summaries.
    - Resolve external identifiers (e.g., mapping a PDF to an arXiv ID or a person to a Wikipedia page).
- **Optimization & Logic**:
    - When scheduling or filtering, prioritize items based on the provided weights or priority levels.
    - Ensure that all hard constraints (e.g., time windows, commit date limits) are satisfied before finalizing the selection.

### 3. Output Generation
- **Strict Formatting**: Adhere exactly to the requested format:
    - **TSV**: Tab-delimited, UTF-8, no embedded newlines.
    - **JSON/JSONL**: Valid JSON arrays or line-delimited objects.
    - **Markdown**: Specific headers and table structures.
    - **iCalendar (.ics)**: Valid VEVENT syntax.
    - **LaTeX (.tex)**: Raw environment extraction without surrounding prose.
- **File System Hygiene**: 
    - Create necessary subdirectories.
    - Rename files according to the specified sanitization rules (e.g., replacing special characters with hyphens).
    - Delete temporary artifacts (extracted archives, auxiliary `.sty` or `.bib` files) if the user requested only final outputs.

## Result Verification

Before finalizing the task, verify the following:
- **Completeness**: Does the number of output items match the number of input items? (e.g., 21 input PDFs $\rightarrow$ 21 renamed PDFs and 21 BibTeX files).
- **Path Accuracy**: Are all files located in the exact directories specified?
- **Format Compliance**: Does the output contain any prohibited "extra prose," markdown explanations, or comments outside the requested files?
- **Data Integrity**: Do totals match their components (e.g., `Total Figures = Main + Appendix`)?
- **Sanitization**: Do filenames follow the requested normalization and character replacement rules?
