from foundation.retrieval import passage_match, split_document


def test_heading_paths_and_offsets_ignore_fenced_headings():
    text = "# Configuration\nIntro\n\n" + "\x60\x60\x60sh\n# not a heading\nls\n\x60\x60\x60\n\n" + "## Limits\nDetails"
    chunks = split_document(text)
    assert [chunk.heading for chunk in chunks] == ["Configuration", "Configuration / Limits"]
    assert "not a heading" in text[chunks[0].start:chunks[0].end]
    assert "".join(text[chunk.start:chunk.end] for chunk in chunks) == text


def test_large_section_coverage_has_no_empty_tail_or_gaps():
    text = "x" * 2100
    chunks = split_document(text)
    assert [(chunk.start, chunk.end) for chunk in chunks] == [(0, 1200), (1000, 2100)]
    assert all(chunk.end - chunk.start <= 1200 for chunk in chunks)


def test_exact_acronym_is_not_a_substring_of_another_identifier():
    assert passage_match("VBA mechanism", "", "VBA", ["VBA"])[2]
    assert passage_match("VBAT mechanism", "", "VBA", ["VBA"])[0] == 0
    assert passage_match("VBA机制", "", "VBA", ["VBA"])[2]
    assert passage_match("支持区域配置", "", "区域配置", ["区域配置"])[2]
