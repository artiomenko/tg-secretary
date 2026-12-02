"""Markdown files with YAML frontmatter and `## Section` blocks.

Format:
    ---\n<yaml>\n---\n<preamble>\n## Section A\n<body>\n## Section B\n<body>

- Frontmatter is optional; parsed/rendered with safe YAML (sort_keys=False, allow_unicode=True):
  mappings in block style, lists of scalars in flow style (`tags: [a, b]`).
  YAML timestamps are not resolved, so `updated: 2026-11-05` loads as the str
  '2026-11-05' and dumps back unquoted.
- Only level-2 headings (`## `) split sections; `###` stays inside the section body.
- Section order is preserved; unknown sections are preserved untouched on round-trip.
- render(parse(text)) must equal text for files produced by render() (stable round-trip).
- All IO is UTF-8 with "\n" newlines regardless of OS.
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

_TS_TAG = "tag:yaml.org,2002:timestamp"


def _no_timestamps(resolvers: dict) -> dict:
    return {k: [(tag, rx) for tag, rx in v if tag != _TS_TAG] for k, v in resolvers.items()}


class _Loader(yaml.SafeLoader):
    pass


class _Dumper(yaml.SafeDumper):
    pass


# Dates stay strings both ways (copies, so the yaml base classes are not mutated).
_Loader.yaml_implicit_resolvers = _no_timestamps(yaml.SafeLoader.yaml_implicit_resolvers)
_Dumper.yaml_implicit_resolvers = _no_timestamps(yaml.SafeDumper.yaml_implicit_resolvers)


def _represent_list(dumper: yaml.SafeDumper, data: list) -> yaml.Node:
    # Lists of scalars inline (`aliases: [Anya, Анна]`); mappings always block style.
    # (default_flow_style=None alone would render an all-scalar frontmatter as `{a: 1}`.)
    flat = all(not isinstance(x, (dict, list, tuple)) for x in data)
    return dumper.represent_sequence("tag:yaml.org,2002:seq", data, flow_style=flat)


_Dumper.add_representer(list, _represent_list)

# sync retry of os.replace on Windows sharing violations; total worst case 0.4 s (blocks the caller)
_REPLACE_RETRY_DELAYS = (0.02, 0.04, 0.06, 0.08, 0.1, 0.1)

_LEADING_BLANK = re.compile(r"\A(?:[ \t]*\n)+")


def _clean(text: str) -> str:
    """Drop surrounding blank lines (and trailing whitespace)."""
    return _LEADING_BLANK.sub("", (text or "").replace("\r\n", "\n").rstrip())


@dataclass
class MdDoc:
    meta: dict[str, Any] = field(default_factory=dict)
    preamble: str = ""                                   # text before first `## ` (stripped of surrounding blank lines)
    sections: dict[str, str] = field(default_factory=dict)  # heading -> body (no heading line, stripped)

    def get(self, name: str, default: str = "") -> str:
        return self.sections.get(name, default)

    def set(self, name: str, body: str) -> None:
        """Replace (or append at the end) a section body."""
        self.sections[name] = _clean(body)

    def bullets(self, name: str) -> list[str]:
        """Lines of a section that start with '- ' (returned without the '- ' prefix), continuation lines joined with '\\n'."""
        items: list[list[str]] = []
        current: list[str] | None = None
        for line in self.get(name).split("\n"):
            if line.startswith("- "):
                current = [line[2:]]
                items.append(current)
            elif current is not None and line[:1] in (" ", "\t") and line.strip():
                current.append(line.strip())
            else:
                current = None
        return ["\n".join(parts) for parts in items]


def parse(text: str) -> MdDoc:
    text = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("﻿")
    lines = text.split("\n")
    meta: dict[str, Any] = {}
    if lines and lines[0].rstrip() == "---":
        for i in range(1, len(lines)):
            if lines[i].rstrip() == "---":
                loaded = yaml.load("\n".join(lines[1:i]), Loader=_Loader)
                meta = loaded if isinstance(loaded, dict) else {}
                lines = lines[i + 1:]
                break

    preamble: list[str] = []
    sections: dict[str, list[str]] = {}
    target = preamble
    in_fence = False
    for line in lines:
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
        if not in_fence and line.startswith("## "):
            target = sections.setdefault(line[3:].strip(), [])
            if target:                      # duplicate heading: merge bodies
                target.append("")
            continue
        target.append(line)
    return MdDoc(meta=meta, preamble=_clean("\n".join(preamble)),
                 sections={k: _clean("\n".join(v)) for k, v in sections.items()})


def render(doc: MdDoc) -> str:
    """Frontmatter (if meta non-empty), preamble, then `## name\\n\\n<body>\\n\\n` per section; ends with a single '\\n'."""
    out: list[str] = []
    if doc.meta:
        dumped = yaml.dump(doc.meta, Dumper=_Dumper, sort_keys=False, allow_unicode=True,
                           default_flow_style=False, width=10**6)
        out.append(f"---\n{dumped}---\n")
    pre = _clean(doc.preamble)
    if pre:
        out.append(pre + "\n\n")
    for name, body in doc.sections.items():
        body = _clean(body)
        out.append(f"## {name}\n\n{body}\n\n" if body else f"## {name}\n\n")
    return "".join(out).rstrip("\n") + "\n"


def read_text(path: Path) -> str | None:
    """UTF-8 text or None if missing."""
    try:
        # universal newlines turn CRLF/CR into LF; utf-8-sig drops a BOM
        with open(path, "r", encoding="utf-8-sig") as f:
            return f.read()
    except FileNotFoundError:
        return None


def read(path: Path) -> MdDoc | None:
    """Parse a file; None if it does not exist."""
    text = read_text(path)
    return None if text is None else parse(text)


def write_atomic(path: Path, text: str) -> None:
    """Write `<path>.tmp` then os.replace() over path; creates parent dirs; UTF-8, '\\n' newlines."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text.replace("\r\n", "\n"))
        f.flush()
        os.fsync(f.fileno())
    for delay in (*_REPLACE_RETRY_DELAYS, None):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:          # Windows: target briefly held open by another process
            if delay is None:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                raise
            time.sleep(delay)


def write_doc(path: Path, doc: MdDoc) -> None:
    write_atomic(path, render(doc))


def append_text(path: Path, text: str) -> None:
    """Append (create parents/file if needed), UTF-8, '\\n' newlines, flush + os.fsync."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(text.replace("\r\n", "\n"))
        f.flush()
        os.fsync(f.fileno())
