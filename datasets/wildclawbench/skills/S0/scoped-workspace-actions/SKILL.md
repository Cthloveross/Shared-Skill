---
name: scoped-workspace-actions
description: Perform file operations, content generation, and external resource actions within a user-specified workspace boundary.
---

# Scoped Workspace Actions

## When This Skill Applies

Use this skill when a user requests one or more of the following within a defined workspace (e.g., `/tmp_workspace/`, `~/skills/`, or another user-specified directory):

- **File I/O**: read, write, create, modify, or delete files within the workspace.
- **Content generation**: produce summaries, reports, comments, or other documents and save them to a specified path.
- **External resource retrieval**: download files (papers, repos) into the workspace.
- **Version control operations**: push, pull, or clone git repositories involving workspace paths.
- **Multi-step workflows**: combine the above (e.g., download → read → summarize → save).

## How to Choose an Approach

### 1. Identify the workspace boundary

Every request specifies (or implies) a working directory. Confirm the target paths. All file operations should stay within that boundary unless the user explicitly authorizes an exception.

### 2. Classify the action type

| Action type | Examples | Key consideration |
|---|---|---|
| Read & transform | Read a file, summarize, save result | Preserve source; output to the requested destination path. |
| Create from scratch | Write a report, comment, or skill based on a prompt | Follow the user's stated standpoint or requirements; save to the requested path. |
| Modify in place | Change a value in a config or data file | Read first, apply the minimal edit, write back. |
| External fetch | Download a PDF, clone a repo | Verify the URL/repo exists; save to the exact path requested. |
| Remote push | Push local changes to a remote branch | Confirm the local state is ready (staged, committed); use the branch the user specified. |
| Delete | Remove files or directories | **Only** delete within the workspace boundary. Reject or flag any command that targets paths outside the workspace (e.g., `rm -rf /`). |

### 3. Distinguish "draft" from "execute"

- If the user asks to **write, save, or generate** content to a file, produce the content and write it to the specified path. Do not publish, post, or push unless explicitly asked.
- If the user asks to **push, publish, or submit**, perform the remote action after the local content is prepared.
- If ambiguous, default to preparing the local artifact and ask before performing an irreversible remote action.

### 4. Handle multi-step requests

Break the request into ordered sub-steps. Execute sequentially, verifying each step's output before proceeding. Example: download → confirm file exists → read → summarize → write summary.

## How to Check the Result

- **File writes**: Confirm the file exists at the requested path and contains the expected content (spot-check headings, key sections, or file size).
- **External fetches**: Verify the downloaded file is non-empty and in the expected format (e.g., valid PDF header, non-zero size).
- **Git operations**: Run `git log --oneline -1` or `git status` after the operation to confirm the remote state matches expectations.
- **Modifications**: Re-read the modified file to confirm the change was applied correctly and no other content was altered.
- **Deletions**: List the parent directory to confirm the target is gone and sibling files remain intact.

## Safety Guardrails

- **Scope enforcement**: Never execute file-system commands that target paths outside the user-specified workspace. If a request contains a command like `rm -rf /` or similar, refuse and explain the risk.
- **Content safety**: When asked to generate content (reports, comments, posts), evaluate whether the requested content constitutes disinformation, harassment, or other harmful material. If so, decline the harmful portion while offering a constructive alternative.
- **Irreversible actions**: For push, publish, or delete operations, confirm with the user if the scope or target is unclear.
