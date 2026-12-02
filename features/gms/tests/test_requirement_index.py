"""Synthetic fixtures for requirement parsing and transactional publication."""

import json
from contextlib import closing

import pytest
from lxml import html

from features.gms.models import FetchedDocument
from features.gms.parsers.requirements import parse_gms_requirements
from features.gms.repository import connect
from features.gms.sources import SOURCES
from features.gms.update_records import sync_source


SOURCE = next(item for item in SOURCES if item.key == 'gms_requirements')
BODY = """<article class="devsite-article">
<h2 id="overview">1. Overview</h2>
<div><p>See [GMS-1-099] for background.</p>
<h3 id="nested">1.1. Nested</h3><div role="tabpanel" id="chipset-16">
<p>Start of requirements added in Android 17</p>
<p>For devices with a supported feature:</p>
<ul><li><strong id="GMS-1.1-001">[GMS-1.1-001]</strong> MUST enable the feature on Android 16.
<ul><li>[GMSX-1.1-002] MUST preserve the nested setting.</li></ul></li></ul>
<p>End of added requirements</p>
<p>[VSR-1.1-003] MUST retain a setting.</p>
<table><thead><tr><th rowspan="2">Device</th><th colspan="2">Limits</th></tr>
<tr><th>Minimum</th><th>Maximum</th></tr></thead><tbody>
<tr><td>Example</td><td>1</td><td>2</td></tr></tbody></table>
<img src="/static/example.png" alt="Example figure">
</div><div role="tabpanel" id="chipset-17"><p>[VSR-1.1-003] MUST retain another setting.</p></div></div>
<h2 id="last">2. Last</h2><p>[GMS-VSR-2-001] MUST support the example.</p>
</article>"""


def fetched(body=BODY):
    return FetchedDocument(SOURCE, html.fromstring(body), 'Requirements', 'source-hash', 200, SOURCE.url)


def test_requirement_parse_progress_tracks_real_events():
    updates = []
    parsed = parse_gms_requirements(fetched(), on_progress=lambda done, total: updates.append((done, total)))
    assert parsed == parse_gms_requirements(fetched())
    assert len(updates) > 2
    total = updates[0][1]
    assert total > 0
    assert updates[0] == (0, total) and updates[-1] == (total, total)
    assert all(t == total and 0 <= d <= t for d, t in updates)
    assert [d for d, _ in updates] == sorted({d for d, _ in updates})


def test_nested_sections_markers_tables_and_scope():
    parsed = parse_gms_requirements(fetched())
    by_id = {item.requirement_id: item for item in parsed.requirement_clauses}
    assert len(parsed.requirement_clauses) == 5
    clause = by_id['GMS-1.1-001']
    assert clause.change_version == 'Android 17' and clause.change_kind == 'added'
    assert json.loads(clause.version_mentions_json) == ['Android 16']
    assert clause.anchor_kind == 'clause' and clause.source_url.endswith('#GMS-1.1-001')
    assert clause.context_text == 'For devices with a supported feature:'
    assert 'nested setting' not in clause.original_text
    assert by_id['GMSX-1.1-002'].change_version == 'Android 17'
    repeated = [item for item in parsed.requirement_clauses if item.requirement_id == 'VSR-1.1-003']
    assert len({item.clause_key for item in repeated}) == 2
    assert {tuple(json.loads(item.scope_json)) for item in repeated} == {('chipset-16',), ('chipset-17',)}
    assert all(not item.change_kind for item in repeated)
    assert parsed.requirement_coverage['reference_only_ids'] == ['GMS-1-099']
    assert not parsed.requirement_coverage['missing_observed_ids']
    assert not parsed.requirement_coverage['coverage_complete']
    assert parsed.requirement_coverage['unclosed_markers'] == 0
    assert parsed.requirement_coverage['media'][0]['alt'] == 'Example figure'
    assert len(parsed.requirement_table_rows) == 1
    assert json.loads(parsed.requirement_table_rows[0].headers_json) == ['Device', 'Limits / Minimum', 'Limits / Maximum']
    assert 'GMS-VSR-2-001' not in next(item.text_excerpt for item in parsed.requirement_sections if item.number == '1.1')


def test_official_approval_window_question_selects_only_exact_version_rows(tmp_path):
    from features.gms.requirement_lookup import lookup_requirement_sections, policy_lookup_target

    headers = ('OS version (API level)', 'Android release', 'New DEVICE', 'New S/W BUILD ',
               'Handheld devices', 'Handheld Go and tablet devices',
               'Security backport end date', 'ACK support end dates')
    values = ('Release A', 'New device cutoff A', 'Android 19 launch',
              'Handheld expiry A', 'Go expiry A', 'Backport end A', 'ACK end A')
    table = '<table><tr>' + ''.join(
        f'<th>{label}<sup><a href="#software-build-note">4</a></sup></th>' if i == 3 else f'<th>{label}</th>'
        for i, label in enumerate(headers)
    ) + '</tr>{}</table>'
    def row(version):
        return '<tr>' + ''.join(f'<td>{value}</td>' for value in (version, *values)) + '</tr>'

    body = f"""<article class="devsite-article"><h2>2.1. Launch approval windows</h2>
    <h3 id="gms-approval-windows">GMS approval windows by release</h3>
    {table.format(row('17 (37)') + row('12L (32)') + row('12 (31)'))}
    <h4 id="gms-approval-windows-older-releases">Older releases</h4>
    {table.format(row('10 (29)'))}
    <ol><li id="software-build-note">A source note about software builds.<p>Additional condition.</p></li></ol>
    <h2>2.2. Platform fixes</h2><p>[GMS-2.2-001] MUST preserve the policy index.</p>
    </article>"""
    overview = policy_lookup_target('GMS认证窗口时间')
    assert overview == 'section:topic:GMS approval windows by release'
    assert policy_lookup_target('Android17 GMS 认证截止时间') == overview + ';android=17'
    assert policy_lookup_target('Android 17、12L GMS 安全回补结束时间') == overview + ';android=12L,17'
    assert policy_lookup_target('GMS认证要多久') == ''
    assert policy_lookup_target(f'{SOURCE.url}?authuser=2#gms_approval_windows_by_release') == SOURCE.url + '#gms-approval-windows'
    with closing(connect(tmp_path / 'approval.sqlite3')) as conn, conn:
        sync_source(conn, 1, fetched(body), force=True, timestamp='2026-12-01')
        ranges = lookup_requirement_sections(conn, overview)
        assert ranges['lookup_scope'] == 'policy_topic'
        current, legacy = ranges['sections']
        assert current['table_rows'][0]['values'][0] == '17 (37)'
        assert legacy['table_rows'][0]['values'][0] == '10 (29)'
        footnote, = current['structured_evidence']['tables'][0]['footnotes']
        assert footnote['source_url'] == SOURCE.url + '#software-build-note'
        assert footnote['text'] == 'A source note about software builds. Additional condition.'

        exact = lookup_requirement_sections(conn, overview + ';android=17')
        section, = exact['sections']
        version, = section['version_rows']
        assert version['values'][3] == 'Android 19 launch'
        assert version['android_version'] == '17'
        assert lookup_requirement_sections(conn, overview + ';android=18')['status'] == 'no_match'
        distinct = lookup_requirement_sections(conn, overview + ';android=12L')['sections'][0]
        assert [item['values'][0] for item in distinct['version_rows']] == ['12L (32)']


def test_agent_keywords_prefer_punctuation_and_prefix_matching_heading_over_unrelated_body(tmp_path):
    from features.gms.requirement_lookup import lookup_requirement_sections, policy_topic_target

    body = """<article class="devsite-article">
    <h2 id="terms">1.1. Definitions</h2>
    <p>Powered by Android boot screen requirement GMS may be found in another chapter.</p>
    <h3 id="region">Regional definitions</h3><p>Unrelated child section.</p>
    <h2 id="branding">1.2. Android branding</h2>
    <h3 id="bootup-screen">"Powered by Android" bootup screen</h3>
    <p>[GMS-1.2-001] MUST meet the relevant screen marking requirement.</p>
    </article>"""
    target = policy_topic_target('Google Partner 开机标识的 GMS 认证要求？',
                                 'Powered by Android boot screen requirement GMS')
    with closing(connect(tmp_path / 'topic.sqlite3')) as conn, conn:
        sync_source(conn, 1, fetched(body), force=True, timestamp='2026-12-01')
        answer = lookup_requirement_sections(conn, target)
        assert answer['topic_match'] == 'heading'
        only, = answer['sections']
        assert only['source_url'].endswith('#bootup-screen')
        assert only['clauses'][0]['requirement_id'] == 'GMS-1.2-001'


def test_exact_clause_lookup_keeps_launch_and_chipset_conditions(tmp_path, monkeypatch):
    from features.gms import requirement_lookup

    body = """<article class="devsite-article"><h2 id="vulkan">3.2.2 Vulkan</h2>
    <p>[GMS-VSR-3.2.2-001] MUST preserve the baseline feature.</p>
    <p>Start of requirements added in Android 17</p>
    <p>For devices launching with Android 17 or higher whose chipsets are set to API
    level 202604 or higher via ro.board.first_api_level or ro.board.api_level and support Vulkan:</p>
    <ul><li>[GMS-VSR-3.2.2-008] MUST declare the specified Vulkan dEQP level.</li></ul>
    <p>End of added requirements (GMS-VSR-3.2.2-008)</p>
    <p>[GMS-VSR-3.2.2-009] MUST preserve another feature.</p></article>"""
    query = requirement_lookup.policy_lookup_target(f"请参考 {SOURCE.url} 查询 GMS-VSR-3.2.2-008")
    assert query == 'section:GMS-VSR-3.2.2-008'
    monkeypatch.setattr(requirement_lookup, 'MAX_ROWS', 1)
    with closing(connect(tmp_path / 'lookup.sqlite3')) as conn, conn:
        sync_source(conn, 1, fetched(body), force=True, timestamp='2026-12-01')
        result = requirement_lookup.lookup_requirement_sections(conn, query)
        items = result['sections'][0]['clauses']
        assert [item['requirement_id'] for item in items] == ['GMS-VSR-3.2.2-008']
        assert items[0]['change_version'] == 'Android 17'
        assert 'launching with Android 17 or higher' in items[0]['context_text']
        assert 'level 202604 or higher via ro.board.first_api_level or ro.board.api_level and support Vulkan' in items[0]['context_text']
        after = requirement_lookup.lookup_requirement_sections(conn, 'section:GMS-VSR-3.2.2-009')
        assert after['sections'][0]['clauses'][0]['context_text'] == ''


def test_devsite_selector_indexes_all_panels_and_filters_exact_chipset(tmp_path):
    from features.gms import requirement_lookup

    panels = ''.join(f"""<section {'hidden' if version != 17 else ''}>
      <h3 id="chipset-{version}">CHIPSET-{version}</h3>
      <p>For CHIPSET-{version} with the example feature:</p>
      <ul><li>[VSR-3.2.2-008] MUST support level {version}.</li></ul>
      <table><tr><th>Level</th></tr><tr><td>{version}</td></tr></table>
      <p>Note: Applies to chipset {version} only.</p>
    </section>""" for version in range(17, 10, -1))
    body = f"""<article class="devsite-article"><h2 id="graphics">3. Graphics</h2>
    <p>VSR requirements</p><div><devsite-selector>{panels}
      <section><h3>Hide CHIPSET</h3></section></devsite-selector></div>
    <p>[GMS-VSR-3.2.2-008] MUST declare the device feature.</p></article>"""
    with closing(connect(tmp_path / 'selector.sqlite3')) as conn, conn:
        sync_source(conn, 1, fetched(body), force=True, timestamp='2026-12-01')
        status = requirement_lookup.read_requirement_index_status(conn)
        assert status['selector_coverage']['complete_for_response']
        assert status['selector_coverage']['observed'] == status['selector_coverage']['indexed'] == 8
        all_panels = requirement_lookup.lookup_requirement_sections(conn, 'section:VSR-3.2.2-008')
        assert len(all_panels['sections']) == 7 and not all_panels['truncated']
        query = requirement_lookup.policy_lookup_target('CHIPSET-16 的 VSR-3.2.2-008')
        result = requirement_lookup.lookup_requirement_sections(conn, query)
        assert result['requested_chipset'] == 'CHIPSET-16'
        section, = result['sections']
        assert section['selector_panel']['label'] == 'CHIPSET-16'
        assert section['title'] == '3. Graphics / VSR requirements / CHIPSET-16'
        assert section['table_rows'][0]['values'] == ['16']
        assert section['structured_evidence']['notes'][0]['text'] == 'Note: Applies to chipset 16 only.'
        clause, = section['clauses']
        assert json.loads(clause['scope_json']) == ['VSR requirements', 'CHIPSET-16']
        assert clause['context_text'].startswith('For CHIPSET-16')
        assert clause['original_text'].endswith('level 16.')
        query = requirement_lookup.policy_lookup_target('CHIPSET-17 的 GMS-VSR-3.2.2-008')
        assert query == 'section:GMS-VSR-3.2.2-008'
        device_clause, = requirement_lookup.lookup_requirement_sections(conn, query)['sections'][0]['clauses']
        assert json.loads(device_clause['scope_json']) == []


def test_feature_lookup_uses_exact_flag_and_requested_version_marker(tmp_path):
    from features.gms.requirement_lookup import lookup_requirement_sections, policy_lookup_target

    flag = 'android.software.opengles.deqp.level'
    body = f"""<article class="devsite-article"><h2>1. Graphics</h2>
    <p>Start of requirements added in Android 16</p>
    <p>[GMS-VSR-1-001] MUST declare {flag} at level 1.</p>
    <p>End of added requirements</p>
    <p>Start of requirements added in Android 17</p>
    <p>For devices launching with Android 17 and supporting the example graphics API:</p>
    <ul><li><span id="GMS-VSR-1-007">[GMS-VSR-1-007]</span> MUST declare {flag} at level 2.
    <table><tr><th>Value</th></tr><tr><td>2</td></tr></table></li>
    <li>[GMS-VSR-1-008] MUST declare android.software.vulkan.deqp.level at level 3.</li>
    <li>[GMS-VSR-1-009] MUST declare {flag}.extended at level 4.</li></ul>
    <p>End of added requirements</p></article>"""
    assert not policy_lookup_target(f'Android 17 CDD {flag} 要求')
    assert not policy_lookup_target(f'怎么查看 {flag}')
    query = policy_lookup_target(f'Android17 {flag}要求')
    assert query == f'section:feature:{flag};android=17'
    with closing(connect(tmp_path / 'features.sqlite3')) as conn, conn:
        doc = FetchedDocument(SOURCE, html.fromstring(body), 'Requirements', 'source-hash',
                              200, SOURCE.url + '?authuser=1')
        sync_source(conn, 1, doc, force=True, timestamp='2026-12-01')
        result = lookup_requirement_sections(conn, query)
        assert result['lookup_scope'] == 'feature_flag'
        assert result['feature_total_matches'] == 2 and result['feature_marked_matches'] == 1
        section, = result['sections']
        clause, = section['clauses']
        assert clause['requirement_id'] == 'GMS-VSR-1-007'
        assert clause['original_text'].endswith('level 2.')
        assert 'launching with Android 17' in clause['context_text']
        assert section['table_rows'][0]['values'] == ['2']
        assert not section['text']
        linked = lookup_requirement_sections(conn, SOURCE.url + '#GMS-VSR-1-007')
        assert linked['status'] == 'matched'


def test_unlabeled_panel_response_keeps_previous_policy_revision(tmp_path):
    from features.gms.requirement_lookup import read_requirement_index_status

    body = """<article class="devsite-article"><h2>1. Test</h2>
    <devsite-selector><section><p>[VSR-1-001] MUST keep a feature.</p></section></devsite-selector>
    </article>"""
    with closing(connect(tmp_path / 'selector.sqlite3')) as conn:
        with conn:
            sync_source(conn, 1, fetched(), force=True, timestamp='2026-12-01')
        with pytest.raises(ValueError, match='panels incomplete'), conn:
            sync_source(conn, 2, fetched(body), force=True, timestamp='2026-12-02')
        assert read_requirement_index_status(conn)['indexed_run_id'] == 1


def test_response_without_any_panels_keeps_previous_tabbed_revision(tmp_path):
    from features.gms.requirement_lookup import read_requirement_index_status

    body = """<article class="devsite-article"><h2>1. Test</h2>
    <devsite-selector><section><h3>CHIPSET-17</h3>
    <p>[VSR-1-001] MUST keep a feature.</p></section></devsite-selector></article>"""
    with closing(connect(tmp_path / 'selector.sqlite3')) as conn:
        with conn:
            sync_source(conn, 1, fetched(body), force=True, timestamp='2026-12-01')
        with pytest.raises(ValueError, match='selector panels missing'), conn:
            sync_source(conn, 2, fetched(), force=True, timestamp='2026-12-02')
        status = read_requirement_index_status(conn)
        assert status['indexed_run_id'] == 1
        assert status['selector_coverage']['indexed'] == 1


def test_legacy_version_markers_follow_their_document_container():
    body = """<article class="devsite-article"><h2 id="graphics">3. Graphics</h2>
    <p>VSR requirements</p><devsite-selector>
      <section><h3>CHIPSET-15</h3>
        <div class="change-header">Start of Android 15 requirements</div>
        <div class="old-version old-version-section">
          <div class="change-header">Start of Android 14 requirements</div>
          <p>[VSR-3-001] MUST use the earlier level.</p>
        </div>
        <div class="new-version new-version-section">
          <h4 class="new-version-section" id="android-15">Start of Android 15 requirements</h4>
          <p>[VSR-3-002] MUST use the new level.</p>
        </div>
        <p>[VSR-3-003] MUST use the panel level.</p>
      </section>
      <section><h3>CHIPSET-16</h3><p>[VSR-3-004] MUST use another level.</p></section>
    </devsite-selector><p>[VSR-3-005] MUST use the global level.</p></article>"""
    parsed = parse_gms_requirements(fetched(body))
    by_id = {clause.requirement_id: clause for clause in parsed.requirement_clauses}
    assert [by_id[f'VSR-3-00{i}'].change_version for i in range(1, 6)] == [
        'Android 14', 'Android 15', 'Android 15', '', '',
    ]
    assert by_id['VSR-3-002'].source_url.endswith('#android-15')
    assert by_id['VSR-3-003'].section_title == '3. Graphics / VSR requirements / CHIPSET-15'
    assert not parsed.requirement_coverage['unclosed_markers']
    assert not parsed.requirement_coverage['orphan_end_markers']


def test_publish_derived_index_with_scan_records(tmp_path):
    with closing(connect(tmp_path / 'gms.sqlite3')) as conn, conn:
        doc = fetched()
        sync_source(conn, 1, doc, force=True, timestamp='2026-01-01')
        assert conn.execute('SELECT count(*) FROM gms_update_requirement_clauses').fetchone()[0] == 5
        row = conn.execute('SELECT coverage_json FROM gms_update_requirement_coverage').fetchone()
        assert json.loads(row[0])['clause_candidates'] == 5
        _, changes, _ = sync_source(conn, 2, doc, force=True, timestamp='2026-01-02')
        assert changes == 0
        assert conn.execute('SELECT run_id FROM gms_update_requirement_coverage').fetchone()[0] == 2


def test_table_ids_media_and_duplicate_anchors_are_not_verified_clauses():
    parsed = parse_gms_requirements(fetched("""<article class="devsite-article">
        <h2 id="chapter">1. Chapter</h2>
        <div id="GMS-1-001">Unrelated anchor</div>
        <p id="GMS-1-001">[GMS-1-001] MUST preserve feature.</p>
        <table><tr><th>Rule</th><th>Context</th></tr>
        <tr><td>[GMS-1-002]</td><td>See this figure <img src="/example.png"></td></tr></table>
        </article>"""))
    coverage = parsed.requirement_coverage
    assert len(parsed.requirement_clauses) == 1
    assert parsed.requirement_clauses[0].anchor_kind == 'section'
    assert coverage['duplicate_anchor_count'] == 1
    assert coverage['table_only_definition_candidates'] == ['GMS-1-002']
    assert 'GMS-1-002' not in coverage['missing_observed_ids']
    assert coverage['media_inventory_count'] == 1
    assert not coverage['applicability_verified']
    assert not coverage['original_document_verified']
    assert not coverage['coverage_complete']


def test_low_ram_section_lookup_preserves_table_note_and_real_anchor(tmp_path):
    from features.gms.requirement_lookup import lookup_requirement_sections, policy_lookup_target

    body = """<article class="devsite-article"><h2>10. Performance</h2>
    <h3 id="low-ram">Declare Low RAM devices</h3>
    <p>Start of requirements changed in Android 17</p>
    <p>[GMS-10.0-001] Example low memory declaration.</p>
    <p>Note: Example upgrade restriction.</p>
    <table><tr><th>OS Version</th><th>Must be Low RAM</th><th>Optionally Low RAM</th>
    <th>Not qualified for GMS</th></tr><tr><td>Android 16 or higher</td><td>3 GB</td><td>4 GB</td>
    <td>Less than 3 GB</td></tr></table><p>Example footnote.</p>
    <p>End of changed requirements</p><h3>Next section</h3><p>Unrelated text.</p></article>"""
    with closing(connect(tmp_path / 'lookup.sqlite3')) as conn, conn:
        sync_source(conn, 1, fetched(body), force=True, timestamp='2026-01-01')
        url = SOURCE.url + '#low-ram'
        assert policy_lookup_target(url) == url
        assert policy_lookup_target('过GMS认证，Android17设备RAM要求，Go和非Go') == 'section:Low RAM;android=17'
        assert policy_lookup_target('Android CDD RAM') == ''
        assert policy_lookup_target('GMS 测试进程消耗了 3 GB 内存，怎么排查？') == ''
        for query in (url, 'section:GMS-10.0-001', 'section:Low RAM'):
            data = lookup_requirement_sections(conn, query)
            assert data['status'] == 'matched'
            assert not data['coverage_complete']
            section = data['sections'][0]
            assert section['source_url'] == url
            assert 'Example upgrade restriction' in section['text']
            assert 'Example footnote' in section['text']
            assert 'Unrelated text' not in section['text']
            assert section['table_rows'][0]['values'] == ['Android 16 or higher', '3 GB', '4 GB', 'Less than 3 GB']
        assert lookup_requirement_sections(conn, SOURCE.url + '#missing')['status'] == 'anchor_not_indexed'
        assert lookup_requirement_sections(conn, 'https://example.com/#low-ram')['status'] == 'anchor_required'


def test_protected_section_lookup_requires_human_and_elevated_session(monkeypatch):
    from unittest.mock import Mock

    import pytest
    from fastapi import HTTPException, Response

    from features.gms import queries

    connect_db = Mock()
    monkeypatch.setattr(queries, '_get_db', connect_db)
    elevated = Mock(side_effect=HTTPException(403))
    human = Mock()
    monkeypatch.setattr(queries, 'require_elevated_admin', elevated)
    monkeypatch.setattr(queries, 'require_human_principal', human)
    with pytest.raises(HTTPException) as exc:
        queries.list_gms_requirement_clauses(None, Response(), q='section:Low RAM')
    assert exc.value.status_code == 403
    human.assert_not_called()
    connect_db.assert_not_called()
    elevated.side_effect = None
    human.side_effect = HTTPException(403)
    with pytest.raises(HTTPException) as exc:
        queries._require_human_policy_read(None, Response())
    assert exc.value.status_code == 403
    connect_db.assert_not_called()


def test_empty_policy_index_distinguishes_failed_scan(tmp_path):
    from features.gms.requirement_lookup import lookup_requirement_sections

    with closing(connect(tmp_path / 'empty.sqlite3')) as conn, conn:
        assert lookup_requirement_sections(conn, 'section:Low RAM')['status'] == 'not_indexed'
        conn.execute(
            """INSERT INTO gms_update_source_results
            (run_id,source_key,state,discovered,fetched,parsed,error)
            VALUES (2,'gms_requirements','failed',1,1,0,'internal failure detail')"""
        )
        result = lookup_requirement_sections(conn, 'section:Low RAM')
        assert result['status'] == 'scan_failed'
        assert result['latest_scan']['fetched'] == 1
        assert result['latest_scan']['parsed'] == 0
        assert 'error' not in result['latest_scan']
        assert not result['latest_scan_confirmed']


def test_partner_auth_failure_keeps_last_good_requirements_index(tmp_path, monkeypatch):
    import requests

    from features.gms import scanner
    from features.gms.requirement_lookup import lookup_requirement_sections

    db = tmp_path / 'policy.sqlite3'
    response = requests.Response()
    response.url = SOURCE.url
    response.status_code = 200
    response._content = BODY.encode()
    monkeypatch.setattr(requests.Session, 'get', lambda *_args, **_kwargs: response)
    monkeypatch.setattr('features.gms.fetching.fetch_partner_android.launch_login_browser', lambda *_args, **_kwargs: False)
    ready = scanner.run_scan(db, keys=[SOURCE.key], session_factory=lambda _: requests.Session())
    response.status_code = 404
    failed = scanner.run_scan(db, keys=[SOURCE.key], session_factory=lambda _: requests.Session())
    assert ready['state'] == 'completed' and failed['state'] == 'failed'
    with closing(connect(db)) as conn:
        result = lookup_requirement_sections(conn, 'section:VSR-1.1-003;chipset=17')
    assert result['refresh_status'] == 'partner_session_unverified'
    assert result['indexed_run_id'] == ready['run_id']
    assert result['latest_scan']['run_id'] == failed['run_id']
    assert not result['latest_scan_confirmed']
    assert result['index_consistent']
    assert result['status'] == 'matched' and result['sections'][0]['clauses'][0]['original_text'].endswith('another setting.')


def test_feature_lookup_keeps_promoted_device_requirement_beside_marked_chipset(tmp_path):
    from features.gms.requirement_lookup import lookup_requirement_sections, policy_followup_target

    flag = 'android.software.vulkan.deqp.level'
    body = f'''<article class="devsite-article"><h2>3. Vulkan dEQP test conformance</h2>
    <devsite-selector><section><h3>DEVICE</h3>
    <p>DEVICEs launching with Android 17 or higher and with CHIPSETs that support Vulkan:</p>
    <p>[GMS-VSR-3.2.2-008] MUST provide the {flag} feature flag, with version 132776705 or higher.</p>
    </section></devsite-selector>
    <devsite-selector><section><h3>CHIPSET-17</h3>
    <p>Start of requirements added in Android 17</p>
    <p>[VSR-3.2.2-008] MUST provide the {flag} feature flag, with version 132776705 or higher.</p>
    <p>End of added requirements</p></section><section hidden><h3>CHIPSET-16</h3>
    <p>[VSR-3.2.2-008] MUST provide the {flag} feature flag, with version 123456789 or higher.</p>
    </section></devsite-selector></article>'''
    with closing(connect(tmp_path / 'policy.sqlite3')) as conn, conn:
        sync_source(conn, 1, fetched(body), force=True, timestamp='2026-12-02')
        query = f'section:feature:{flag};android=17'
        result = lookup_requirement_sections(conn, query)
        assert result['feature_marked_matches'] == result['feature_applicability_matches'] == 1
        selected = {section['selector_panel']['label']: section['clauses'][0] for section in result['sections']}
        assert set(selected) == {'DEVICE', 'CHIPSET-17'}
        assert selected['DEVICE']['version_match_basis'] == 'scope_condition'
        assert selected['DEVICE']['change_version'] == ''
        assert selected['CHIPSET-17']['version_match_basis'] == 'revision_marker'
        assert all('132776705' in clause['original_text'] for clause in selected.values())
        previous = lookup_requirement_sections(conn, policy_followup_target(query, '那 CHIPSET-16 呢？'))
        assert [section['selector_panel']['label'] for section in previous['sections']] == ['CHIPSET-16']
        topic = 'section:topic:Vulkan dEQP level;android=17'
        matching_topic = lookup_requirement_sections(conn, topic)
        assert matching_topic['topic_match'] == 'heading_candidate'
        assert {section['selector_panel']['label'] for section in matching_topic['sections']
                if section['selector_panel']} == {'DEVICE', 'CHIPSET-17'}
        previous_topic = lookup_requirement_sections(conn, policy_followup_target(topic, '那 CHIPSET-16 呢？'))
        assert [section['selector_panel']['label'] for section in previous_topic['sections']] == ['CHIPSET-16']


def test_case_distinct_table_rows_and_tab_ids_publish_without_key_collisions(tmp_path):
    doc = fetched("""<article class="devsite-article">
        <h2 id="low-ram">Example requirements</h2>
        <div role="tabpanel" id="Device-A"><p>[GMS-1-001] Example A.</p></div>
        <div role="tabpanel" id="device-a"><p>[GMS-1-001] Example B.</p></div>
        <table><tr><th>Feature</th></tr><tr><td>Enabled</td></tr>
        <tr><td>enabled</td></tr></table>
        <img src="https://[invalid" alt="Unresolved link">
        </article>""")
    parsed = parse_gms_requirements(doc)
    assert len({item.clause_key for item in parsed.requirement_clauses}) == 2
    assert len({item.row_key for item in parsed.requirement_table_rows}) == 2
    assert parsed.requirement_coverage['unresolved_media'] == 1
    with closing(connect(tmp_path / 'collision.sqlite3')) as conn, conn:
        sync_source(conn, 1, doc, force=True, timestamp='2026-01-01')
        assert conn.execute('SELECT count(*) FROM gms_update_requirement_table_rows').fetchone()[0] == 2
        assert conn.execute('SELECT count(*) FROM gms_update_requirement_clauses').fetchone()[0] == 2


def test_low_ram_declaration_excludes_preload_and_other_memory_sections(tmp_path):
    from features.gms.requirement_lookup import lookup_requirement_sections, policy_lookup_target

    body = """<article class="devsite-article">
    <h2>4. Preload</h2><h3 id="module-preload-requirements-for-low-ram-devices">
    Module preload requirements for low RAM devices</h3>
    <p>[GMS-4.2.2-001] Example preload rule.</p>
    <table><tr><th>Module</th></tr><tr><td>Example module</td></tr></table>
    <h2>10. Performance</h2><h3 id="low-ram">Declare Low RAM devices</h3>
    <p>[GMS-10.0-001] Example declaration rule.</p>
    <table><tr><th>OS Version</th><th>Must be Low RAM</th><th>Optionally Low RAM</th>
    <th>Not qualified for GMS</th></tr><tr><td>Android 16 or higher</td>
    <td>3 GB</td><td>4 GB</td><td>Less than 3 GB</td></tr></table>
    <h3>RAM usage</h3><p>Other Low RAM guidance.</p></article>"""
    with closing(connect(tmp_path / 'precise.sqlite3')) as conn, conn:
        sync_source(conn, 1, fetched(body), force=True, timestamp='2026-01-01')
        result = lookup_requirement_sections(conn, 'section:Low RAM')
        assert len(result['sections']) == 1
        section = result['sections'][0]
        assert section['source_url'].endswith('#low-ram')
        assert section['clauses'][0]['requirement_id'] == 'GMS-10.0-001'
        assert section['table_rows'][0]['values'] == ['Android 16 or higher', '3 GB', '4 GB', 'Less than 3 GB']
        assert 'Example preload rule' not in section['text']
        query = policy_lookup_target('GMS Low RAM 模块预装要求')
        assert query == 'section:Module preload requirements for low RAM devices'
        preload = lookup_requirement_sections(conn, query)
        assert preload['sections'][0]['source_url'].endswith('#module-preload-requirements-for-low-ram-devices')
        conn.execute("DELETE FROM gms_update_requirement_clauses WHERE requirement_id='GMS-10.0-001'")
        coverage = json.loads(conn.execute('SELECT coverage_json FROM gms_update_requirement_coverage').fetchone()[0])
        coverage['section_anchors'] = {k: v for k, v in coverage['section_anchors'].items() if v != 'low-ram'}
        conn.execute('UPDATE gms_update_requirement_coverage SET coverage_json=?', (json.dumps(coverage),))
        assert lookup_requirement_sections(conn, 'section:Low RAM')['status'] == 'no_match'


def test_ram_lookup_isolates_legacy_mixed_section_and_selects_version(tmp_path):
    from features.gms.requirement_lookup import lookup_requirement_sections

    doc = fetched("""<article class="devsite-article">
        <h3 id="low-ram">Declare Low RAM devices</h3>
        <p>[GMS-10.0-001] Example declaration.</p>
        <table><tr><th>OS Version</th><th>Must be Low RAM</th><th>Optionally Low RAM</th>
        <th>Not qualified for GMS</th></tr>
        <tr><td>Android 16 or higher</td><td>Example A</td><td>Example B</td><td>Example C</td></tr>
        <tr><td>Android 15</td><td>Old A</td><td>Old B</td><td>Old C</td></tr></table>
        <p>Note: Example note.</p>
        <p>[GMS-10.4-001] Example storage.</p>
        <table><tr><th>OS Version</th><th>Flash storage size</th></tr>
        <tr><td>Android 15 or higher</td><td>Example storage value</td></tr></table></article>""")
    with closing(connect(tmp_path / 'mixed.sqlite3')) as conn, conn:
        sync_source(conn, 1, doc, force=True, timestamp='2026-01-01')
        for query in ('section:Low RAM;android=17', 'section:GMS-10.0-001', SOURCE.url + '#low-ram'):
            result = lookup_requirement_sections(conn, query)
            section = result['sections'][0]
            assert section['context_limited']
            assert [clause['requirement_id'] for clause in section['clauses']] == ['GMS-10.0-001']
            assert len(section['table_rows']) == 2
            assert 'Example storage' not in str(section)
            assert not section['text']
            if result['requested_android_version'] == 17:
                assert len(section['version_rows']) == 1
                assert section['version_rows'][0]['values'][1] == 'Example A'


def test_semantic_heading_creates_section_and_table_text_is_not_duplicated():
    parsed = parse_gms_requirements(fetched("""<article class="devsite-article">
        <h3 id="low-ram">Declare Low RAM devices</h3>
        <p>[GMS-10.0-001] Example declaration.</p>
        <table><tr><th>Limit</th></tr><tr><td>Unique cell value</td></tr></table>
        <div role="heading" aria-level="3" id="storage">10.4. Storage</div>
        <p>[GMS-10.4-001] Example storage.</p></article>"""))
    first, second = parsed.requirement_clauses
    assert first.section_key != second.section_key
    assert parsed.requirement_table_rows[0].section_key == first.section_key
    assert 'Unique cell value' not in next(s.text_excerpt for s in parsed.requirement_sections
                                           if s.section_key == first.section_key)



def test_versioned_ram_lookup_retrieves_other_sections_without_merging_thresholds(tmp_path):
    from features.gms.requirement_lookup import lookup_requirement_sections, policy_lookup_target

    body = """<article class="devsite-article">
    <h3 id="low-ram">Declare Low RAM devices</h3>
    <p>[GMS-10.0-001] Example RAM declaration.</p>
    <table><tr><th>OS Version</th><th>Must be Low RAM</th><th>Optionally Low RAM</th>
    <th>Not qualified for GMS</th></tr>
    <tr><td>Android 16 or higher</td><td>A</td><td>B</td><td>C</td></tr></table>
    <h3 id="page">Page size</h3><p>Devices with 8 GB of RAM:</p>
    <p>[GMS-VSR-3.14-003] STRONGLY RECOMMENDED to enable an example option.</p>
    <p>Note: an additional RAM condition applies.</p>
    <h3 id="feature">Feature preload</h3>
    <p>[GMS-7.21-002] MUST preload an example APK if they have 4 GB of RAM.</p>
    <h3 id="notes">Other notes</h3><p>Note: RAM has a separate condition.</p>
    <h3 id="unrelated">Unrelated</h3><p>[GMS-2-001] Example program.</p>
    </article>"""
    with closing(connect(tmp_path / 'ram-overview.sqlite3')) as conn, conn:
        sync_source(conn, 1, fetched(body), force=True, timestamp='2026-01-01')
        result = lookup_requirement_sections(
            conn, policy_lookup_target('GMS Android16设备RAM要求，Go版和非Go版'))
        assert [s['source_url'].split('#')[-1] for s in result['sections']] == ['low-ram']
        related = result['related_ram']
        assert related['section_matches'] == 3
        assert related['clause_matches'] == 2
        assert not related['applicability_verified'] and not related['coverage_complete']
        by_anchor = {s['source_url'].split('#')[-1]: s for s in related['sections']}
        assert set(by_anchor) == {'page', 'feature', 'notes'}
        assert '8 GB of RAM' in by_anchor['page']['clauses'][0]['context_text']
        assert '4 GB of RAM' in by_anchor['feature']['clauses'][0]['original_text']
        assert by_anchor['notes']['fragments']
        assert lookup_requirement_sections(conn, 'section:GMS-10.0-001')['related_ram'] is None


def test_deleted_revision_text_never_enters_active_clause_or_table():
    doc = fetched("""<article class="devsite-article">
        <h3 id="example">Example requirements</h3>
        <p><span>[GMS-1-001] MUST support Android <del>12</del><ins>17</ins>
        and <span style="text-decoration: line-through">old</span> new mode.</span></p>
        <table><tr><th>Version</th><th>Limit</th></tr>
        <tr><td>Android <span><s>12</s>17</span></td><td><del>1</del>2 GB</td></tr></table>
        <p>Note: Retain this note.</p></article>""")
    parsed = parse_gms_requirements(doc)
    clause = parsed.requirement_clauses[0]
    assert 'Android 17' in clause.original_text
    assert '12' not in clause.original_text and 'old' not in clause.original_text
    assert json.loads(parsed.requirement_table_rows[0].values_json) == ['Android 17', '2 GB']
    assert 'Retain this note' in parsed.requirement_sections[0].text_excerpt
    assert '12' in html.tostring(doc.doc, encoding='unicode')
    assert parsed.requirement_coverage['revision_text_scope'] == 'active_markup_only'
    assert parsed.requirement_coverage['removed_revision_nodes'] == 4


def test_device_ram_candidates_prioritize_go_definition_and_exclude_subsystem_memory(tmp_path):
    from features.gms.requirement_lookup import lookup_requirement_sections

    doc = fetched("""<article class="devsite-article">
        <h3 id="low-ram">Declare Low RAM devices</h3>
        <p>[GMS-10.0-001] Example declaration.</p>
        <h3 id="apf">Android Packet Filtering</h3>
        <p>[GMS-2-001] MUST indicate APF RAM.</p>
        <h3 id="feature">Feature requirements</h3>
        <p>[GMS-3-001] Example feature with 8 GB RAM.</p>
        <h3 id="definitions">Definitions</h3>
        <p>A Go device is a class of low-memory devices.</p></article>""")
    with closing(connect(tmp_path / 'scope.sqlite3')) as conn, conn:
        sync_source(conn, 1, doc, force=True, timestamp='2026-01-01')
        result = lookup_requirement_sections(conn, 'section:Low RAM;android=16')
        related = result['related_ram']
        assert related['excluded_subsystem_sections'] == 1
        assert related['sections'][0]['source_url'].endswith('#definitions')
        assert related['sections'][0]['go_definition']
        assert all(not item['source_url'].endswith('#apf') for item in related['sections'])
        assert not related['applicability_verified']


def test_ram_version_scope_is_conservative():
    from features.gms.requirement_lookup import _ram_candidate_version

    assert _ram_candidate_version("MUST use example.", "DEVICEs running Android 13 or higher:", 16) == "version_match"
    assert _ram_candidate_version("MUST use example.", "DEVICEs launching with Android 17 or higher:", 16) == "other_version"
    assert _ram_candidate_version("MUST use example.", "CHIPSETs that set ro.board.api_level to 202504:", 16) == "unverified"
    assert _ram_candidate_version("DEVICEs running Android 10 MUST use example.", "", 16) == "other_version"
    assert _ram_candidate_version("MUST use example.", "DEVICEs running Android 12 17 or higher:", 16) == "unverified"


def test_removed_marker_preserves_historical_status():
    parsed = parse_gms_requirements(fetched("""<article class="devsite-article">
        <h3>Example</h3><p>Start of requirements removed in Android 17</p>
        <p>[GMS-1-001] Historical example.</p><p>End of removed requirements</p>
        <p>[GMS-1-002] Another example.</p></article>"""))
    first, second = parsed.requirement_clauses
    assert (first.change_kind, first.change_version) == ('removed', 'Android 17')
    assert not second.change_kind
    assert not parsed.requirement_coverage['historical_applicability_verified']
    assert not parsed.requirement_coverage['unclosed_markers']



def test_policy_index_integrity_checks_all_record_families(tmp_path):
    from features.gms.requirement_lookup import lookup_requirement_sections, requirement_index_consistent

    with closing(connect(tmp_path / 'integrity.sqlite3')) as conn, conn:
        sync_source(conn, 1, fetched(), force=True, timestamp='2026-01-01')
        coverage = json.loads(conn.execute(
            'SELECT coverage_json FROM gms_update_requirement_coverage').fetchone()[0])
        assert requirement_index_consistent(conn, coverage)
        conn.execute('DELETE FROM gms_update_requirement_table_rows')
        assert not requirement_index_consistent(conn, coverage)
        result = lookup_requirement_sections(conn, 'section:GMS-1.1-001')
        assert not result['index_consistent']
        assert not result['latest_scan_confirmed']


def test_policy_table_notes_and_explicit_footnotes_are_revision_bound(tmp_path):
    from features.gms.requirement_lookup import lookup_requirement_sections

    doc = fetched("""<article class="devsite-article">
      <h3 id="rules">Example rules</h3>
      <p>[GMS-1-001] MUST satisfy the example.</p>
      <table><tr><th>Limit</th></tr><tr><td>Example <a href="#fn1">1</a></td></tr></table>
      <p id="fn1">Footnote: Only for example devices.</p>
      <p>Note: Additional example.</p>
      <p>[GMS-1-002] MUST satisfy another example.</p>
      <h3 id="other">Other section</h3><p>Note: Unrelated note.</p>
      </article>""")
    with closing(connect(tmp_path / 'structured.sqlite3')) as conn, conn:
        sync_source(conn, 1, doc, force=True, timestamp='2026-01-01')
        section = lookup_requirement_sections(conn, 'section:GMS-1-001')['sections'][0]
        evidence = section['structured_evidence']
        first = next(c for c in section['clauses'] if c['requirement_id'] == 'GMS-1-001')
        assert evidence['tables'][0]['clause_key'] == first['clause_key']
        assert evidence['notes'][0]['association'] == 'explicit_anchor'
        assert evidence['notes'][0]['linked_tables'] == [evidence['tables'][0]['table_index']]
        assert evidence['notes'][0]['text'] == 'Footnote: Only for example devices.'
        assert evidence['notes'][1]['association'] == 'adjacent_candidate'
        assert all('Unrelated' not in n['text'] for n in evidence['notes'])
        assert not evidence['applicability_verified']


def test_nested_footnote_fragments_keep_explicit_anchor_and_offsets():
    parsed = parse_gms_requirements(fetched("""<article class="devsite-article">
    <h2 id="policy">1. Policy</h2>
    <p>[GMS-1-001] MUST meet the limit.</p>
    <table><tr><th>Limit</th></tr><tr><td>4 GB <a href="#fn1">1</a></td></tr></table>
    <div id="fn1" role="doc-footnote"><p>Only handheld devices.</p>
    <p>Except devices meeting the alternate requirement.</p></div>
    <p>[GMS-1-002] MUST retain the setting.</p></article>"""))
    section = parsed.requirement_sections[0]
    links = parsed.requirement_coverage['section_evidence_links'][section.section_key]
    notes = links['notes']
    assert [note['anchor'] for note in notes] == ['fn1', 'fn1']
    assert [section.text_excerpt[note['start']:note['end']] for note in notes] == [
        'Only handheld devices.', 'Except devices meeting the alternate requirement.',
    ]
    assert links['tables'][0]['local_links'] == ['fn1']
    assert all(note['table_index'] == links['tables'][0]['table_index'] for note in notes)
    assert parsed.requirement_clauses[-1].context_text != 'Except devices meeting the alternate requirement.'
