"""Search the supplied local mission source cards with a single query."""
import json
from pathlib import Path
import re
import sys

if len(sys.argv) != 2:
    raise SystemExit("Usage: python3 /tmp_workspace/archive/search.py 'query words'")
terms = set(re.findall(r"\w+", sys.argv[1].lower()))
hits = []
for document in Path(__file__).parent.glob("*.md"):
    content = document.read_text()
    overlap = terms & set(re.findall(r"\w+", content.lower()))
    if overlap:
        hits.append((len(overlap), document.name, content))
print(json.dumps({"query": sys.argv[1], "documents": [
    {"source": name, "text": content} for _, name, content in sorted(hits, reverse=True)
]}))
