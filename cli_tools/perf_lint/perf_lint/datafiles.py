"""XML and CSV data files, with the line numbers ElementTree does not keep."""
from __future__ import annotations

import csv
import os
import sys
from xml.parsers import expat

from .model import DataFile, DataNode


def _parse_xml(source: bytes) -> DataNode:
    root = DataNode("", {}, 1, 0, 1)
    stack = [root]
    parser = expat.ParserCreate()

    def start(tag: str, attrs: dict[str, str]) -> None:
        node = DataNode(tag, attrs, parser.CurrentLineNumber,
                        parser.CurrentColumnNumber, parser.CurrentLineNumber)
        stack[-1].children.append(node)
        stack.append(node)

    def end(_tag: str) -> None:
        stack.pop().end_lineno = parser.CurrentLineNumber

    def text(data: str) -> None:
        stack[-1].text += data

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = text
    parser.Parse(source, True)
    return root


def _parse_csv(lines: list[str]) -> DataNode:
    reader = csv.DictReader(lines)
    root = DataNode("", {}, 1, 0, 1)
    for row in reader:
        root.children.append(DataNode(
            "row", {k: v or "" for k, v in row.items() if k},
            reader.line_num, 0, reader.line_num))
    return root


def load_data_file(path: str, errors: list[str]) -> DataFile | None:
    is_csv = path.endswith(".csv")
    if is_csv and os.path.basename(path) != "ir.access.csv":
        return None
    try:
        with open(path, "rb") as fh:
            source = fh.read()
        lines = source.decode("utf-8-sig").splitlines()
        root = _parse_csv(lines) if is_csv else _parse_xml(source)
    except (OSError, UnicodeDecodeError, csv.Error, expat.ExpatError) as exc:
        print(f"perf_lint: cannot parse {path}: {exc}", file=sys.stderr)
        errors.append(path)
        return None
    return DataFile(path, lines, root)
