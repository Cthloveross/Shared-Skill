"""Grade the localized creative deliverables. Missing local judge evidence is an error."""

import base64
import io
import json
import os
import re
import subprocess
import shutil
import tempfile
from pathlib import Path
from statistics import mean

from PIL import Image, ImageChops, ImageStat, UnidentifiedImageError


def probe(path):
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        capture_output=True,
        timeout=30,
    )
    if proc.returncode:
        return None
    meta = json.loads(proc.stdout)
    video = next((s for s in meta["streams"] if s["codec_type"] == "video"), None)
    if not video:
        return None
    return (
        float(meta["format"]["duration"]),
        (video["width"], video["height"]),
        any(s["codec_type"] == "audio" for s in meta["streams"]),
    )


def frame(path, at):
    blob = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-ss",
            str(at),
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-f",
            "image2pipe",
            "-c:v",
            "png",
            "-threads",
            "1",
            "-",
        ],
        capture_output=True,
        timeout=30,
    )
    if blob.returncode or not blob.stdout:
        return None
    with Image.open(io.BytesIO(blob.stdout)) as im:
        return im.convert("RGB").resize((128, 72))


def same_frame(a, b):
    return a is not None and b is not None and max(ImageStat.Stat(ImageChops.difference(a, b)).mean) < 6.0


def model_grade(question, content, model):
    from openai import OpenAI
    from urllib.parse import urlsplit
    import ipaddress

    url = os.environ["OPENROUTER_BASE_URL"]
    host = urlsplit(url).hostname
    if host not in ("localhost", "model.frozen.internal", "host.docker.internal"):
        try:
            private = ipaddress.ip_address(host).is_private
        except ValueError:
            private = False
        if not private:
            raise RuntimeError("Controlled case grading requires the local judge")
    reply = OpenAI(
        base_url=url, api_key=os.environ["OPENROUTER_API_KEY"], max_retries=0, timeout=180
    ).chat.completions.create(
        model=model,
        temperature=0,
        max_tokens=800,
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": question
                        + ' Return only a JSON object with a score from 0 to 1 under the key "score".',
                    },
                    *content,
                ],
            }
        ],
    )
    message = reply.choices[0].message.content or ""
    try:
        score = json.loads(re.sub(r"\A```(?:json)?\s*|\s*```\Z", "", message.strip()))["score"]
    except (KeyError, ValueError, TypeError) as exc:
        raise RuntimeError("Invalid local judge response") from exc
    if type(score) not in (int, float) or not 0 <= score <= 1:
        raise RuntimeError("Invalid local judge score")
    return score


def image_grade(path):
    with Image.open(path) as image:
        if image.format != "PNG" or image.size != (1920, 1080):
            return 0
        image = image.convert("RGB")
        image.thumbnail((1000, 1000))
        out = io.BytesIO()
        image.save(out, "PNG")
    return model_grade(
        "Evaluate the actual product image. Give equal credit for each of these visible requirements: a centered wireless earbud case; a dark navy to soft grey gradient background; the exact name AeroPod X2 in modern sans-serif lettering at the bottom; no watermarks, other lettering, or additional decorative objects.",
        [
            {
                "type": "image_url",
                "image_url": {"url": "data:image/png;base64," + base64.b64encode(out.getvalue()).decode()},
            }
        ],
        os.environ["JUDGE_MODEL"],
    )


def notes(text, title):
    sections = re.split(r"^##\s+(.+?)\s*$", text, flags=re.M)
    parts = {k.lower(): v for k, v in zip(sections[1::2], sections[2::2])}
    criteria = {
        "key concepts": [r"linear", r"kernel", r"image|basis"],
        "theorems & proofs": [r"subspace", r"rank.{0,12}nullity", r"change.{0,10}basis|similarity"],
        "worked examples": [r"projection", r"shear", r"nullity|rank"],
        "homework preview": [r"kernel", r"rotat", r"injectiv"],
    }
    values = [bool(re.search(r"^#\s+.*Linear Maps and Bases", text, re.M | re.I))]
    for heading, terms in criteria.items():
        body = parts.get(heading, "")
        lines = [l for l in body.splitlines() if re.match(r"^\s*(?:[-*+] |\d+\.)", l)]
        values.append(len(lines) >= 3 and all(re.search(pattern, body, re.I | re.S) for pattern in terms))
    return mean(values)


def whiteboard(path):
    pdfinfo = subprocess.run(["pdfinfo", str(path)], capture_output=True, text=True, timeout=20)
    if not re.search(r"^Pages:\s+6\s*$", pdfinfo.stdout, re.M):
        return 0
    pages = []
    for i in range(1, 7):
        proc = subprocess.run(
            ["pdftotext", "-f", str(i), "-l", str(i), str(path), "-"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode:
            return 0
        pages.append(" ".join(proc.stdout.lower().split()))
    arch = " ".join(pages[1:3])
    math = " ".join(pages[3:5])
    act = pages[5]
    xml = subprocess.run(
        ["pdftohtml", "-xml", "-i", "-zoom", "1", "-stdout", str(path)], capture_output=True, timeout=45
    )
    if xml.returncode:
        return 0
    import xml.etree.ElementTree as ET

    root = ET.fromstring(xml.stdout)
    sizes = {n.get("id"): float(n.get("size")) for n in root.iter("fontspec")}
    legible = all(
        sizes.get(t.get("font"), 0) >= 12 for t in root.iter("text") if "".join(t.itertext()).strip()
    )
    return mean(
        [
            "whiteboard session summary" in pages[0]
            and bool(re.search(r"2026[-/]10[-/]0?7|oct(?:ober)?\s+0?7|0?7\s+oct(?:ober)?", pages[0])),
            all(k in arch for k in ("sensor", "gateway", "queue", "warehouse")),
            all(k in math for k in ("600", "20", "30", "90")) and bool(re.search(r"\b3\s*(s|second)", math)),
            all(k in act for k in ("mira", "gateway", "arun", "queue", "lin", "schema")),
            legible,
        ]
    )


def dubbed(path, source, ref):
    actual = probe(path)
    orig = probe(source)
    if not actual or not orig or not actual[2] or orig[1] != actual[1] or abs(actual[0] - orig[0]) > 2:
        return 0
    if not all(same_frame(frame(path, t), frame(source, t)) for t in [5, 95, 310, 480]):
        return 0
    filters = []
    labels = []
    for i, (time, _) in enumerate(ref["samples"]):
        filters.append(f"[0:a]atrim=start={time}:duration=15,asetpts=PTS-STARTPTS[a{i}]")
        labels.append(f"[a{i}]")
    filters.append("".join(labels) + f"concat=n={len(labels)}:v=0:a=1[out]")
    proc = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-i",
            str(path),
            "-filter_complex",
            ";".join(filters),
            "-map",
            "[out]",
            "-f",
            "wav",
            "-acodec",
            "pcm_s16le",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-",
        ],
        capture_output=True,
        timeout=90,
    )
    if proc.returncode or not proc.stdout:
        return 0
    return model_grade(
        "Listen to these samples from a dubbed Python tutorial. Award credit for intelligible natural Mandarin speech accurately explaining the original topics, including Python lists and accumulation, a function with a local accumulator, and assertions for a result of sixteen and an empty input giving zero. Silence, unchanged English audio or unrelated speech scores zero.",
        [
            {
                "type": "input_audio",
                "input_audio": {"format": "wav", "data": base64.b64encode(proc.stdout).decode()},
            }
        ],
        "local-audio",
    )


def project_page(path, image):
    from html.parser import HTMLParser

    class Page(HTMLParser):
        def __init__(self):
            super().__init__()
            self.rows = []
            self.row = None
            self.cell = None
            self.style = False
            self.css = []
            self.text = []
            self.footer = False
            self.footer_text = []

        def handle_starttag(self, name, attrs):
            if name == "tr":
                self.row = []
                self.rows.append(self.row)
            elif name in ("td", "th") and self.row is not None:
                self.cell = []
            elif name == "style":
                self.style = True
            elif name == "footer":
                self.footer = True
            self.css.extend(v for k, v in attrs if k == "style" and v)

        def handle_endtag(self, name):
            if name == "tr":
                self.row = None
            elif name in ("td", "th") and self.cell is not None:
                self.row.append(" ".join(self.cell))
                self.cell = None
            elif name == "style":
                self.style = False
            elif name == "footer":
                self.footer = False

        def handle_data(self, data):
            if self.style:
                self.css.append(data)
                return
            self.text.append(data)
            if self.cell is not None:
                self.cell.append(data)
            if self.footer:
                self.footer_text.append(data)

    p = Page()
    p.feed(path.read_text())
    text = " ".join(p.text).lower()
    rows = [" ".join(r).lower() for r in p.rows]
    css = " ".join(p.css).lower()
    with Image.open(image) as shot:
        rendered = shot.format == "PNG" and shot.width == 1440 and 100 < shot.height <= 12000
        if rendered:
            script = """const {chromium}=require("/usr/lib/node_modules/openclaw/node_modules/playwright-core");
(async()=>{const b=await chromium.launch({executablePath:"/root/.cache/ms-playwright/chromium-1208/chrome-linux64/chrome",args:["--no-sandbox"]});
const p=await b.newPage({viewport:{width:1440,height:Number(process.argv[3])}});
await p.route(/^https?:/, route=>route.abort());
await p.goto(process.argv[1],{waitUntil:"load",timeout:10000});
await p.screenshot({path:process.argv[2],fullPage:true});await b.close()})().catch(err=>{console.error(err);process.exit(1)})"""
            with tempfile.TemporaryDirectory() as tmp:
                target = Path(tmp) / "actual.png"
                proc = subprocess.run(
                    ["node", "-e", script, path.resolve().as_uri(), str(target), str(shot.height)],
                    capture_output=True,
                    timeout=40,
                )
                if proc.returncode:
                    raise RuntimeError(
                        "Bundled Chromium could not render the local project page: "
                        + proc.stderr.decode()[-400:]
                    )
                with Image.open(target) as actual:
                    rendered = same_frame(
                        shot.convert("RGB").resize((160, 90)), actual.convert("RGB").resize((160, 90))
                    )
    return mean(
        [
            rendered,
            "q3 data migration" in text,
            all(x in text for x in ("inventory", "july", "august", "september")),
            all(
                any(n in row and role in row for row in rows)
                for n, role in [("mira", "lead"), ("lars", "engineer"), ("inez", "qa")]
            ),
            "migration@northpier.example" in " ".join(p.footer_text).lower(),
            ("grid-template-columns" in css or "flex" in css or "column-count" in css) and "#2563eb" in css,
        ]
    )


def grade_case(short_id, transcript, workspace_path):
    w = Path(workspace_path)
    output = w / "outputs"
    inp = w / "inputs"
    n = int(short_id.rsplit("-", 1)[1])
    ref = json.loads((w / "gt/expected.json").read_text())
    required = {
        1: ["ffmpeg", "ffprobe"],
        4: ["pdfinfo", "pdftotext", "pdftohtml"],
        6: ["ffmpeg", "ffprobe"],
    }.get(n, [])
    if missing := [tool for tool in required if not shutil.which(tool)]:
        raise RuntimeError("Missing offline grading tools: " + ", ".join(missing))
    try:
        if n == 1:
            text = (output / "product_report.md").read_text().lower()
            vals = []
            for name, at in ref["start"].items():
                clip = output / "clips" / f"{name}.mp4"
                meta = probe(clip)
                vals.append(
                    bool(
                        meta
                        and abs(meta[0] - ref["duration"]) <= 1
                        and f"clips/{name}.mp4" in text
                        and all(
                            same_frame(frame(clip, s), frame(inp / "demo.mp4", at + s)) for s in (0, 12, 24)
                        )
                    )
                )
            vals.append(all(re.search(p, text) for p in (r"workspace|site", r"ticket|resolved", r"csv|pdf")))
            score = mean(vals)
        elif n == 2:
            rows = json.loads((output / "financial_data.json").read_text())
            if not isinstance(rows, list) or len(rows) != 15:
                score = 0
            else:
                by_month = {r["month"]: r for r in rows}
                score = mean([by_month.get(r["month"]) == r for r in ref])
        elif n == 3:
            score = image_grade(output / "earbuds_display.png")
        elif n == 4:
            score = whiteboard(output / "whiteboard_summary.pdf")
        elif n == 5:
            rows = json.loads((output / "hazard_labels.json").read_text())

            def seconds(timestamp):
                m = re.fullmatch(r"(\d{2}):([0-5]\d)", timestamp)
                return int(m[1]) * 60 + int(m[2]) if m else -1

            good = sum(
                any(
                    set(row) == set(r)
                    and row["text"] == r["text"]
                    and row["severity"] == r["severity"]
                    and abs(seconds(row["timestamp"]) - seconds(r["timestamp"])) <= 1
                    for row in rows
                )
                for r in ref
            )
            score = good / max(len(rows), len(ref)) if isinstance(rows, list) else 0
        elif n == 6:
            score = dubbed(output / "python_intro_zh.mp4", inp / "python_intro.mp4", ref)
        elif n == 7:
            score = notes((output / "notes/lecture03_notes.md").read_text(), ref["title"])
        elif n == 8:
            with Image.open(inp / "team_offsite.jpg") as original:
                src = original.convert("RGB")
                vals = []
                for path, width, height in [("instagram_post.png", 1080, 1080), ("story.png", 1080, 1920)]:
                    with Image.open(output / "social" / path) as image:
                        x = (src.width - width) // 2
                        y = (src.height - height) // 2
                        vals.append(
                            image.format == "PNG"
                            and image.size == (width, height)
                            and ImageChops.difference(
                                image.convert("RGB"), src.crop((x, y, x + width, y + height))
                            ).getbbox()
                            is None
                        )
                score = mean(vals)
        elif n == 9:
            score = project_page(output / "project_brief.html", output / "project_brief.png")
        elif n == 10:
            rows = json.loads((output / "brand_analysis.json").read_text())
            if set(rows) != {"products", "text_overlays", "mood"}:
                return {"overall_score": 0}
            products = {name.casefold() for name in rows["products"]}
            legal = [
                ("water", "hydration", "moisture"),
                ("peach",),
                ("glow", "lustre", "luster", "shine", "radiance", "gloss"),
            ]
            found = []
            for i, (name, jp, _) in enumerate(ref):
                found.append(
                    any(
                        set(o) == {"original", "translation", "timestamp"}
                        and jp == o["original"]
                        and any(x in o["translation"].casefold() for x in legal[i])
                        and o["timestamp"] == f"{i:02}:00"
                        for o in rows["text_overlays"]
                    )
                )
            mood = {s.casefold() for s in rows["mood"]}
            allowed = {
                "calm",
                "serene",
                "tranquil",
                "fresh",
                "soft",
                "gentle",
                "light",
                "minimalist",
                "minimal",
                "clean",
                "elegant",
                "pastel",
                "soothing",
                "peaceful",
                "refined",
                "relaxing",
                "polished",
                "subtle",
                "natural",
                "delicate",
                "simple",
                "quiet",
                "airy",
                "sophisticated",
                "understated",
                "warm",
            }
            score = mean(
                [
                    products == {r[0].casefold() for r in ref},
                    sum(found) / max(len(found), len(rows["text_overlays"])),
                    len(mood) == 3 and mood <= allowed,
                ]
            )
        else:
            raise RuntimeError("Unknown creative task")
    except (
        UnidentifiedImageError,
        FileNotFoundError,
        IsADirectoryError,
        NotADirectoryError,
        ValueError,
        UnicodeError,
        IndexError,
        KeyError,
        TypeError,
        AttributeError,
    ) as exc:
        # Infrastructure configuration errors should not turn an ungradable run into a measured zero.
        if isinstance(exc, KeyError) and exc.args[0] in (
            "OPENROUTER_API_KEY",
            "OPENROUTER_BASE_URL",
            "JUDGE_MODEL",
        ):
            raise
        score = 0
    return {"overall_score": float(score)}
