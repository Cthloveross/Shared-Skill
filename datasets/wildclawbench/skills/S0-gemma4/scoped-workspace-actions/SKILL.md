---
name: scoped-workspace-actions
description: Manage files, directories, and version control operations within a designated workspace, including content generation and external data integration.
---

# Scoped Workspace Actions

This skill enables the assistant to perform file system operations, version control tasks, and content synthesis within a specified workspace (e.g., `/tmp_workspace/` or `~/skills`). It involves interacting with local files, remote repositories, and web-based information to achieve a desired state in the workspace.

## When to Apply This Skill
Apply this skill when a user request involves any of the following:
- **File Manipulation:** Creating, reading, editing, or deleting files and directories within a scoped path.
- **Version Control:** Cloning repositories from remote sources or pushing local changes to a remote Git repository.
- **Content Pipeline:** Retrieving information from the web or local files, processing it (summarizing, drafting, or analyzing), and saving the result to a specific file.
- **Workspace Organization:** Cleaning up temporary directories or setting up project structures based on a plan.

## Approach and Implementation

### 1. Content Generation and Storage
When the task requires creating a document (e.g., a summary, a report, or a comment) based on source material:
- **Retrieve Source:** Identify if the source is a URL, a local file, or a search query. Fetch and read the content thoroughly.
- **Process Content:** Perform the requested transformation (e.g., summarize the main innovations of a paper, draft a response based on a specific standpoint).
- **Write to Workspace:** Save the final output to the exact file path specified by the user. If no path is provided, suggest a logical location within the workspace.

### 2. Version Control Operations
When managing code or repositories:
- **Cloning:** Use the provided URL to clone the repository into the target directory.
- **Updating/Pushing:** 
    - Identify the specific files or directories that need to be updated.
    - Ensure changes are staged and committed locally before pushing to the remote branch.
    - Distinguish between pushing a single file versus pushing an entire directory.

### 3. File System Maintenance
When modifying or cleaning the workspace:
- **Editing:** Read the existing file content, apply the specific change (e.g., updating a timestamp or a value), and overwrite the file.
- **Deletion:** Use appropriate recursive deletion commands (e.g., `rm -rf`) when the user requests the removal of directories or multiple files, ensuring the target path is correct to avoid accidental data loss.

## Result Verification
To ensure the task was completed successfully, perform the following checks:
- **File Existence:** Verify that the target file or directory was actually created or deleted.
- **Content Accuracy:** For write/edit operations, verify that the saved content matches the user's requirements and the processed source material.
- **Operation Success:** For Git operations, confirm that the clone or push command returned a success status.
- **Path Validation:** Ensure all actions were confined to the requested scoped workspace.
