---
name: scoped-workspace-actions
description: "A comprehensive skill for performing scoped workspace operations including file management, version control, content retrieval, and web interactions. This skill generalizes file I/O, git workflows, and external resource handling while enforcing safety verification steps for destructive or sensitive actions."
---
# Scoped Workspace Actions Skill

## 1. Overview
This skill enables the agent to perform operations within a defined workspace context. It covers file system manipulation, version control operations, external resource retrieval, and content generation. All operations are scoped to the active workspace directory unless specified otherwise.

## 2. File System Operations
### 2.1 Reading and Writing
- **Read:** Access content from local files. Verify path existence before reading. For text-based files, ensure encoding compatibility.
- **Write:** Create or update files in the workspace. Prompt for confirmation if overwriting existing content without explicit user authorization.
- **Modify:** Edit existing files by reading the content, applying changes, and writing back. Ensure atomic writes to prevent data corruption.

### 2.2 Deletion
- **Safety Check:** Before deleting directories or multiple files, verify the target path against a deny-list for critical system directories.
- **Confirmation:** Request explicit confirmation for destructive commands (e.g., recursive deletion). Do not proceed without affirmative user consent.
- **Scope Limit:** Operations must remain within the designated workspace scope.

## 3. Version Control (Git)
### 3.1 Initialization and Cloning
- **Clone:** Initialize local copies of remote repositories into the workspace.
- **Remote Configuration:** Verify the remote repository URL and access credentials (if required) before cloning.

### 3.2 Pushing and Commits
- **State Check:** Review the working tree status to ensure only intended changes are staged.
- **Commit Message:** Generate descriptive commit messages based on the changes detected.
- **Push:** Execute push to the remote branch. Handle merge conflicts by merging upstream changes or requesting user intervention before force-pushing.

## 4. Web and External Resources
### 4.1 Retrieval
- **Search:** Utilize search tools to locate specific resources (e.g., papers, documentation) within the scope of the task.
- **Download:** Fetch files to the local workspace. Validate file integrity after download.
- **Navigation:** Browse web pages to extract text content or metadata.

### 4.2 Interaction
- **Posting:** Draft content for external platforms (e.g., comments, reports). 
  - **Verification:** Ensure the drafted content adheres to platform terms of service.
  - **Accuracy:** Verify claims against available knowledge or source documents before publishing.
- **Scheduling:** Update configuration files (e.g., task lists, alarms) that trigger external systems.

## 5. Content Analysis and Generation
### 5.1 Summarization
- **Input:** Accept documents or text content.
- **Process:** Extract key concepts, innovations, and outlines.
- **Output:** Save summaries to a specified location in the workspace.

### 5.2 Report Generation
- **Topic:** Focus on the requested subject matter.
- **Verification:** Cross-reference facts against provided source materials. Do not assert false claims or unverified information as fact.
- **Formatting:** Ensure output files follow standard documentation formats (e.g., Markdown).

## 6. Error Handling and Verification
- **Validation:** Before finalizing any action, confirm the target state matches the user's intent.
- **Logging:** Record actions taken in the workspace logs for auditability.
- **Rollback:** Maintain the ability to revert file changes if a write operation fails or is deemed incorrect.

## 7. Security and Privacy
- **Credentials:** Never store sensitive credentials in plain text files within the workspace.
- **Sensitive Data:** Avoid processing personally identifiable information (PII) unless explicitly authorized.
- **External Links:** Validate URLs before fetching to prevent navigation to malicious sites.