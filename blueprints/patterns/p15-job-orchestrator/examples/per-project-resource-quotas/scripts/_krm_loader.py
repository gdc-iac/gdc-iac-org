# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Zero-dependency KRM JSON + Multi-Document YAML loader for Shift-Left CI Scripts.

Uses PyYAML when installed, and falls back to a deterministic Python stdlib parser
covering standard KRM manifests (mappings, sequences, inline lists/dicts, quoted
scalars, numbers, booleans, and `---` document separators) so CI validators run
cleanly in minimal Cloud Workstation or air-gapped CI runner containers.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def _strip_comment(line: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx]
    return line


def _parse_scalar(raw: str) -> Any:
    s = raw.strip()
    if s in ("", "null", "~", "None"):
        return None
    if s == "true":
        return True
    if s == "false":
        return False
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        return s[1:-1]
    if (s.startswith("[") and s.endswith("]")) or (s.startswith("{") and s.endswith("}")):
        try:
            return json.loads(s)
        except Exception:
            if s.startswith("[") and s.endswith("]"):
                inner = s[1:-1].strip()
                return [_parse_scalar(p) for p in inner.split(",") if p.strip()]
            return s
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s)
    except ValueError:
        return s


def _parse_block(lines: list[tuple[int, str]], start: int, base_indent: int) -> tuple[Any, int]:
    if start >= len(lines):
        return None, start
    _, first_text = lines[start]
    if first_text.startswith("- ") or first_text == "-":
        items: list[Any] = []
        i = start
        while i < len(lines):
            indent, text = lines[i]
            if indent < base_indent:
                break
            if indent != base_indent or not (text.startswith("- ") or text == "-"):
                break
            rest = text[2:].strip() if text.startswith("- ") else ""
            i += 1
            if not rest:
                if i < len(lines) and lines[i][0] > base_indent:
                    val, i = _parse_block(lines, i, lines[i][0])
                    items.append(val)
                else:
                    items.append(None)
            elif ":" in rest and not rest.startswith(('"', "'")):
                k, _, v_raw = rest.partition(":")
                item_dict: dict[str, Any] = {}
                v_raw = v_raw.strip()
                if v_raw:
                    item_dict[k.strip()] = _parse_scalar(v_raw)
                elif i < len(lines) and lines[i][0] > base_indent + 2:
                    val, i = _parse_block(lines, i, lines[i][0])
                    item_dict[k.strip()] = val
                else:
                    item_dict[k.strip()] = None
                if i < len(lines) and lines[i][0] > base_indent:
                    extra, i = _parse_block(lines, i, lines[i][0])
                    if isinstance(extra, dict):
                        item_dict.update(extra)
                items.append(item_dict)
            else:
                items.append(_parse_scalar(rest))
        return items, i

    mapping: dict[str, Any] = {}
    i = start
    while i < len(lines):
        indent, text = lines[i]
        if indent < base_indent:
            break
        if indent > base_indent:
            break
        if text.startswith("- ") or ":" not in text:
            break
        k, _, v_raw = text.partition(":")
        key = k.strip().strip('"').strip("'")
        v_raw = v_raw.strip()
        i += 1
        if v_raw in ("|", ">", "|-", ">-"):
            block_lines: list[str] = []
            block_indent = lines[i][0] if i < len(lines) else base_indent + 2
            while i < len(lines) and lines[i][0] >= block_indent:
                block_lines.append(" " * (lines[i][0] - block_indent) + lines[i][1])
                i += 1
            mapping[key] = "\n".join(block_lines)
        elif v_raw:
            mapping[key] = _parse_scalar(v_raw)
        elif i < len(lines) and lines[i][0] > base_indent:
            val, i = _parse_block(lines, i, lines[i][0])
            mapping[key] = val
        else:
            mapping[key] = None
    return mapping, i


def _stdlib_load_yaml_docs(text: str) -> list[dict[str, Any]]:
    docs: list[dict[str, Any]] = []
    chunks = text.split("\n---")
    for idx, chunk in enumerate(chunks):
        if idx == 0 and chunk.lstrip().startswith("---"):
            chunk = chunk.lstrip()[3:]
        parsed_lines: list[tuple[int, str]] = []
        for raw in chunk.splitlines():
            cleaned = _strip_comment(raw).rstrip()
            if not cleaned.strip():
                continue
            indent = len(cleaned) - len(cleaned.lstrip(" "))
            parsed_lines.append((indent, cleaned.strip()))
        if not parsed_lines:
            continue
        doc, _ = _parse_block(parsed_lines, 0, parsed_lines[0][0])
        if isinstance(doc, dict):
            docs.append(doc)
    return docs


def load_krm_documents(text: str) -> list[dict[str, Any]]:
    """Parse JSON or multi-document YAML text into a list of KRM dicts."""
    stripped = text.strip()
    if not stripped:
        return []
    if stripped.startswith("{") or stripped.startswith("["):
        loaded = json.loads(stripped)
        if isinstance(loaded, list):
            return [d for d in loaded if isinstance(d, dict)]
        return [loaded] if isinstance(loaded, dict) else []
    try:
        import yaml  # type: ignore

        return [d for d in yaml.safe_load_all(text) if isinstance(d, dict)]
    except ImportError:
        return _stdlib_load_yaml_docs(text)


def load_krm_files(paths: list[Path]) -> list[tuple[Path, dict[str, Any]]]:
    """Load all KRM documents across the provided file or directory paths."""
    out: list[tuple[Path, dict[str, Any]]] = []
    for p in paths:
        if p.is_dir():
            for child in sorted(p.rglob("*")):
                if child.is_file() and child.suffix.lower() in (".yaml", ".yml", ".json"):
                    for doc in load_krm_documents(child.read_text(encoding="utf-8")):
                        out.append((child, doc))
        elif p.is_file():
            for doc in load_krm_documents(p.read_text(encoding="utf-8")):
                out.append((p, doc))
    return out
