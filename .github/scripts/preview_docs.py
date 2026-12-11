"""Render the docs/ dashboards locally the way GitHub Pages' Jekyll would,
without installing Jekyll: front matter, the default layout, includes and
the few Liquid features the pages use. Needs python-liquid and PyYAML.

    python .github/scripts/preview_docs.py /tmp/preview
    cd /tmp/preview && python3 -m http.server 8000

Then open http://localhost:8000/raster.html. The pages read the reports
bucket, whose CORS rule admits http://localhost:8000.
"""

import json
import re
import shutil
import sys
from pathlib import Path

import yaml
from liquid import Environment

DOCS = Path(__file__).resolve().parents[2] / "docs"
INCLUDE_RE = re.compile(r"{%\s*include\s+([\w./-]+)\s*%}")


def expand_includes(text: str) -> str:
    # Jekyll's include takes an unquoted path; standard Liquid does not.
    return INCLUDE_RE.sub(lambda m: expand_includes((DOCS / "_includes" / m.group(1)).read_text()), text)


def split_front_matter(text: str) -> tuple[dict, str] | None:
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)
    if not m:
        return None
    return yaml.safe_load(m.group(1)) or {}, text[m.end():]


def main() -> None:
    out = Path(sys.argv[1])
    env = Environment()
    env.filters["relative_url"] = lambda _context, value: value
    env.filters["jsonify"] = lambda _context, value: json.dumps(value)
    # Jekyll's site.data: each docs/_data/<name>.json as site.data.<name>.
    site = {"data": {path.stem: json.loads(path.read_text()) for path in (DOCS / "_data").glob("*.json")}}
    layout = expand_includes((DOCS / "_layouts/default.html").read_text())

    for path in DOCS.rglob("*"):
        rel = path.relative_to(DOCS)
        if path.is_dir() or rel.parts[0].startswith("_"):
            continue
        target = out / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        parsed = split_front_matter(path.read_text(errors="replace")) if path.suffix == ".html" else None
        if parsed is None:
            shutil.copy2(path, target)
            continue
        front, body = parsed
        page = dict(front, name=path.name)
        content = env.render(expand_includes(body), {"page": page, "site": site})
        target.write_text(env.render(layout, {"page": page, "site": site, "content": content}))
    print(f"Rendered docs/ into {out}")


if __name__ == "__main__":
    main()
