"""Guide screenshot annotation input contracts without launching Chromium."""

import runpy
from pathlib import Path
from unittest.mock import Mock

import pytest


@pytest.fixture
def guide_script(monkeypatch):
    # The generator imports Playwright at module scope; annotation contracts
    # never launch Chromium, so a host without Playwright skips instead of
    # failing collection.
    pytest.importorskip("playwright.sync_api")
    directory = Path(__file__).resolve().parents[2] / 'tools' / 'scripts' / 'docs'
    monkeypatch.syspath_prepend(str(directory))
    return runpy.run_path(str(directory / 'generate_guide_screenshots.py'))


def test_annotations_preserve_number_selector_mapping(guide_script):
    frame = Mock()
    guide_script['annotate'](frame, [('1', '#source'), ('3', '#submit')])
    expected = [{'selector': '#source', 'number': '1'}, {'selector': '#submit', 'number': '3'}]
    assert frame.evaluate.call_count == 2
    for call in frame.evaluate.call_args_list:
        assert call.args == (guide_script['ANNOTATION_SCRIPT'], expected)


@pytest.mark.parametrize('items', [[], [('0', '#a')], [('x', '#a')], [('1', '#a'), ('1', '#b')]])
def test_annotations_reject_invalid_step_numbers_before_rendering(guide_script, items):
    frame = Mock()
    with pytest.raises(ValueError, match='step numbers'):
        guide_script['annotate'](frame, items)
    frame.evaluate.assert_not_called()
    frame.wait_for_timeout.assert_not_called()


def test_caption_steps_match_annotations_and_explicit_scroll_instructions(guide_script):
    validate = guide_script['validate_guide_steps']
    validate({1, 3}, ['选择设备', '向下滚动到目标配置', '提交'])
    validate({1}, ['选择设备', '向下滚动到目标配置', '同一节选择限制'])
    with pytest.raises(ValueError, match='no corresponding caption'):
        validate({1, 4}, ['选择设备', '提交'])
    with pytest.raises(ValueError, match='step 2'):
        validate({1}, ['选择设备', '提交'])
