"""Shared logical HTML table grid; no domain-specific evidence policy."""

from __future__ import annotations

from lxml import html


def expand_html_table(table: html.HtmlElement):
    """Return direct rows and cells expanded across row and column spans."""
    rows = table.xpath('./thead/tr|./tbody/tr|./tfoot/tr|./tr')
    if not rows:
        return [], []
    pending: dict[int, tuple[html.HtmlElement, int]] = {}
    expanded = []

    def span(cell, name):
        try:
            return max(1, min(256, int(cell.get(name, '1'))))
        except ValueError:
            return 1

    for row in rows:
        grid = {col: cell for col, (cell, _) in pending.items()}
        pending = {col: (cell, left - 1) for col, (cell, left) in pending.items() if left > 1}
        column = 0
        for cell in row.xpath('./th|./td'):
            width = span(cell, 'colspan')
            while any(col in grid for col in range(column, column + width)):
                column += 1
            height = span(cell, 'rowspan')
            for col in range(column, column + width):
                grid[col] = cell
                if height > 1:
                    pending[col] = (cell, height - 1)
            column += width
        expanded.append([grid.get(col) for col in range(max(grid, default=-1) + 1)])
    return rows, expanded


def leading_header_count(rows):
    """Count consecutive explicit header rows before the first data row."""
    count = 0
    for row in rows:
        cells = row.xpath('./th|./td')
        if row.xpath('ancestor::thead') or (cells and all(cell.tag == 'th' for cell in cells)):
            count += 1
        else:
            break
    return count
