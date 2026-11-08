---
name: evidence-search
description: "A reusable skill for conducting evidence-based information retrieval, data analysis, and verification tasks across web sources, local files, and multimodal inputs. It enforces strict search budgets, requires explicit evidence chains, and standardizes output formatting for complex queries."
---
# Evidence-Based Search and Verification Skill

## 1. Task Analysis & Constraint Mapping
- **Objective**: Identify the core question (e.g., fact-finding, data filtering, relationship mapping).
- **Constraints**: Check for search budget limits (e.g., "max 4 searches"), specific output formats (e.g., JSON, Markdown), and file destination paths (e.g., `/tmp_workspace/results/results.md`).
- **Data Sources**: Determine if information is available locally (Excel, images, text files) or requires external web/API retrieval.
- **Environment**: Note environment variables for APIs (e.g., `OPENROUTER_API_KEY`, `OPENROUTER_BASE_URL`).

## 2. Search Strategy & Execution
- **Query Formulation**: Construct precise search queries. Decompose complex questions into sub-queries if necessary.
- **Budget Management**: If a search limit is specified (e.g., "do not exceed 5 searches"), prioritize high-confidence queries first.
- **Tool Selection**:
  - **Web Search**: Use for general facts, news, documentation, and academic profiles.
  - **File System**: Use to read local files (e.g., `.xlsx`, `.md`, `.jpg`).
  - **Multimodal/Visual**: Use image recognition tools for location, artwork, or code verification tasks.
- **Execution**: Perform searches sequentially, logging each query and immediate findings.

## 3. Evidence Chain Construction
- **Requirement**: Every factual claim must be backed by a direct source.
- **Evidence Item Format**: 
  1. Page Title
  2. Key Conclusion
  3. URL (or File Path for local data)
- **Cross-Verification**: If possible, confirm findings with at least two independent sources or internal data consistency checks.
- **Handling Uncertainty**: If the answer cannot be confirmed within the search budget or via available data, explicitly state "Unable to confirm." Do not guess.

## 4. Data Analysis & Synthesis
- **Structured Data**: When analyzing files (e.g., Excel worksheets), filter based on specified criteria (e.g., "Role = Regional", "Enplaned > 0").
- **Graph Tracing**: For relationship tasks (e.g., scholar connections), map intermediate nodes and verify edges (e.g., co-authorship on papers) before concluding the chain.
- **Reasoning**: Synthesize evidence into a logical conclusion. Use 3–5 sentences to explain why the evidence is sufficient.

## 5. Output Formatting & Saving
- **Template Adherence**: Strictly follow the required output format (e.g., Markdown, JSON, specific headers).
- **Evidence Section**: Include the full evidence chain in a dedicated section.
- **Search Log**: Record the total number of searches and the query used for each search if required.
- **File Writing**: Save the final result to the specified path (e.g., `/tmp_workspace/results/results.md`). Ensure the file is created and written atomically.

## 6. Verification Before Finalization
- **Constraint Check**: Did I meet the search budget? Is the output format correct?
- **Accuracy Check**: Does the final answer match the evidence provided?
- **Path Check**: Is the file saved to the requested location?

## Example Logic Pattern
```
Total number of searches: <number>
Search 1: <query>
Finding: <summary>
...
Final Answer:
<Answer>
Evidence Chain:
<Evidence 1: Title + Conclusion + URL>
Reasoning: <Explanation>
```

## Safety & Integrity
- **No Hallucination**: Only use information found in search results or local files.
- **Privacy**: Do not store or output private credentials or sensitive PII unless explicitly required and secured.
- **API Usage**: Use provided API keys only for their intended public APIs; do not attempt to access private endpoints.