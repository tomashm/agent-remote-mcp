"""Verify visible terminal input from cursor position, layout and cell styles."""

import re

from .backend import choice_visible, same_uuid
from .local import rpc


def content(grid: dict) -> str | None:
    """Return an empty string only for a faint placeholder with the cursor at its start.

    A submitted message, sidebar selection and composer can all use the same glyph.
    Require a complete single-line composer on the active screen, including its padding.
    """
    cursor = grid["cursor"]
    y, x = cursor["row"], cursor["column"]
    if (
        grid["anchor"] != "screen"
        or not grid["full"]
        or grid["active_screen"] != "alternate"
        or not cursor["visible"]
        or not 1 <= y < grid["rows"] - 2
    ):
        return None
    styles = {s["id"]: s for s in grid["styles"]}
    rows = {index: [] for index in range(y - 1, grid["rows"])}
    for span in grid["row_spans"]:
        if span["row"] in rows:
            rows[span["row"]].append(span)
    markers = [s for s in rows[y] if s["text"] == "›" and s["cell_width"] == 1]
    if not markers:
        return None
    marker = markers[-1]
    left = marker["column"]
    if left and not all(
        any(s["column"] == left - 2 and s["text"] == "│" for s in row) for row in rows.values()
    ):
        return None
    background = styles[marker["style_id"]]["background"]
    lines = []
    for index, row in rows.items():
        spans = [s for s in row if s["column"] >= left]
        line = "".join(s["text"] for s in spans)
        if index in (y - 1, y + 1) and (not spans or not re.fullmatch(r"[ \u2800-\u28ff]+", line)):
            return None
        if index <= y + 1:
            end = left
            for s in spans:
                if s["column"] != end or styles[s["style_id"]]["background"] != background:
                    return None
                end += s["cell_width"]
            if end != grid["columns"]:
                return None
        if index == y + 2 and spans and styles[spans[0]["style_id"]]["background"] == background:
            return None
        lines.append(line)
    if (
        not lines[1].startswith("› ")
        or choice_visible("\n".join(lines[1:]))
        or re.search(
            r"(?i)esc to (cancel|go back)|press enter to|enter to (confirm|select)",
            " ".join(lines[2:]),
        )
    ):
        return None
    body = lines[1][2:]
    if x == left + 2:
        # The welcome screen can draw a decorative braille pattern around the faint hint.
        if re.fullmatch(r"Ask Codex to do anything[ \u2800-\u28ff]*", body) and any(
            s["column"] == x
            and s["text"].rstrip() == "Ask Codex to do anything"
            and styles[s["style_id"]]["faint"] is True
            for s in rows[y]
        ):
            return ""
        return None
    typed = body.rstrip(" ")
    if not typed or x != grid["columns"] - (len(body) - len(typed)):
        return None
    if any(
        styles[s["style_id"]]["faint"] and s["text"].strip() for s in rows[y] if s["column"] > left
    ):
        return None
    return typed


def frame(surface: str, workspace: str) -> dict | None:
    try:
        result = rpc(
            "terminal.replay",
            surface_id=surface,
            workspace_id=workspace,
            anchor="screen",
            max_scrollback_rows=0,
        )
        grid = result["render_grid"]
        if result["surface_id"] == grid["surface_id"] == surface and same_uuid(
            result["workspace_id"], workspace
        ):
            return grid
    except (ValueError, KeyError, TypeError, AttributeError, OSError, IndexError):
        pass
    return None


def read(surface: str, workspace: str) -> str | None:
    grid = frame(surface, workspace)
    try:
        return content(grid) if grid else None
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        return None


def claude_input(surface: str, workspace: str, line: str) -> str | None:
    """Match the captured single-line field to a fresh frame. None means inconclusive."""
    grid = frame(surface, workspace)
    if not grid:
        return None
    try:
        cursor = grid["cursor"]
        y = cursor["row"]
        if (
            grid["anchor"] != "screen"
            or not grid["full"]
            or not cursor["visible"]
            or not 0 < y < grid["rows"] - 1
        ):
            return None
        styles = {style["id"]: style for style in grid["styles"]}
        rows = {i: [] for i in (y - 1, y, y + 1)}
        for span in grid["row_spans"]:
            if span["row"] in rows:
                rows[span["row"]].append(span)
        for i in (y - 1, y + 1):
            if "".join(span["text"] for span in rows[i]) != "─" * grid["columns"]:
                return None
        end = 0
        text = ""
        faint = set()
        for span in rows[y]:
            if span["column"] != end or span["cell_width"] <= 0:
                return None
            end += span["cell_width"]
            text += span["text"]
            if end > 2:
                faint.add(styles[span["style_id"]]["faint"])
        if not text.startswith(("❯ ", "❯\u00a0")) or text.rstrip() != line.rstrip():
            return None
        if cursor["column"] == 2 and (end == 2 or faint == {True}):
            return ""
        if cursor["column"] == end and faint == {False}:
            return text[2:]
    except (KeyError, TypeError, ValueError, IndexError):
        pass
    return None
