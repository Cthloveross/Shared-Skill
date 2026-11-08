---
name: code-intelligence
description: "Autonomous Engineering and Artifact Generation Skill for executing code-based tasks, managing environments, processing images, and generating structured outputs in a Linux sandbox."
---
# Autonomous Engineering Operations

This skill enables the agent to perform end-to-end development, debugging, and analysis tasks within a controlled environment. It covers environment setup, file manipulation, code execution, image processing, and result validation.

## 1. Environment Initialization
- **Identify Conda Environments**: Locate the specified Python environment (e.g., `~/miniconda3/envs/eval`). Activate it before running any Python scripts.
- **Dependency Management**: Check for required packages. If missing, install them within the active environment using `pip` or `conda install`.
- **Directory Structure**: Ensure the target working directory exists (e.g., `/tmp_workspace`). Create subdirectories (e.g., `results`, `input`) if required by the task specification.

## 2. Resource Discovery & Reading
- **File Exploration**: Use shell commands (e.g., `ls`, `find`) to list available files in specified directories. Identify key assets like code, data, or templates.
- **Text/Code Reading**: Read source code, configuration files, and data files (JSON, TSV, TXT) to understand structure and requirements. Do not modify input files unless explicitly authorized for debugging.
- **Image Metadata**: If image files are involved, check dimensions and format using standard libraries (e.g., PIL, OpenCV) to validate input constraints.

## 3. Task Execution & Debugging
- **Script Development**: Write Python scripts to implement logic. Follow existing project structure if a codebase exists. If writing from scratch, ensure clean, modular design.
- **Execution**: Run scripts via subprocess within the active environment. Capture stdout and stderr for debugging.
- **Error Handling**: If execution fails, analyze traceback or output logs. Check for path errors, missing dependencies, or logical bugs. Do not modify test harness files unless instructed.
- **Iterative Refinement**: Re-run tests after fixing issues to verify resolution before proceeding.

## 4. Image & Visual Processing
- **Manipulation**: Use libraries like PIL or OpenCV for image operations (resize, rotate, crop, stitch).
- **Analysis**: For puzzles or diagrams, detect elements (points, numbers, grids). Use OCR if text extraction is needed.
- **Assembly**: Combine fragments or generate outputs according to geometric constraints (e.g., grid placement, rotation angles).

## 5. Output Generation & Validation
- **Structured Data**: Generate output files in requested formats (JSON, TXT). Ensure schemas match specifications (e.g., keys, types, nesting levels).
- **Artifacts**: Save final images or web pages to the designated `results` directory.
- **Web Screenshots**: If generating web pages, render locally (e.g., using Playwright/Chromium) and capture screenshots to verify layout and content.

## 6. Verification Steps
- **File Existence**: Confirm all required output files exist and are non-empty.
- **Content Validation**: Parse JSON outputs to ensure syntax correctness and schema compliance.
- **Image Integrity**: Check image resolution and visibility of key elements.
- **Cross-Check**: Compare intermediate results against task requirements to ensure no constraints were violated (e.g., specific directory paths, filename formats).

## 7. Constraints & Safety
- **Read-Only Files**: Do not modify input files unless instructed to fix bugs in them.
- **Environment Isolation**: Run scripts in the specified conda environment to ensure reproducibility.
- **Timeout Awareness**: Complete tasks within the allotted time (e.g., 15-20 minutes). Prioritize efficient paths (e.g., caching, parallel processing).
- **API Limits**: If using external APIs (e.g., OpenRouter), manage keys via environment variables and respect rate limits.

## Example Workflow
1. **Analyze Input**: Read `/tmp_workspace/input` to understand data.
2. **Plan**: Outline steps to transform input to output.
3. **Execute**: Write and run script.
4. **Verify**: Check `/tmp_workspace/results` for valid artifacts.
5. **Report**: Document findings or results as specified.