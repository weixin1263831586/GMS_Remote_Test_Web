"""Section-aware GMS requirements, independent clauses and coverage evidence."""

from __future__ import annotations

import json
import re
from collections import Counter
from copy import deepcopy
from urllib.parse import quote, unquote, urljoin, urlsplit

from lxml import html

from ..models import (
    FetchedDocument,
    ParsedSource,
    RequirementClauseRecord,
    RequirementSectionRecord,
    RequirementTableRowRecord,
    RequirementVersionTagRecord,
)
from ..parsing import (
    article_node,
    classify_requirement_versions,
    heading_level,
    meaningful_requirement_heading,
    normalize_key,
    requirement_ids,
    stable_hash,
    table_rows,
    text_content,
)


_BLOCKS = frozenset(('p', 'li', 'td', 'th', 'dt', 'dd', 'pre', 'div', 'section', 'blockquote',
                     'article', 'main', 'caption', 'figcaption', 'ul', 'ol', 'table', 'tr',
                     'thead', 'tbody', 'tfoot', 'figure'))
_SKIP = frozenset(('script', 'style', 'noscript', 'nav', 'footer', 'button', 'del', 's', 'strike'))
_START = re.compile(r'^Start of (?:(?:requirements (added|changed|removed) in Android\s+)(\d{2}(?:\s+QPR\d+)?)|Android\s+(\d{2}(?:\s+QPR\d+)?)\s+requirements)', re.I)
_END = re.compile(r'^End of (?:added|changed|removed|Android|requirements)', re.I)
_DEFINITION = re.compile(r'^\s*\[([A-Z]+(?:-[A-Z]+)?-[0-9][A-Z0-9_.-]*)\]')
_SCOPE = re.compile(r'^(?:chipset|device|product|software|build)(?:[-_]\d+)?$', re.I)
_LEGACY_VERSION_WRAPPERS = frozenset(('old-version-section', 'new-version-section'))


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _selector_heading(panel):
    parent = panel.getparent()
    if panel.tag == 'section' and parent is not None and parent.tag == 'devsite-selector':
        return next((child for child in panel if isinstance(child.tag, str) and _policy_heading_level(child)), None)
    return None


def _legacy_marker_owner(node):
    """Legacy version markers end at their HTML container or tab boundary."""
    parent = node.getparent()
    if parent is None:
        return None
    classes = set(node.get('class', '').split())
    if classes & {'change-header', 'new-version-section'}:
        if _LEGACY_VERSION_WRAPPERS.intersection(parent.get('class', '').split()) or _selector_heading(parent) is not None:
            return parent
    return None


def _selector_group(panel):
    selector = panel.getparent()
    for container in (selector, selector.getparent()):
        if container is None:
            continue
        previous = container.getprevious()
        if previous is not None and previous.tag in ('p', 'h3', 'h4', 'h5'):
            title = text_content(previous)
            if title.casefold() in {'gms requirements', 'vsr requirements'}:
                return title
    return ''


def _scope(node):
    values = []
    for parent in reversed([node, *node.iterancestors()]):
        identity = parent.get('id', '')
        heading = _selector_heading(parent)
        if heading is not None:
            values.extend(filter(None, (_selector_group(parent), text_content(heading))))
        if parent.get('role') == 'tabpanel' or _SCOPE.fullmatch(identity):
            values.append(identity or parent.get('aria-labelledby', '') or 'tabpanel')
        for name in ('data-tab', 'data-tab-id', 'data-tab-label'):
            if parent.get(name):
                values.append(parent.get(name))
    return list(dict.fromkeys(values))


def _safe_url(base, value):
    try:
        resolved = urljoin(base, value or '')
        return resolved if value and urlsplit(resolved).scheme in ('http', 'https') else ''
    except ValueError:
        return ''


def _media(node, base):
    result = []
    for image in node.xpath('self::img|.//img'):
        url = _safe_url(base, image.get('src') or image.get('data-src'))
        result.append({'url': url, 'alt': image.get('alt', ''),
                       'scope': _scope(image), 'available': bool(url)})
    return result


def _policy_heading_level(node):
    level = heading_level(node)
    if level:
        return level
    if node.get('role') == 'heading':
        value = node.get('aria-level', '')
        if value in ('2', '3', '4', '5', '6'):
            return int(value)
    return 0


def _active_policy_article(article):
    """Remove explicitly deleted text from a copy while preserving surrounding text."""
    active = deepcopy(article)
    removed = 0
    for node in list(active.iterdescendants()):
        if not isinstance(node.tag, str):
            continue
        style = node.get('style', '')
        if node.tag not in ('del', 's', 'strike') and not re.search(
            r'(?:^|;)\s*text-decoration(?:-line)?\s*:[^;]*\bline-through\b', style, re.I
        ):
            continue
        if node.getparent() is not None:
            node.drop_tree()
            removed += 1
    return active, removed


def _local_links(node):
    return list(dict.fromkeys(unquote(href[1:]) for href in node.xpath('.//a/@href')
                              if href.startswith('#') and len(href) > 1))


def _table_footnotes(table, targets, scope, base):
    notes = {}
    for link in table.xpath('.//sup/a[@href] | .//a[@role="doc-noteref"][@href]'):
        href = link.get('href')
        anchor = unquote(href[1:]) if href.startswith('#') else ''
        target = targets.get(anchor)
        if target is None or _scope(target) != scope:
            continue
        notes[anchor] = {
            'anchor': anchor, 'label': text_content(link), 'text': text_content(target),
            'source_url': base + '#' + quote(anchor, safe='-_.:'),
        }
    return list(notes.values())


def _note_owner(node):
    """Locate explicit footnote containers even when their text is nested."""
    for candidate in (node, *node.iterancestors()):
        identity = candidate.get('id', '')
        if (candidate.get('role') == 'doc-footnote'
                or re.match(r'^(?:fn|footnote)[-_]?\d', identity, re.I)):
            return candidate
    return None


def _note_kind(node, value):
    if _note_owner(node) is not None or re.match(r'^Footnotes?\s*[:.]', value, re.I):
        return 'footnote'
    if re.match(r'^Notes?\s*:', value, re.I):
        return 'note'
    return ''


def _events(node):
    """Walk document order across containers without duplicating nested text."""
    if not isinstance(node.tag, str) or node.tag in _SKIP:
        return
    if _policy_heading_level(node):
        yield 'heading', node, text_content(node)
        return
    if node.tag == 'table':
        yield 'table', node, ''
        return
    if node.tag == 'img':
        yield 'image', node, ''
        return
    tab_heading = _selector_heading(node)
    version_wrapper = node.tag == 'div' and _LEGACY_VERSION_WRAPPERS.intersection(node.get('class', '').split())
    if tab_heading is not None:
        yield 'panel_start', tab_heading, text_content(tab_heading)
    if version_wrapper:
        yield 'version_start', node, ''
    pieces = [node.text or '']

    def flush():
        return ' '.join(''.join(pieces).split())

    for child in node:
        if not isinstance(child.tag, str):
            pieces.append(child.tail or '')
            continue
        if child is tab_heading:
            pieces.append(child.tail or '')
            continue
        structural = child.tag in _BLOCKS or _policy_heading_level(child) or child.tag == 'img'
        if structural:
            value = flush()
            if value:
                yield 'text', node, value
            pieces.clear()
            yield from _events(child)
        elif child.tag not in _SKIP:
            # Inline wrappers can themselves contain block nodes.
            if any(isinstance(desc.tag, str) and (desc.tag in _BLOCKS or _policy_heading_level(desc)
                   or desc.tag == 'img') for desc in child.iterdescendants()):
                value = flush()
                if value:
                    yield 'text', node, value
                pieces.clear()
                yield from _events(child)
            else:
                pieces.append(' ' if child.tag == 'br' else child.text_content())
        pieces.append(child.tail or '')
    value = flush()
    if value:
        yield 'text', node, value
    if version_wrapper:
        yield 'version_end', node, ''
    if tab_heading is not None:
        yield 'panel_end', node, ''


def section_key_from_heading(heading: html.HtmlElement, path: str) -> tuple[str, str, str]:
    title = text_content(heading)
    match = re.match(r'^(\d+(?:\.\d+)*)\.?\s*(.*)$', title)
    number = match.group(1) if match else ''
    clean = match.group(2).strip() if match else title
    return normalize_key(path or title), number, clean


def parse_gms_requirements(fetched: FetchedDocument, session=None, *, on_progress=None) -> ParsedSource:
    raw_article = article_node(fetched.doc)
    revision = stable_hash(html.tostring(raw_article, encoding='unicode', with_tail=False))
    article, removed_revision_nodes = _active_policy_article(raw_article)
    source = fetched.source.key
    base = fetched.final_url.split('#', 1)[0]
    anchor_counts = Counter(article.xpath('.//@id') + article.xpath('.//a/@name'))
    anchors = {key for key, count in anchor_counts.items() if count == 1}
    footnote_targets = {node.get('id'): node for node in article.xpath('.//li[@id] | .//*[@id and @role="doc-footnote"]')
                        if node.get('id') in anchors}
    table_ids = set()
    table_definition_candidates = set()
    headings = {}
    sections = {}
    section_occurrences = Counter()
    clause_occurrences = Counter()
    row_occurrences = Counter()
    clauses = []
    rows = []
    tags = {}
    media = []
    references = Counter()
    marker_counts = Counter()
    markers = []
    panel_stack = []
    version_stack = []
    panel_index = {}
    open_panel_markers = 0
    orphan_ends = 0
    tables = 0
    current = None
    context = {}
    clause_owner = {}
    table_owner = {}
    evidence_links = {}

    def select_section(node, level, title):
        nonlocal current
        for key in list(headings):
            if key >= level:
                del headings[key]
        headings[level] = title
        path = ' / '.join(headings.values())
        key, number, clean = section_key_from_heading(node, path)
        occurrence = section_occurrences[key]
        section_occurrences[key] += 1
        if occurrence:
            key = normalize_key(path, node.get('id', ''), _json(_scope(node)), str(occurrence))
        current = key
        sections[key] = {'level': level, 'number': number, 'title': clean, 'path': path,
                         'anchor': node.get('id', ''), 'parts': [title], 'tables': 0, 'links': []}
        context.clear()
        clause_owner.clear()
        table_owner.clear()

    def add_tag(version, kind, ids, value, path, section_key):
        ids_text = ', '.join(ids)
        key = normalize_key(source, version, kind, section_key, ids_text, value)
        tags[key] = RequirementVersionTagRecord(
            source, key, version, kind, section_key, path, ids_text, value,
            stable_hash([source, version, kind, section_key, ids_text, value]),
        )

    # The active DOM is finite. Count the same events the parser actually consumes.
    events = list(_events(article)) if on_progress else _events(article)
    event_total = len(events) if on_progress else 0
    report_interval = max(1, event_total // 100)
    if on_progress:
        on_progress(0, event_total)
    for index, (event, node, value) in enumerate(events):
        if on_progress and index and index % report_interval == 0:
            on_progress(index, event_total)
        if event == 'panel_start':
            panel = node.getparent()
            group = _selector_group(panel)
            level = max(headings, default=1) + 1
            panel_stack.append((current, headings.copy(), context.copy(), clause_owner.copy(),
                                table_owner.copy(), markers[:], level))
            scope = _scope(node)
            shared_intro = context.get(tuple(_scope(panel.getparent())), '')
            select_section(node, level, ' / '.join(filter(None, (group, value))))
            panel_index[current] = {'label': value, 'group': group, 'scope': scope}
            if shared_intro.endswith(':'):
                context[tuple(scope)] = shared_intro
            continue
        if event == 'panel_end':
            current, headings, context, clause_owner, table_owner, saved_markers, _ = panel_stack.pop()
            open_panel_markers += sum(marker[3] is None for marker in markers[len(saved_markers):])
            markers = saved_markers
            continue
        if event == 'version_start':
            version_stack.append((current, headings.copy(), context.copy(), clause_owner.copy(), table_owner.copy()))
            continue
        if event == 'version_end':
            current, headings, context, clause_owner, table_owner = version_stack.pop()
            markers = [marker for marker in markers if marker[3] is not node]
            continue
        if event == 'heading':
            level = _policy_heading_level(node)
            if level >= 2 and meaningful_requirement_heading(value, level):
                if panel_stack:
                    level = max(level, panel_stack[-1][-1] + 1)
                select_section(node, level, value)
                if not (_START.match(value) and _legacy_marker_owner(node) is not None):
                    continue
            elif level == 1:
                continue
            else:
                event = 'text'
        if current is None:
            # Preserve front matter without inventing a numbered chapter.
            current = normalize_key('document front matter')
            sections[current] = {'level': 1, 'number': '', 'title': 'Document front matter',
                                 'path': 'Document front matter', 'anchor': '',
                                 'parts': [], 'tables': 0, 'links': []}
        section = sections[current]
        links = evidence_links.setdefault(current, {'tables': [], 'notes': []})
        path = section['path']
        scope = _scope(node)
        scope_key = tuple(scope)
        if event == 'image':
            media.extend({**item, 'section_key': current} for item in _media(node, base))
            continue
        if event == 'table':
            tables += 1
            section['tables'] += 1
            # Table rows are indexed independently; IDs in a table are not necessarily
            # complete clause definitions or evidence of a version's applicability.
            table_ids.update(requirement_ids(text_content(node)))
            for cell in node.xpath('.//td|.//th'):
                definition = _DEFINITION.match(text_content(cell))
                if definition:
                    table_definition_candidates.add(definition.group(1))
            media.extend({**item, 'section_key': current} for item in _media(node, base))
            headers, parsed_rows = table_rows(node, base, complete_headers=True)
            evidence = {'table_index': tables, 'clause_key': clause_owner.get(scope_key, ''),
                        'scope': scope, 'local_links': _local_links(node),
                        'association': 'adjacent_candidate'}
            if footnotes := _table_footnotes(node, footnote_targets, scope, base):
                evidence['footnotes'] = footnotes
            links['tables'].append(evidence)
            table_owner[scope_key] = tables
            for row in parsed_rows:
                values = row['values']
                headers_json, values_json = _json(headers), _json(values)
                identity = (current, headers_json, values_json)
                # Count occurrences by the same normalized identity used for row keys.
                normalized = normalize_key(source, *identity)
                occurrence = row_occurrences[normalized]
                row_occurrences[normalized] += 1
                rows.append(RequirementTableRowRecord(
                    source, normalize_key(source, *identity, str(occurrence)), current, path,
                    tables, row['row_index'], headers_json, values_json, ' | '.join(values),
                    stable_hash([headers, values]),
                ))
            continue
        offset = section.get('text_length', len(' '.join(section['parts']))) + bool(section['parts'])
        if event != 'heading':
            section['parts'].append(value)
            section['text_length'] = offset + len(value)
        note_kind = _note_kind(node, value)
        if note_kind:
            note_owner = _note_owner(node)
            anchor = (note_owner if note_owner is not None else node).get('id', '')
            # A note reached through a table's own footnote link is owned by that
            # table even when the id repeats elsewhere in the page (site chrome).
            linked = anchor and any(anchor in table['local_links'] for table in links['tables'])
            links['notes'].append({'kind': note_kind, 'start': offset, 'end': offset + len(value),
                                   'anchor': anchor if linked or anchor in anchors else '', 'scope': scope,
                                   'clause_key': clause_owner.get(scope_key, ''),
                                   'table_index': table_owner.get(scope_key),
                                   'association': 'explicit_anchor' if linked else 'adjacent_candidate'})
        section['links'].extend(filter(None, (_safe_url(base, href) for href in node.xpath('.//a/@href'))))
        ids = requirement_ids(value)
        references.update(ids)
        start = _START.match(value)
        if start:
            kind = (start.group(1) or 'added').lower()
            version = 'Android ' + ' '.join((start.group(2) or start.group(3)).upper().split())
            owner = _legacy_marker_owner(node) if start.group(3) else None
            markers.append((version, kind, scope_key, owner))
            context.pop(scope_key, None)
            clause_owner.pop(scope_key, None)
            table_owner.pop(scope_key, None)
            marker_counts[(version, kind)] += 1
            add_tag(version, kind, ids, value, path, current)
            continue
        if _END.match(value):
            context.pop(scope_key, None)
            clause_owner.pop(scope_key, None)
            table_owner.pop(scope_key, None)
            if markers and markers[-1][2] == scope_key and markers[-1][3] is None:
                markers.pop()
            else:
                orphan_ends += 1
            continue
        active = next(((v, k) for v, k, s, _ in reversed(markers) if scope_key[:len(s)] == s), ('', ''))
        mentions = list(dict.fromkeys(v for v, _ in classify_requirement_versions(value)))
        definition = _DEFINITION.match(value)
        if definition and node.tag != 'table' and next(node.iterancestors('table'), None) is None:
            requirement_id = definition.group(1)
            # A bracketed range or a non-applicable statement remains a candidate,
            # never an assertion that every ID in the range is a definition.
            condition = context.get(scope_key, '')
            local_anchors = set(node.xpath('self::*/@id|.//@id|self::a/@name|.//a/@name'))
            clause_anchor = requirement_id in anchors and requirement_id in local_anchors
            anchor = requirement_id if clause_anchor else section['anchor']
            anchor_kind = 'clause' if clause_anchor else 'section' if anchor in anchors else 'document'
            url = base + ('#' + quote(anchor, safe='-_.:') if anchor_kind != 'document' else '')
            payload = {'id': requirement_id, 'section': current, 'scope': scope, 'text': value,
                       'context': condition, 'marker': active, 'mentions': mentions,
                       'url': url, 'references': [i for i in ids if i != requirement_id],
                       'media': _media(node, base)}
            identity = (current, requirement_id, _json(scope))
            normalized = normalize_key(source, *identity)
            ordinal = clause_occurrences[normalized]
            clause_occurrences[normalized] += 1
            clauses.append(RequirementClauseRecord(
                source, normalize_key(source, *identity, str(ordinal)), requirement_id, current, path,
                value, condition, active[0], active[1], _json(mentions), _json(scope), url, anchor_kind,
                revision, _json(payload['references']), _json(payload['media']), stable_hash(payload),
            ))
            clause_owner[scope_key] = clauses[-1].clause_key
            table_owner.pop(scope_key, None)
            if active[0]:
                add_tag(active[0], active[1], [requirement_id], value, path, current)
        elif not ids and not note_kind and node.tag in ('p', 'li', 'td', 'th', 'div', 'dt', 'dd'):
            context[scope_key] = value
            clause_owner.pop(scope_key, None)
            table_owner.pop(scope_key, None)
        for version in mentions:
            if version != active[0]:
                add_tag(version, 'specific', ids, value, path, current)

    section_records = [
        RequirementSectionRecord(source, key, item['level'], item['number'], item['title'], item['path'],
                                 ' '.join(item['parts']), item['tables'], len(set(item['links'])),
                                 stable_hash([item['parts'], item['links']]))
        for key, item in sections.items() if any(item['parts']) or item['tables']
    ]
    definitions = Counter(item.requirement_id for item in clauses)
    raw_ids = set(requirement_ids(text_content(article)))
    covered = set(references) | table_ids
    media_total = len(article.xpath('.//img'))
    coverage = {
        'source_revision': revision,
        'revision_text_scope': 'active_markup_only',
        'historical_applicability_verified': False,
        'section_evidence_links': {key: value for key, value in evidence_links.items()
                                   if value['tables'] or value['notes']},
        'removed_revision_nodes': removed_revision_nodes,
        'section_anchors': {key: value['anchor'] for key, value in sections.items()
                            if value['anchor'] in anchors},
        'selector_panels_observed': len(article.xpath('.//devsite-selector/section')),
        'selector_panels': panel_index,
        'source_scope': 'fetched_html_only',
        'coverage_complete': False,
        'sections': len(section_records), 'tables': tables, 'table_rows': len(rows),
        'clause_candidates': len(clauses), 'unique_definition_ids': len(definitions),
        'raw_unique_ids': len(raw_ids), 'observed_unique_ids': len(covered),
        'missing_observed_ids': sorted(raw_ids - covered),
        'reference_only_ids': sorted(covered - set(definitions)),
        'duplicate_definition_ids': {key: n for key, n in definitions.items() if n > 1},
        'duplicate_anchor_count': sum(count > 1 for count in anchor_counts.values()),
        'table_observed_ids': sorted(table_ids),
        'table_only_definition_candidates': sorted(table_definition_candidates - set(definitions)),
        'media_inventory_count': media_total,
        'media_not_in_event_inventory': max(0, media_total - len(media)),
        'applicability_verified': False,
        'original_document_verified': False,
        'marker_counts': {f'{version}/{kind}': count for (version, kind), count in marker_counts.items()},
        'unclosed_markers': len(markers) + open_panel_markers, 'orphan_end_markers': orphan_ends,
        'media': media, 'unresolved_media': sum(not item['available'] for item in media),
        'limitation': ('Fetched DOM candidates only; table definitions, remote tabs, media content, '
                       'applicability and PDF equivalence require independent verification.'),
    }
    if on_progress:
        on_progress(event_total, event_total)
    return ParsedSource(requirement_sections=section_records, requirement_table_rows=rows,
                        requirement_version_tags=list(tags.values()), requirement_clauses=clauses,
                        requirement_coverage=coverage)
