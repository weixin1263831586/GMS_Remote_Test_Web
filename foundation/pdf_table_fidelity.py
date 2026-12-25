"""Generic native-geometry table reconciliation helpers for PDF documents."""

from __future__ import annotations

from typing import Any


def _horizontal_rules(
    paths: list[tuple[float, float, float, float]],
    box: tuple[float, float, float, float],
) -> list[float]:
    """Detect native horizontal rules spanning most of a table, including segmented lines."""
    left_edge, bottom, right_edge, top = box
    if right_edge <= left_edge:
        return []
    groups: list[list[Any]] = []
    for x1, y1, x2, y2 in paths:
        if y2 - y1 > 1.5 or y2 < bottom - 12 or y1 > top + 12 or x2 <= left_edge or x1 >= right_edge:
            continue
        y = (y1 + y2) / 2
        group = next((g for g in groups if abs(g[0] - y) <= 1.5), None)
        if group is None:
            group = [y, []]
            groups.append(group)
        group[1].append((max(left_edge, x1), min(right_edge, x2)))
    rules: list[float] = []
    for y, intervals in groups:
        end, coverage = left_edge, 0.0
        for left, right in sorted(intervals):
            coverage += max(0.0, right - max(left, end))
            end = max(end, right)
        if coverage >= 0.9 * (right_edge - left_edge):
            rules.append(y)
    return sorted(rules, reverse=True)


def _vertical_rules(
    paths: list[tuple[float, float, float, float]],
    box: tuple[float, float, float, float],
) -> list[float]:
    """Detect native vertical rules spanning most of a table, including segmented lines."""
    left_edge, bottom, right_edge, top = box
    if top <= bottom:
        return []
    groups: list[list[Any]] = []
    for x1, y1, x2, y2 in paths:
        if x2 - x1 > 1.5 or x2 < left_edge - 12 or x1 > right_edge + 12 or y2 <= bottom or y1 >= top:
            continue
        x = (x1 + x2) / 2
        group = next((g for g in groups if abs(g[0] - x) <= 1.5), None)
        if group is None:
            group = [x, []]
            groups.append(group)
        group[1].append((max(bottom, y1), min(top, y2)))
    rules: list[float] = []
    for x, intervals in groups:
        end, coverage = bottom, 0.0
        for lo, hi in sorted(intervals):
            coverage += max(0.0, hi - max(lo, end))
            end = max(end, hi)
        if coverage >= 0.85 * (top - bottom):
            rules.append(x)
    return sorted(rules)


def _update_bbox_coords(bbox: Any, left: float, bottom: float, right: float, top: float, height: float) -> Any:
    """Return a copy of a Docling bbox updated with bottom-left PDF coordinates."""
    origin = getattr(bbox.coord_origin, 'value', bbox.coord_origin)
    return bbox.model_copy(
        update={
            'l': left,
            'r': right,
            't': height - top if origin == 'TOPLEFT' else top,
            'b': height - bottom if origin == 'TOPLEFT' else bottom,
        }
    )


def _merge_band_cell(parts: list[tuple[Any, Any]], idx: int, textpage: Any, height: float) -> Any | None:
    """Merge vertically split table cells within a validated ruled band, or return None on ambiguity."""
    from foundation.pdf_native_fidelity import _clean, _compact, reconcile_text

    cell = parts[0][0]
    if len(parts) > 1:
        nonempty = [p for p in parts if p[0].text.strip()]
        if nonempty:
            cell = nonempty[0][0]
        if any(p[0].column_header != cell.column_header or p[0].row_header != cell.row_header for p in nonempty):
            return None
        if not nonempty:
            return cell.model_copy(update={'start_row_offset_idx': idx, 'end_row_offset_idx': idx + 1})
        left = min(p[1][0] for p in nonempty)
        right = max(p[1][2] for p in nonempty)
        bottom = min(p[1][1] for p in nonempty)
        top = max(p[1][3] for p in nonempty)
        current = ' '.join(p[0].text.strip() for p in nonempty)
        source = textpage.get_text_bounded(left, bottom, right, top)
        if _compact(source) != _compact(current):
            return None
        corrected = reconcile_text(current, source)
        if not _clean(corrected):
            return None
        bbox = _update_bbox_coords(cell.bbox, left, bottom, right, top, height)
        cell = cell.model_copy(update={'text': corrected, 'bbox': bbox})
    return cell.model_copy(update={'start_row_offset_idx': idx, 'end_row_offset_idx': idx + 1})


def reconcile_wrapped_rows(
    table: Any,
    textpage: Any,
    width: float,
    height: float,
    paths: list[tuple[float, float, float, float]],
    box: tuple[float, float, float, float],
) -> None:
    """Merge inferred rows only within the same native ruled band.

    Unruled, merged-cell or ambiguous tables retain their original structure.
    """
    from foundation.pdf_native_fidelity import _box_bounds, _inside

    data = table.data
    cells = list(data.table_cells)
    nrows, ncols = data.num_rows, data.num_cols
    if not (2 <= nrows <= 200 and 1 <= ncols <= 40) or not cells or len(cells) > nrows * ncols:
        return
    grid: dict[tuple[int, int], tuple[Any, tuple[float, float, float, float] | None]] = {}
    for cell in cells:
        row, col = cell.start_row_offset_idx, cell.start_col_offset_idx
        bounds = _box_bounds(cell.bbox, height)
        if (
            (cell.text.strip() and not _inside(bounds, width, height))
            or cell.row_span != 1
            or cell.col_span != 1
            or (row, col) in grid
            or not (0 <= row < nrows and 0 <= col < ncols)
        ):
            return
        grid[row, col] = (cell, bounds)
    rules = _horizontal_rules(paths, box)
    if len(rules) < 3:
        return
    bands = []
    for row in range(nrows):
        centers = [
            (bounds[1] + bounds[3]) / 2
            for col in range(ncols)
            if (row, col) in grid
            for cell, bounds in [grid[row, col]]
            if cell.text.strip()
        ]
        candidates = {
            i for center in centers for i in range(len(rules) - 1) if rules[i + 1] + 0.5 < center < rules[i] - 0.5
        }
        if not centers or len(candidates) != 1:
            return
        band = candidates.pop()
        if any(not rules[band + 1] + 0.5 < center < rules[band] - 0.5 for center in centers):
            return
        bands.append(band)
    if bands != sorted(bands) or len(set(bands)) == nrows:
        return
    new_cells = []
    for idx, band in enumerate(dict.fromkeys(bands)):
        rows = [row for row, value in enumerate(bands) if value == band]
        for col in range(ncols):
            parts = [grid[row, col] for row in rows if (row, col) in grid]
            if not parts:
                return
            merged_cell = _merge_band_cell(parts, idx, textpage, height)
            if merged_cell is None:
                return
            new_cells.append(merged_cell)
    data.table_cells = new_cells
    data.num_rows = len(set(bands))


def split_merged_columns(
    table: Any,
    textpage: Any,
    width: float,
    height: float,
    paths: list[tuple[float, float, float, float]],
    box: tuple[float, float, float, float],
) -> None:
    """Split a column when an interior native vertical rule cleanly divides text across rows."""
    from foundation.pdf_native_fidelity import _bounded_text, _box_bounds, _compact, _inside, _unwrap_native

    data = table.data
    cells = list(data.table_cells)
    nrows, ncols = data.num_rows, data.num_cols
    if not (2 <= nrows <= 200 and 1 <= ncols <= 30) or not cells:
        return
    if any(getattr(c, 'row_span', 1) != 1 or getattr(c, 'col_span', 1) != 1 for c in cells):
        return
    v_rules = _vertical_rules(paths, box)
    if len(v_rules) < 3:
        return
    # Process one split at a time (at most 4 splits) so column offsets remain consistent.
    for _ in range(4):
        cells = list(data.table_cells)
        ncols = data.num_cols
        split_applied = False
        for col in range(ncols):
            col_cells = [c for c in cells if c.start_col_offset_idx == col]
            boxes = [
                (c, _box_bounds(getattr(c, 'bbox', None), height))
                for c in col_cells
                if (getattr(c, 'text', '') or '').strip()
            ]
            valid = [(c, b) for c, b in boxes if _inside(b, width, height)]
            if len(valid) < 2:
                continue
            col_left = min(b[0] for _, b in valid)
            col_right = max(b[2] for _, b in valid)
            interior = [x for x in v_rules if col_left + 8.0 < x < col_right - 8.0]
            if not interior:
                continue
            x_rule = interior[0]
            split_map: dict[int, tuple[str, str, tuple[float, float, float, float]]] = {}
            both_nonempty = 0
            corroborated = True
            for c, b in valid:
                left_box = (b[0], b[1], x_rule - 0.5, b[3])
                right_box = (x_rule + 0.5, b[1], b[2], b[3])
                left_src = _unwrap_native(_bounded_text(textpage, left_box))
                right_src = _unwrap_native(_bounded_text(textpage, right_box))
                cur_compact = _compact(c.text)
                comb_compact = _compact(left_src + right_src)
                if not comb_compact or comb_compact != cur_compact:
                    # Also allow native bounded full cell to match left+right if Docling differed slightly.
                    full_compact = _compact(_bounded_text(textpage, b))
                    if not comb_compact or comb_compact != full_compact:
                        corroborated = False
                        break
                if left_src and right_src:
                    both_nonempty += 1
                split_map[c.start_row_offset_idx] = (left_src, right_src, b)
            if not corroborated or both_nonempty < max(2, len(valid) // 2):
                continue
            new_cells = []
            for c in cells:
                c_col = c.start_col_offset_idx
                if c_col < col:
                    new_cells.append(c)
                elif c_col > col:
                    new_cells.append(
                        c.model_copy(
                            update={
                                'start_col_offset_idx': c_col + 1,
                                'end_col_offset_idx': c.end_col_offset_idx + 1,
                            }
                        )
                    )
                else:
                    row_idx = c.start_row_offset_idx
                    if row_idx in split_map:
                        l_txt, r_txt, b = split_map[row_idx]
                        l_bbox = _update_bbox_coords(c.bbox, b[0], b[1], x_rule - 0.5, b[3], height)
                        r_bbox = _update_bbox_coords(c.bbox, x_rule + 0.5, b[1], b[2], b[3], height)
                        new_cells.append(
                            c.model_copy(
                                update={
                                    'text': l_txt,
                                    'bbox': l_bbox,
                                    'start_col_offset_idx': col,
                                    'end_col_offset_idx': col + 1,
                                }
                            )
                        )
                        new_cells.append(
                            c.model_copy(
                                update={
                                    'text': r_txt,
                                    'bbox': r_bbox,
                                    'start_col_offset_idx': col + 1,
                                    'end_col_offset_idx': col + 2,
                                }
                            )
                        )
                    else:
                        new_cells.append(c)
                        new_cells.append(
                            c.model_copy(
                                update={
                                    'text': '',
                                    'start_col_offset_idx': col + 1,
                                    'end_col_offset_idx': col + 2,
                                }
                            )
                        )
            data.table_cells = new_cells
            data.num_cols = ncols + 1
            split_applied = True
            break
        if not split_applied:
            break


def _repair_row_column_order(table: Any, width: float, height: float) -> None:
    """Reassign single-span column indices within a row when they disagree with monotonic visual X order."""
    from foundation.pdf_native_fidelity import _box_bounds, _inside

    by_row: dict[int, list[Any]] = {}
    for cell in table.data.table_cells:
        by_row.setdefault(getattr(cell, 'start_row_offset_idx', -1), []).append(cell)
    for row_cells in by_row.values():
        if len(row_cells) < 2:
            continue
        if any(getattr(c, 'row_span', 1) != 1 or getattr(c, 'col_span', 1) != 1 for c in row_cells):
            continue
        located = []
        for c in row_cells:
            b = _box_bounds(getattr(c, 'bbox', None), height)
            if _inside(b, width, height) and (getattr(c, 'text', '') or '').strip():
                located.append((c, b))
        if len(located) < 2:
            continue
        by_col = sorted(located, key=lambda pair: pair[0].start_col_offset_idx)
        by_x = sorted(located, key=lambda pair: (pair[1][0], (pair[1][0] + pair[1][2]) / 2))
        if [c for c, _ in by_col] == [c for c, _ in by_x]:
            continue
        # Only reorder when visual X positions are clearly separated left-to-right.
        distinct_x = all(
            by_x[i + 1][1][0] >= by_x[i][1][0] + 4.0
            and (by_x[i + 1][1][0] + by_x[i + 1][1][2]) > (by_x[i][1][0] + by_x[i][1][2])
            for i in range(len(by_x) - 1)
        )
        if not distinct_x:
            continue
        col_slots = [c.start_col_offset_idx for c, _ in by_col]
        for (cell, _), new_col in zip(by_x, col_slots):
            cell.start_col_offset_idx = new_col
            cell.end_col_offset_idx = new_col + 1


def reconcile_table(
    table: Any,
    textpage: Any,
    width: float,
    height: float,
    paths: list[tuple[float, float, float, float]] | None = None,
    table_box: tuple[float, float, float, float] | None = None,
) -> None:
    """Use each cell's own native coordinates; never move data across cells.

    Repairs within-row column order against visual X coordinates, guards band
    clipping against truncating a cell's own text, and recovers top/bottom lines
    cropped by an under-sized cell bbox inside its own ruled row band.
    """
    from foundation.pdf_native_fidelity import (
        _bounded_text,
        _box_bounds,
        _clean,
        _compact,
        _inside,
        _unwrap_native,
        reconcile_text,
    )

    _repair_row_column_order(table, width, height)

    rules = _horizontal_rules(paths, table_box) if paths and table_box else []
    row_bands: dict[int, tuple[float, float]] = {}
    row_col_text: dict[tuple[int, int], str] = {}
    for cell in table.data.table_cells:
        r_idx = getattr(cell, 'start_row_offset_idx', -1)
        c_idx = getattr(cell, 'start_col_offset_idx', -1)
        txt = getattr(cell, 'text', None)
        if isinstance(txt, str) and txt.strip():
            row_col_text[(r_idx, c_idx)] = _compact(txt)

    if len(rules) >= 3:
        by_row: dict[int, list[tuple[float, float, float, float]]] = {}
        for cell in table.data.table_cells:
            if getattr(cell, 'row_span', 1) != 1:
                continue
            box = _box_bounds(getattr(cell, 'bbox', None), height)
            if _inside(box, width, height) and (getattr(cell, 'text', '') or '').strip():
                by_row.setdefault(cell.start_row_offset_idx, []).append(box)
        for row_idx, boxes in by_row.items():
            strict_bands = []
            for b in boxes:
                for i in range(len(rules) - 1):
                    if b[1] >= rules[i + 1] - 1.5 and b[3] <= rules[i] + 1.5:
                        strict_bands.append((rules[i + 1], rules[i]))
                        break
            if strict_bands and len(set(strict_bands)) == 1:
                row_bands[row_idx] = strict_bands[0]

    # Resolve cross-row bleed between adjacent ruled bands when Docling shifted a boundary
    # line from row r+1 into row r (or vice versa), verified by exact character conservation.
    band_resolved: set[int] = set()
    if len(row_bands) >= 2:
        cell_by_rc: dict[tuple[int, int], tuple[Any, tuple[float, float, float, float]]] = {}
        for cell in table.data.table_cells:
            if getattr(cell, 'row_span', 1) != 1 or getattr(cell, 'col_span', 1) != 1:
                continue
            b = _box_bounds(getattr(cell, 'bbox', None), height)
            if _inside(b, width, height) and isinstance(getattr(cell, 'text', None), str) and cell.text.strip():
                cell_by_rc[(cell.start_row_offset_idx, cell.start_col_offset_idx)] = (cell, b)
        for (r_idx, c_idx), (cell_a, box_a) in list(cell_by_rc.items()):
            pair = cell_by_rc.get((r_idx + 1, c_idx))
            band_a = row_bands.get(r_idx)
            band_b = row_bands.get(r_idx + 1)
            if not pair or not band_a or not band_b or band_a == band_b:
                continue
            # Ensure band_a sits strictly above band_b (PDF bottom-left Y coordinates).
            if band_b[1] > band_a[0] + 1.5:
                continue
            cell_b, box_b = pair
            col_l = min(box_a[0], box_b[0])
            col_r = max(box_a[2], box_b[2])
            if col_r <= col_l + 2.0:
                continue
            src_a = _unwrap_native(_bounded_text(textpage, (col_l, band_a[0] + 0.5, col_r, band_a[1] - 0.5)))
            src_b = _unwrap_native(_bounded_text(textpage, (col_l, band_b[0] + 0.5, col_r, band_b[1] - 0.5)))
            if not src_a or not src_b:
                continue
            if _compact(src_a + src_b) == _compact(cell_a.text + cell_b.text) and (
                _compact(src_a) != _compact(cell_a.text) or _compact(src_b) != _compact(cell_b.text)
            ):
                cell_a.text = src_a
                cell_b.text = src_b
                row_col_text[(r_idx, c_idx)] = _compact(src_a)
                row_col_text[(r_idx + 1, c_idx)] = _compact(src_b)
                band_resolved.add(id(cell_a))
                band_resolved.add(id(cell_b))

    for cell in table.data.table_cells:
        if id(cell) in band_resolved:
            continue
        current = getattr(cell, 'text', None)
        box = _box_bounds(getattr(cell, 'bbox', None), height)
        if not isinstance(current, str) or not current.strip() or not _inside(box, width, height):
            continue
        r_idx = getattr(cell, 'start_row_offset_idx', -1)
        c_idx = getattr(cell, 'start_col_offset_idx', -1)
        band = row_bands.get(r_idx)
        if band and getattr(cell, 'row_span', 1) == 1:
            if box[1] < band[0] - 2.0 or box[3] > band[1] + 2.0:
                clipped = (box[0], max(box[1], band[0]), box[2], min(box[3], band[1]))
                if clipped[3] > clipped[1] + 2.0:
                    clipped_src = _bounded_text(textpage, clipped)
                    cur_c = _compact(current)
                    clip_c = _compact(clipped_src)
                    if _clean(clipped_src) and clip_c and clip_c in cur_c:
                        # Only accept clipping when dropped text is small or corroborated
                        # as bleed from an adjacent row in the same column.
                        dropped = cur_c.replace(clip_c, '', 1)
                        adj_text = row_col_text.get((r_idx - 1, c_idx), '') + row_col_text.get((r_idx + 1, c_idx), '')
                        if not dropped or len(dropped) <= 4 or (adj_text and dropped in adj_text):
                            cell.text = _unwrap_native(clipped_src)
                            continue
            elif box[1] > band[0] + 4.0 or box[3] < band[1] - 4.0:
                # Under-sized bbox inside its own ruled band: recover any cropped top/bottom line
                # strictly within the band if it strictly extends current text without bleeding.
                band_box = (box[0], band[0] + 0.5, box[2], band[1] - 0.5)
                if band_box[3] > band_box[1] + 2.0:
                    band_src = _bounded_text(textpage, band_box)
                    cur_c = _compact(current)
                    band_c = _compact(band_src)
                    if _clean(band_src) and len(band_c) > len(cur_c) and cur_c in band_c:
                        extra = band_c.replace(cur_c, '', 1)
                        adj_text = row_col_text.get((r_idx - 1, c_idx), '') + row_col_text.get((r_idx + 1, c_idx), '')
                        if not adj_text or extra not in adj_text:
                            cell.text = _unwrap_native(band_src)
                            continue
        source = textpage.get_text_bounded(*box)
        cell.text = reconcile_text(current, source)
