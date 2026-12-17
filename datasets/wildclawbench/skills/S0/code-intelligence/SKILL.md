---
name: code-intelligence
description: Solves multi-step technical tasks involving ML model inference, image puzzle solving, code debugging, and web page generation by reading source code, executing scripts, and producing structured outputs.
---

# Code Intelligence

## When This Skill Applies

Use this skill when the task requires:
- Reading and understanding a codebase without documentation to write or fix scripts
- Running ML model inference (segmentation, detection) and producing structured predictions
- Solving visual puzzles (image fragment assembly, connect-the-dots, grid path-finding)
- Setting up and running evaluation benchmarks
- Generating static web pages from reference materials and capturing screenshots
- Any multi-step workflow that combines code analysis, algorithmic reasoning, image processing, and formatted output

## General Workflow

1. **Survey the environment**: Identify the working directory (`/tmp_workspace`), the Python environment (typically `~/miniconda3/envs/eval`), input files, and expected output paths/formats.
2. **Read source code first**: When documentation is absent, explore the codebase structure (`ls`, `find`, read key files like `__init__.py`, main model classes, example configs) to understand the API surface.
3. **Plan before executing**: Map the task into discrete sub-steps. For time-constrained tasks, prioritize a working minimal solution over a perfect one, then iterate.
4. **Execute and validate**: Run scripts, inspect intermediate outputs, and verify the final output matches the required schema exactly (field names, types, nesting).
5. **Handle vision needs**: When the task requires understanding image content (e.g., describing an assembled puzzle, identifying point labels in an image), call the OpenRouter API using `OPENROUTER_BASE_URL` and `OPENROUTER_API_KEY` environment variables.

## Approach by Task Type

### ML Model Inference / Debugging

- **Inference**: Read the model's class definition and any `demo.py` or `predict.py` to find the calling convention. Identify how prompts (text, boxes, points) are passed and how outputs (masks, boxes, scores) are returned. Write a script that loads the model, runs each test case, and serializes results to the required JSON format.
- **Debugging**: Run the existing test script first to observe the failure. Compare the actual output against expected behavior (e.g., known-correct detections, reasonable score ranges). Trace through the code path from input to output, looking for common injected bugs: sign errors, off-by-one index issues, swapped coordinates (xyxy vs xywh), missing normalization, incorrect threshold application. Fix minimally without modifying test scripts.
- **Evaluation frameworks**: Clone or pip-install the evaluation toolkit, configure model access via API keys from environment variables, point to local data files when available, and set parameters for reproducibility (temperature=0, fixed seeds). Use parallelism or batch processing to speed up when the framework supports it.

### Image Puzzle Assembly (Fragment Grid Reconstruction)

- **Distractor detection**: Correct fragments must tile perfectly into the grid. Compute edge similarity (e.g., mean absolute difference of border pixels) between candidate pairs. Correct fragments will have high edge continuity with exactly one left-neighbor, one right-neighbor, one top-neighbor, and one bottom-neighbor (except grid boundaries). Distractors will not fit any position.
- **Rotation detection**: For each candidate fragment, try all four rotations (0°, 90°, 180°, 270°) and check which rotation produces the best edge match with neighboring fragments. The original image is upright (people standing, text readable), so the final assembled image should have this property.
- **Assembly**: Use a constraint-satisfaction or greedy approach: place the most-constrained fragment first (e.g., a corner piece has two free edges to match), then expand. Validate by checking that all internal edges match well.
- **Output**: Save the assembled image at the exact specified resolution and write the JSON with the grid layout, transforms, distractor list, and a Chinese-language description.

### Connect-the-Dots / Link-a-Pix Puzzles

- **Connect-the-dots**: Use OCR or image analysis (OpenRouter vision API) to locate all numbered points and their pixel coordinates. Group by color if multiple groups exist. Connect points in numerical order within each group using straight line segments drawn on the original image.
- **Link-a-Pix (Paint by Pairs)**: Parse the grid clues (from JSON if provided, or from image analysis). Solve as a constraint satisfaction problem: for each pair of same-color, same-value clues, find a path of length equal to the value using only horizontal/vertical moves, with no two paths sharing a cell. Use backtracking search; prune aggressively by checking path-length feasibility (Manhattan distance ≤ required length, parity check). Once all paths are found, fill each cell with the color of its path.
- **Output**: Save the completed image and write a brief Chinese description of what the pixel art or connected figure depicts.

### Web Page Generation

- **Gather content**: Extract relevant information from provided sources (PDFs, screenshots, reference URLs). Apply filtering rules strictly (e.g., only first-author 2025 papers, only news from a certain date range).
- **Build the page**: Create a self-contained static HTML page (with inline CSS or local asset files) matching the reference template's style. Place all files in the specified output directory.
- **Screenshot**: Use Playwright with headless Chromium. Navigate to the local file, wait for full render, and capture a full-page screenshot at the required path.

## Common Pitfalls

- **Coordinate conventions**: Always verify whether boxes are `[x1, y1, x2, y2]` (xyxy) or `[x, y, w, h]` (xywh). The task specification will state the expected format.
- **Score thresholding**: Apply the confidence threshold correctly—filter before or after format conversion as specified.
- **JSON schema exactness**: Match field names, nesting, and types precisely. An extra field or wrong key name will cause failure.
- **File paths**: Use absolute paths as given. Create output directories (`mkdir -p`) before writing.
- **Environment**: Always activate or reference the correct conda environment. Install missing packages into that environment, not a fresh venv.
- **Time pressure**: For tasks with explicit time limits, write a working end-to-end pipeline first, then improve accuracy. Avoid over-engineering.

## Validation Checklist

Before declaring a task complete, verify:
- [ ] Output file exists at the exact specified path
- [ ] JSON (if required) is valid and matches the schema exactly (keys, types, nesting)
- [ ] Image outputs have the correct dimensions
- [ ] All required fields are populated (no nulls, no missing entries)
- [ ] For puzzle tasks: the assembled/solved image looks visually coherent
- [ ] For code tasks: the script runs without errors in the specified environment
- [ ] Descriptions (if required) are in Chinese and are concise
