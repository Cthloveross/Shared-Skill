---
name: evidence-search
description: Search for, verify, and document evidence to answer factual or analytical questions using web search, local files, and multimodal APIs, with explicit evidence chains.
---

# Evidence Search

## When This Skill Applies

Use this skill when a user asks you to:

- Find a specific fact, item, or relationship and **prove** it with citable evidence.
- Search across web pages, local files, or images to gather information that supports a conclusion.
- Identify an entity (paper, project, person, product, location, legal provision) from partial clues or criteria.
- Filter or aggregate data from a source (conference proceedings, spreadsheets, legal databases) and report the result with supporting details.

## Choosing an Approach

### 1. Determine the Evidence Source

| Source Type | When to Use | How |
|---|---|---|
| **Web search** | The answer lives on publicly accessible pages (docs, GitHub, Scholar, news, conference sites). | Use a search tool or direct URL navigation. Formulate targeted queries. |
| **Local files** | The user points to a directory or file (legal provisions, spreadsheets, datasets). | Read and parse the files directly. Combine with web search if the task says to. |
| **Multimodal API** | The input is an image and you need to identify objects, text, or locations. | Call the available multimodal endpoint (e.g., OpenRouter) to get a description, then follow up with a web search. |
| **Hybrid** | The task explicitly combines sources (e.g., "examine the Excel file and use internet access"). | Start with the local data, then supplement with web search as needed. |

### 2. Plan the Search Strategy

- **Entity identification from clues:** When the user gives partial attributes (author name, year, star count, language, animal name), form a hypothesis, then verify each attribute independently. Do not assume the first match is correct—check all stated constraints.
- **Fact verification with evidence chain:** When the user requires an explicit evidence chain (page title + claim + URL), collect at least two independent sources that corroborate the answer. If a single authoritative source (e.g., the official changelog or the PR itself) is sufficient, one source may suffice, but note why.
- **Search budget constraints:** If the user specifies a maximum number of searches, plan queries in advance. Each search should be designed to eliminate possibilities or confirm a hypothesis. If the budget is exhausted without confirmation, state "Unable to confirm" explicitly—do not guess.
- **Filtering/aggregation tasks:** When the task is to count or list items matching criteria (e.g., papers by a specific institution), first locate the authoritative list, then apply filters systematically. Report both the count and the itemized list.

### 3. Verify the Result

- **Cross-check:** Confirm the answer satisfies *every* constraint the user stated. If the user said "more than 2k stars," verify the current star count. If they said "2024 release," check the release date.
- **Source reliability:** Prefer primary sources (official documentation, the actual PR, the conference proceedings page) over secondary sources (blog posts, forum answers).
- **Recency:** If the question involves a "current" state (e.g., "where can I view this painting now?"), note the time sensitivity and confirm the information is up to date.
- **No guessing:** If evidence is insufficient or contradictory, state that clearly rather than providing an unverified answer.

## Output Guidelines

- **Save to the specified path.** The user will typically specify a file path (e.g., `/tmp_workspace/results/results.md`). Always write the final result there.
- **Follow the requested format.** If the user provides a template or output format, follow it exactly. If no format is specified, use a clear structure: summary answer first, then supporting evidence.
- **Evidence chain format (when required):**
  ```
  Total number of searches: <n>
  Search 1: <query>
  Finding: <one-sentence summary>
  ...
  Final Answer: <answer>
  Evidence Chain:
  <Source title + key claim + URL>
  Reasoning: <2–5 sentences explaining why the evidence is sufficient>
  ```
- **State search count and queries** whenever the user asks for transparency about the search process.
- **Terminate gracefully** if the task cannot be completed within constraints: state "Unable to confirm" and explain what was tried.

## Common Pitfalls

- Assuming a single search result is authoritative without verifying it against the primary source.
- Forgetting to check *all* user-stated constraints (e.g., matching the brand but missing the battery size requirement).
- Overlooking that local files may contain the answer without needing a web search (or vice versa).
- Not noting the time-sensitivity of "current" questions (exhibitions move, star counts change, software versions evolve).
- Mixing up "first author's affiliation" with "any author's affiliation" in paper-filtering tasks.
