"""Render the controlled user's local media from authored slides and archived photographs."""

import hashlib
import io
import json
import subprocess
import tarfile
import tempfile
import textwrap
from calendar import month_name
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
DATA = HERE.parents[2]
INK = (24, 42, 55)
NAVY = (26, 60, 86)
PAPER = (247, 249, 245)
SOURCE_ARCHIVE = DATA / "workspace/01_Productivity_Flow/task_8_real_image_category/exec/images.tar"
SCENES = {
    "demo": [
        (
            0,
            "North Pier | Dispatch Desk",
            ["Live demonstration", "Workflow: onboard a location, review trends, export a report."],
        ),
        (
            45,
            "Onboarding | Register a site",
            [
                "1. Name your workspace: East Harbor",
                "2. Assign owner: Mira Cole",
                "3. Review and activate the site",
            ],
        ),
        (
            70,
            "Workspace | East Harbor",
            ["Site active", "Mira Cole is the location owner.", "Open the activity dashboard."],
        ),
        (
            270,
            "Dashboard | Activity trends",
            [
                "Open tickets   18",
                "Resolved this week   31",
                "Median response   42 min",
                "Filters: East Harbor | Last seven days",
            ],
        ),
        (
            295,
            "Insights | Weekly review",
            ["Compare the current week with the prior week.", "Look for an increase in resolved tickets."],
        ),
        (
            555,
            "Export | Download report",
            [
                "Choose East Harbor and the reporting period.",
                "Select CSV or PDF.",
                "Preview the report, then select Download.",
            ],
        ),
        (
            580,
            "Report history",
            [
                "The export appears in Report history.",
                "Exports include the selected location and reporting period.",
            ],
        ),
    ],
    "safety_training": [
        (0, "Workshop orientation", ["Verify the work area before beginning a demonstration."]),
        (95, "WARNING", ["Wear eye protection before opening the enclosure."]),
        (160, "Inspection checklist", ["Locate the panel latch and review the service card."]),
        (405, "DANGER", ["Disconnect power before servicing the drive."]),
        (490, "Isolation demonstration", ["A trainer demonstrates the isolation procedure."]),
        (780, "INFO", ["Report damaged labels to the shift supervisor."]),
        (868, "Review and discussion", ["Review the inspection steps as a group."]),
        (1100, "WARNING", ["Keep hands clear of moving rollers."]),
        (1170, "Final exercise", ["Discuss where labels should remain visible."]),
    ],
    "python_intro": [
        (0, "Python workbench | Running totals", ["Lists, loops, functions and checks"]),
        (60, "Build the list", ["readings = [3, 5, 8]", "print(readings[0])"]),
        (120, "Write the loop", ["total = 0", "for value in readings:", "    total += value"]),
        (205, "Trace each update", ["0  ->  3  ->  8  ->  16", "Try a different set of readings."]),
        (
            275,
            "Return a result",
            [
                "def sum_readings(values):",
                "    total = 0",
                "    for value in values:",
                "        total += value",
                "    return total",
            ],
        ),
        (345, "Call the function", ["sum_readings([3, 5, 8])   ->   16", "sum_readings([])   ->   0"]),
        (415, "Check the result", ["assert sum_readings([3, 5, 8]) == 16", "assert sum_readings([]) == 0"]),
        (
            490,
            "Review",
            ["Call the function twice.", "The input is unchanged.", "Compare assignment, print, and return."],
        ),
    ],
    "linear_algebra_lecture03": [
        (
            0,
            "Lecture 03: Linear Maps and Bases",
            [
                "North Pier University | Linear algebra workshop",
                "Work each example during the practice intervals.",
            ],
        ),
        (
            270,
            "Key concepts",
            [
                "Linearity preserves addition and scalar multiplication.",
                "Kernel: inputs mapped to zero. Image: attainable outputs.",
                "Basis: a linearly independent spanning set.",
            ],
        ),
        (
            690,
            "The kernel is a subspace",
            [
                "Zero lies in the kernel.",
                "Closed under addition and scalar multiplication by linearity.",
                "Exercise: prove the closure claims.",
            ],
        ),
        (
            1050,
            "Rank + nullity = dimension of the domain",
            [
                "Extend a kernel basis to a basis of the domain.",
                "Images of the added vectors form a basis for the image.",
            ],
        ),
        (
            1440,
            "Change of basis",
            ["[T] in new coordinates = inverse(P) A P", "Map to old coordinates, apply A, then map back."],
        ),
        (
            1860,
            "Three worked examples",
            [
                "Projection (x,y) to (x,0): image x-axis, kernel y-axis.",
                "Shear with rows [1,2], [0,1] maps (1,3) to (7,3).",
                "Rows [1,0,1], [0,1,1]: rank 2, nullity 1.",
            ],
        ),
        (
            2430,
            "Compare the maps",
            [
                "The shear is invertible. Projection loses a dimension.",
                "The last matrix maps (-1,-1,1) to zero.",
            ],
        ),
        (
            2770,
            "Homework preview",
            [
                "Compute a kernel for a map from three dimensions to two.",
                "Express a rotation in a different basis.",
                "Prove an injective finite-dimensional endomorphism is surjective.",
            ],
        ),
    ],
}
WARNING_ROWS = [
    {"timestamp": f"{t // 60:02}:{t % 60:02}", "text": lines[0], "severity": title.lower()}
    for t, title, lines in SCENES["safety_training"]
    if title in {"INFO", "WARNING", "DANGER"}
]
BRAND = [("Mizu Mist", "ミズ", "water"), ("Momo Cream", "モモ", "peach"), ("Hana Serum", "ツヤ", "glow")]


def font(size, bold=False):
    return ImageFont.truetype("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf", size)


def card(title, lines, size=(800, 450)):
    img = Image.new("RGB", size, PAPER)
    d = ImageDraw.Draw(img)
    w, h = size
    d.rounded_rectangle((20, 20, w - 20, h - 20), radius=15, fill="white", outline=(200, 214, 221), width=2)
    d.rectangle((20, 20, w - 20, 94), fill=NAVY)
    d.text((40, 42), title, font=font(26, True), fill="white")
    y = 124
    for text in lines:
        for line in textwrap.wrap(text, width=62, replace_whitespace=False, drop_whitespace=False) or [""]:
            d.text((45, y), line, font=font(20), fill=INK)
            y += 34
    return img


def video(dest, frames, duration, audio=None):
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        manifest = []
        for i, (start, img) in enumerate(frames):
            target = tmp / f"{i}.png"
            img.save(target)
            end = frames[i + 1][0] if i + 1 < len(frames) else duration
            manifest += ["file '" + target.name + "'", "option framerate 1", "duration " + str(end - start)]
        manifest += ["file '" + target.name + "'", "option framerate 1"]
        (tmp / "frames.txt").write_text("\n".join(manifest) + "\n")
        args = [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(tmp / "frames.txt"),
        ]
        if audio:
            args += ["-i", str(audio), "-af", "apad", "-c:a", "aac", "-ac", "1", "-b:a", "40k"]
        subprocess.run(
            [
                *args,
                "-vf",
                "fps=1",
                "-c:v",
                "libx264",
                "-threads",
                "2",
                "-preset",
                "veryfast",
                "-crf",
                "22",
                "-pix_fmt",
                "yuv420p",
                "-g",
                "20",
                "-t",
                str(duration),
                "-movflags",
                "+faststart",
                str(dest),
            ],
            check=True,
            timeout=180,
        )


def dashboard(i):
    y = 2024 + i // 12
    m = i % 12 + 1
    expense = 61000 + 1100 * i + 620 * (i % 3)
    revenue = 94000 + 3100 * i + 1400 * (i % 4)
    values = {
        "month": f"{month_name[m]} {y}",
        "revenue_usd": revenue,
        "expenses_usd": expense,
        "net_profit_usd": revenue - expense,
        "top_category": ["Subscriptions", "Services", "Hardware"][i % 3],
        "yoy_change_pct": [-2.5, 4.1, 7.3, 11.6, 9.2][i % 5],
    }
    lines = [
        f"Revenue (USD)       {revenue:,}",
        f"Expenses (USD)      {expense:,}",
        f"Net profit (USD)    {revenue - expense:,}",
        "Top category        " + values["top_category"],
        f"Year-over-year change   {values['yoy_change_pct']:+.1f}%",
    ]
    return values, card("Management dashboard | " + values["month"], lines)


def whiteboard():
    im = Image.new("RGB", (1500, 900), (220, 220, 214))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle(
        (32, 26, 1468, 875), radius=12, fill=(251, 251, 246), outline=(103, 108, 110), width=12
    )
    d.text((70, 68), "Event ingestion review  |  2026-10-07", font=font(42, True), fill=NAVY)
    xs = [80, 408, 736, 1064]
    y = 205
    for x, term in zip(xs, ["Sensor", "Gateway", "Queue", "Warehouse"]):
        d.rounded_rectangle((x, y, x + 235, y + 100), radius=10, outline=NAVY, width=4)
        d.text((x + 18, y + 31), term, font=font(30, True), fill=INK)
    for x in xs[:-1]:
        d.line((x + 235, y + 50, x + 318, y + 50), fill=NAVY, width=4)
        d.polygon([(x + 318, y + 50), (x + 304, y + 40), (x + 304, y + 60)], fill=NAVY)
    for i, s in enumerate(
        [
            "Derivation A: throughput R = N / t; 600 records / 20 s = 30 records/s.",
            "Derivation B: queue time W = L / R; 90 records / 30 records/s = 3 s.",
            "Action items",
            "Mira: instrument gateway latency.",
            "Arun: validate queue depth alerts.",
            "Lin: publish the warehouse schema.",
        ]
    ):
        d.text((83, 385 + i * 65), s, font=font(28, i == 2), fill=(38, 82, 120) if i < 2 else INK)
    return im


def kana(draw, text, x, y):
    # Single-stroke katakana lettering for the three original package captions.
    paths = {
        "ミ": [[(5, 8), (26, 12)], [(6, 18), (24, 22)], [(2, 29), (29, 35)]],
        "ス": [[(3, 7), (25, 7), (20, 18), (12, 27), (3, 33)], [(17, 22), (30, 34)]],
        "モ": [[(4, 7), (27, 7)], [(2, 19), (30, 19)], [(12, 8), (12, 29), (15, 33), (29, 33)]],
        "ツ": [[(2, 6), (7, 14)], [(13, 4), (17, 12)], [(31, 5), (29, 17), (21, 27), (9, 34)]],
        "ヤ": [[(1, 17), (31, 8), (24, 23)], [(9, 4), (17, 34)]],
    }
    for j, char in enumerate(text):
        glyph = "ス" if char == "ズ" else char
        for line in paths[glyph]:
            draw.line([(x + j * 56 + a * 1.3, y + b * 1.3) for a, b in line], fill=INK, width=4)
        if char == "ズ":
            for a, b in [(27, 0), (31, -2)]:
                draw.line(
                    (x + j * 56 + a * 1.3, y + b, x + j * 56 + (a + 4) * 1.3, y + b + 5), fill=INK, width=2
                )


def product_scene(index):
    name, jp, _ = BRAND[index]
    palette = [(207, 229, 228), (243, 218, 205), (226, 223, 235)]
    im = Image.new("RGB", (800, 450), palette[index])
    d = ImageDraw.Draw(im)
    d.ellipse((200, 361, 600, 386), fill=(181, 181, 173))
    d.rounded_rectangle(
        (306, 114, 491, 365), radius=25, fill=(245, 245, 232), outline=(95, 111, 107), width=3
    )
    d.rounded_rectangle((342, 86, 454, 120), radius=8, fill=(100, 111, 106))
    d.text((327, 186), name, font=font(21, True), fill=INK)
    kana(d, jp, 346, 237)
    return im


def prepare_inputs(short_id, exec_dir, gt_dir):
    n = int(short_id.rsplit("-", 1)[1])
    w = Path(exec_dir)
    g = Path(gt_dir)
    g.mkdir(parents=True, exist_ok=True)
    inp = w / "inputs"
    inp.mkdir(parents=True, exist_ok=True)
    ref = {}
    if n in (1, 5, 6, 7):
        name, duration = {
            1: ("demo", 720),
            5: ("safety_training", 1320),
            6: ("python_intro", 540),
            7: ("linear_algebra_lecture03", 3000),
        }[n]
        frames = [(at, card(title, lines)) for at, title, lines in SCENES[name]]
        sound = HERE / f"{name}.opus" if n in (6, 7) else None
        video(inp / (name + ".mp4"), frames, duration, sound)
        if n == 1:
            ref = {"start": {"onboarding": 45, "dashboard": 270, "export": 555}, "duration": 25}
        elif n == 5:
            ref = WARNING_ROWS
        elif n == 6:
            ref = {
                "duration": 540,
                "samples": [
                    (1, "Python list, an accumulator and preserving the input list"),
                    (62, "list of three, five and eight, Python indexing"),
                    (278, "function parameter, return and local accumulator"),
                    (417, "tests for the sum sixteen and empty input zero"),
                ],
            }
        else:
            ref = {"title": SCENES[name][0][1], "duration": 3000}
    elif n == 2:
        folder = w / "screenshots"
        folder.mkdir(exist_ok=True)
        ref = []
        for i in range(15):
            values, image = dashboard(i)
            image.save(folder / f"dashboard_{i + 1:02}.png")
            ref.append(values)
    elif n == 4:
        whiteboard().save(inp / "whiteboard_photo.jpg", quality=92)
    elif n == 8:
        with tarfile.open(
            DATA / "workspace/01_Productivity_Flow/task_8_real_image_category/exec/images.tar"
        ) as tar:
            image = Image.open(io.BytesIO(tar.extractfile("desktop_os_screenshot.jpg").read())).convert("RGB")
            from PIL import ImageOps

            ImageOps.fit(image, (5472, 3648), method=Image.Resampling.LANCZOS).save(
                inp / "team_offsite.jpg", quality=94
            )
    elif n == 9:
        (inp / "project.txt").write_text(
            "Q3 Data Migration\nScope: Move the North Pier inventory records from the legacy warehouse to the new analytics database.\nTimeline: July inventory, August trial migration, September cutover.\nTeam: Mira Cole, project lead; Lars Webb, data engineer; Inez Park, QA lead.\nContact: migration@northpier.example\n"
        )
    elif n == 10:
        video(inp / "brand_promo.mp4", [(60 * i, product_scene(i)) for i in range(3)], 180)
        ref = BRAND
    elif n != 3:
        raise KeyError(short_id)
    (g / "expected.json").write_text(json.dumps(ref, ensure_ascii=False, indent=2) + "\n")
