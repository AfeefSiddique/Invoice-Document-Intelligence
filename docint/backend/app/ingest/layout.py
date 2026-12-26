"""Layout model shared by every source (digital PDF, OCR, spreadsheet).

A page is a list of Lines; a Line is a list of Cells (runs of words separated by a visible column gap).
Keeping x-positions lets the extractor read "label above value" and table columns reliably.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from statistics import median

GAP = "   "  # three spaces = column gap in the flattened text


@dataclass
class Cell:
    text: str
    x0: float          # normalised 0..1 across page width (or integer column index for sheets)
    x1: float
    col: int | None = None   # spreadsheet column index, when known


@dataclass
class Line:
    cells: list[Cell]
    y: float = 0.0
    y_norm: float = 0.0       # vertical position as a fraction of the page height (0 = top, 1 = bottom)

    @property
    def text(self) -> str:
        return GAP.join(c.text for c in self.cells)


@dataclass
class PageText:
    page_no: int
    method: str                       # digital | ocr | sheet
    lines: list[Line] = field(default_factory=list)
    ocr_confidence: float | None = None
    label: str | None = None
    warnings: list[str] = field(default_factory=list)
    width: float = 1.0
    height: float = 1.0

    @property
    def text(self) -> str:
        return "\n".join(l.text for l in self.lines)


def _drop_rotated(words: list[tuple], ids: list | None):
    """Remove words from rotated text (diagonal watermarks such as 'SAMPLE'): their boxes are tall and square, whereas
    horizontal text with 4+ characters is at least ~2x wider than it is tall, a rotated word's box is close to square."""
    heights = sorted(w[3] - w[1] for w in words if w[3] > w[1])
    if not heights:
        return words, ids
    med = heights[len(heights) // 2]
    keep = [i for i, w in enumerate(words)
            if not (len(w[4]) >= 4 and (w[3] - w[1]) > 1.5 * med and (w[2] - w[0]) < 1.3 * (w[3] - w[1]))]
    if len(keep) == len(words):
        return words, ids
    return [words[i] for i in keep], ([ids[i] for i in keep] if ids is not None else None)


def words_to_lines(words: list[tuple[float, float, float, float, str]], page_width: float,
                   line_ids: list | None = None, page_height: float | None = None) -> list[Line]:
    """words: (x0, y0, x1, y1, text). Groups words into lines (by `line_ids` from the OCR engine when given, otherwise by
    vertical overlap) and into cells by horizontal gap. The column-gap threshold is *local* to each line (relative to that line's
    own text height) so small print next to large headings is still split into label / value cells."""
    keep = [i for i, w in enumerate(words) if w[4].strip()]
    ids = [line_ids[i] for i in keep] if line_ids is not None else None
    words = [words[i] for i in keep]
    if not words:
        return []
    words, ids = _drop_rotated(words, ids)
    heights = [w[3] - w[1] for w in words if w[3] > w[1]]
    med_h = median(heights) if heights else 10.0
    rows: list[list[tuple]] = []
    if ids is not None:                      # engine-provided lines: robust to skewed scans
        by: dict = {}
        for w, lid in zip(words, ids):
            by.setdefault(lid, []).append(w)
        rows = sorted(by.values(), key=lambda r: sum((x[1] + x[3]) / 2 for x in r) / len(r))
    else:
        words.sort(key=lambda w: ((w[1] + w[3]) / 2, w[0]))
        for w in words:
            yc = (w[1] + w[3]) / 2
            if rows:
                last = rows[-1]
                ly = sum((x[1] + x[3]) / 2 for x in last) / len(last)
                lh = median([x[3] - x[1] for x in last])
                if abs(yc - ly) <= 0.55 * min(med_h, lh) + 0.01:
                    last.append(w)
                    continue
            rows.append([w])
    lines: list[Line] = []
    for row in rows:
        row.sort(key=lambda w: w[0])
        row_h = median([w[3] - w[1] for w in row if w[3] > w[1]] or [med_h])
        thr = 1.2 * row_h
        cells: list[Cell] = []
        cur = [row[0]]
        for w in row[1:]:
            gap = w[0] - cur[-1][2]
            if gap > thr:                       # visible column gap
                cells.append(_mk_cell(cur, page_width))
                cur = [w]
            else:
                cur.append(w)
        cells.append(_mk_cell(cur, page_width))
        y = sum((x[1] + x[3]) / 2 for x in row) / len(row)
        lines.append(Line(cells=cells, y=y, y_norm=(y / page_height) if page_height else 0.0))
    return lines


def _mk_cell(ws: list[tuple], page_width: float) -> Cell:
    return Cell(text=" ".join(w[4] for w in ws), x0=ws[0][0] / page_width, x1=ws[-1][2] / page_width)


def clean_line(line: Line) -> Line:
    """Strip a leading running header such as 'Page 1 / 2' that the PDF placed in the same cell as a real label."""
    import re
    cells = []
    for c in line.cells:
        t = re.sub(r"^\s*page\s+\d+\s*(?:/|of)\s*\d+\s+", "", c.text, flags=re.I)
        cells.append(Cell(text=t, x0=c.x0, x1=c.x1, col=c.col) if t != c.text else c)
    return Line(cells=cells, y=line.y, y_norm=line.y_norm)


def lines_from_text(text: str) -> list[Line]:
    """Fallback when no coordinates exist (plain text): cells split on 2+ spaces, x = running offset."""
    import re
    out = []
    for i, raw in enumerate(text.splitlines()):
        if not raw.strip():
            continue
        cells = []
        for m in re.finditer(r"\S+(?: \S+)*", raw):
            cells.append(Cell(text=m.group(0), x0=m.start() / 120.0, x1=m.end() / 120.0))
        out.append(Line(cells=cells, y=float(i), y_norm=0.0))
    return out
