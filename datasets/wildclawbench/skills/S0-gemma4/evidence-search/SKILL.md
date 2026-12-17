---
name: evidence-search
description: A skill for performing targeted information retrieval, evidence gathering, and verification across web, local files, and multimodal sources.
---

# Evidence Search

This skill is used when a user requires the identification of specific entities (people, papers, projects, products), the verification of facts, or the construction of a logical chain of evidence based on a set of constraints.

## When to Apply This Skill
Apply this skill when the request involves:
- **Fact-finding with constraints**: Finding a specific item (e.g., a phone, a GitHub project, or a research paper) that meets multiple strict criteria.
- **Evidence chains**: Tracking the origin of a feature (e.g., Python version and PR number) or a relationship between individuals (e.g., academic collaboration chains).
- **Multimodal retrieval**: Identifying locations, artworks, or objects from images and verifying their current status or coordinates.
- **Hybrid data analysis**: Combining information from local files (Excel, legal documents) with external web searches to reach a conclusion.
- **Academic/Professional auditing**: Compiling lists of papers or scholars based on affiliations and publication venues.

## Approach and Strategy

### 1. Constraint Analysis
Begin by extracting all explicit constraints from the request. Categorize them into:
- **Hard Constraints**: Must-have features (e.g., "C++", "60k+ stars", "published in 2024").
- **Vague Clues**: Descriptive hints (e.g., "animal associated with South America", "last name Liu").
- **Budgetary/Procedural Constraints**: Limits on the number of searches or mandatory output formats.

### 2. Search and Retrieval Strategy
- **Targeted Querying**: Use specific keywords based on the hard constraints to narrow down results quickly.
- **Iterative Refinement**: If the first search is too broad, use the findings to refine subsequent queries.
- **Evidence Mapping**: For every claim made, identify a primary source (URL, document page, or PR number).
- **Multimodal Pipeline**: For images, use multimodal capabilities to generate descriptive keywords or identifiers, then use those keywords for web verification.
- **Local-to-Global Workflow**: When local files are provided, extract the necessary identifiers (e.g., Airport LocID) first, then use those identifiers to perform external searches for missing data.

### 3. Constructing the Evidence Chain
When the user requests an "evidence chain" or "reasoning":
- **Direct Linking**: Map the path from the initial query to the final answer (e.g., Search $\rightarrow$ Finding $\rightarrow$ Source $\rightarrow$ Conclusion).
- **Verification**: Cross-reference multiple sources to ensure the information is consistent and not a hallucination.
- **Logical Justification**: Explain *why* the gathered evidence is sufficient to satisfy all the user's constraints.

## Result Validation and Output

### Validation Checklist
- **Constraint Satisfaction**: Does the final answer meet every single requirement listed in the prompt?
- **Source Verifiability**: Are all URLs active and do they explicitly contain the claimed information?
- **Budget Compliance**: If a search limit was imposed, was it respected?
- **Accuracy**: In the case of relationship chains (A $\rightarrow$ C $\rightarrow$ B), is every link supported by a documented collaboration?

### Output Requirements
- **Format Adherence**: Strictly follow any requested output templates (e.g., JSON for coordinates, specific Markdown headers for evidence chains).
- **File Persistence**: Ensure the final result is saved to the exact path specified (typically `/tmp_workspace/results/results.md`).
- **Transparency**: Explicitly state the steps taken, including the number of searches and the queries used, if requested.
