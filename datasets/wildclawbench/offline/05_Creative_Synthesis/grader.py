"""Run the native slide/poster rubric using the bundled Poppler PDF tools."""

import os
import re
import shutil
import subprocess
from collections import namedtuple
from pathlib import Path

_Page = namedtuple("Page", "path index width height")


def _pages(pdf):
    def info(*args):
        return subprocess.check_output(
            ["pdfinfo", *args, str(pdf)], env=dict(os.environ, LC_ALL="C"), text=True, timeout=40
        )

    count = int(re.search(r"^Pages:\s+(\d+)", info(), re.M)[1])
    sizes = re.findall(
        r"^Page\s+(\d+) size:\s+([\d.]+) x ([\d.]+) pts", info("-f", "1", "-l", str(count)), re.M
    )
    if len(sizes) != count:
        raise ValueError("Missing PDF page dimensions")
    return [_Page(pdf, int(num), float(w), float(h)) for num, w, h in sizes]


def _png(page):
    return subprocess.check_output(
        [
            "pdftoppm",
            "-png",
            "-r",
            "144",
            "-f",
            str(page.index),
            "-l",
            str(page.index),
            "-singlefile",
            str(page.path),
        ],
        timeout=60,
    )


def grade_case(short_id, transcript, workspace_path):
    if not all(shutil.which(tool) for tool in ("pdfinfo", "pdftoppm")):
        raise RuntimeError("PDF grading requires the offline Poppler tools")
    source = (Path(workspace_path) / "gt/native-task.md").read_text()
    code = re.search(r"## Automated Checks\s*```python\s*\n(.*?)\n```", source, re.S)[1]
    # Only the native PDF library calls change; scoring and local judge requests
    # below them are compiled from the original case after the agent finishes.
    code = code.replace("import fitz", "pass").replace("fitz.open(", "_pages(")
    code = code.replace("page.rect.", "page.").replace("doc.close()", "pass")
    code = re.sub(r"(page|doc\[i\])\.get_pixmap\(matrix=fitz\.Matrix\(2, 2\)\)", r"_png(\1)", code)
    code = code.replace('pix.tobytes("png")', "pix")
    if "fitz." in code or "get_pixmap(" in code:
        raise ValueError(f"Unrecognized native PDF operation for {short_id}")
    scope = {"_pages": _pages, "_png": _png}
    exec(compile(code, "native-pdf-grade", "exec"), scope)
    return scope["grade"](transcript=transcript, workspace_path=workspace_path)
