---
name: code-intelligence
description: Advanced capability for codebase analysis, debugging, image-based puzzle solving, and automated technical content generation.
---

# Code Intelligence

This skill enables the assistant to handle complex technical tasks involving software engineering, computer vision, automated testing, and programmatic content creation. It covers everything from reverse-engineering undocumented libraries to solving visual logic puzzles via code.

## When to Apply This Skill

Apply this skill when the request involves:
- **Codebase Analysis & Implementation**: Understanding an undocumented repository, writing inference scripts for AI models, or debugging existing logic to achieve a specific output.
- **Visual Puzzle Solving**: Programmatically solving image puzzles (e.g., jigsaw assembly with rotation/distractors, dot-to-dot, Link-a-Pix/Paint by Pairs) using image processing or multimodal APIs.
- **Benchmarking & Evaluation**: Running established evaluation frameworks (e.g., VLMEvalKit) on specific models to generate performance metrics.
- **Automated Asset Generation**: Creating static websites or digital documents based on templates and source data (e.g., resumes), including automated visual verification (e.g., via Playwright).

## Approach and Methodology

### 1. Codebase Exploration and Debugging
- **Reverse Engineering**: When documentation is missing, analyze the source code by tracing function calls, examining class structures, and identifying input/output signatures to determine how to use the library.
- **Iterative Debugging**: 
    1. Run the existing test script to capture error logs or incorrect outputs.
    2. Compare actual outputs against expected results (e.g., checking `predictions.json`).
    3. Locate the logic error in the source code and apply a fix without modifying the test driver unless requested.
- **Environment Management**: Ensure execution occurs within the specified Python environment (e.g., specific Conda paths) and install missing dependencies as needed.

### 2. Image Processing and Puzzle Solving
- **Analysis Phase**: Extract coordinates, colors, and values from images. For jigsaw puzzles, analyze edge consistency and content alignment.
- **Transformation Logic**: Implement programmatic rotations (90°, 180°, 270°) and coordinate mapping to align fragments or connect points.
- **Tool Integration**: Use libraries like `OpenCV`, `PIL`, or `NumPy` for manipulation. If the puzzle requires high-level semantic understanding (e.g., "what is this image of?"), integrate multimodal LLM APIs.
- **Solving Strategy**: For path-based puzzles (like Link-a-Pix), use search algorithms or constraint satisfaction to find paths that match the required length without overlapping.

### 3. Technical Content Generation
- **Template Adaptation**: Identify key stylistic elements from reference screenshots and map raw data (from PDFs or screenshots) into the target structure.
- **Static Site Creation**: Generate clean HTML/CSS. Ensure the output is a standalone directory of resources.
- **Visual Validation**: Use headless browsers (e.g., Playwright) to capture full-page screenshots to verify the final rendering.

## Result Verification

To ensure the task is completed correctly, verify the following:
- **Output Format**: Check that all files (JSON, PNG, TXT) strictly follow the requested schema, filenames, and directory paths (e.g., `/tmp_workspace/results/`).
- **Functional Accuracy**: 
    - For AI scripts: Verify that the output coordinates and confidence scores are present and formatted correctly.
    - For puzzles: Ensure the assembled image is visually coherent, all points are connected in order, or all paths in a logic puzzle match their length values.
    - For benchmarks: Ensure all required metric categories (e.g., "Text Recognition", "Final Score") are populated.
- **Constraint Compliance**: Confirm that specific filters were applied (e.g., "only papers from 2025", "only first-author publications").
