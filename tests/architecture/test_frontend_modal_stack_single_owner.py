"""Architecture gate: forbid new duplicate modal stack controllers under features/*/ui/."""

from __future__ import annotations

from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
FEATURES_ROOT = REPO_ROOT / "features"

# Ratchet ceiling: only features/cluster/ui/modal-controller.js (hidden-attribute
# adapter) is grandfathered. All other embedded pages must use
# web/static/js/embedded-ui/modal-controller.js; shell pages use web/static/js/modal.js.
ALLOWED_FEATURE_MODAL_CONTROLLERS = frozenset({
    "features/cluster/ui/modal-controller.js",
})


def test_no_new_duplicate_modal_controllers_in_features_ui() -> None:
    """Reject any new modal-controller.js or custom focus-trap stack under features/*/ui/."""
    found_controllers = {
        path.relative_to(REPO_ROOT).as_posix()
        for path in FEATURES_ROOT.rglob("modal-controller*.js")
    }
    unexpected = sorted(found_controllers - ALLOWED_FEATURE_MODAL_CONTROLLERS)
    assert not unexpected, (
        "Do not duplicate modal stack controllers under features/*/ui/; "
        "reuse web/static/js/embedded-ui/modal-controller.js instead:\n"
        + "\n".join(unexpected)
    )


def test_focusable_selector_single_source_in_modal_lifecycle() -> None:
    """ModalLifecycle owns FOCUSABLE_SELECTOR; embedded/feature controllers must not duplicate it."""
    lifecycle_src = (REPO_ROOT / "web/static/js/modal-lifecycle.js").read_text(encoding="utf-8")
    assert "const FOCUSABLE_SELECTOR =" in lifecycle_src
    assert "FOCUSABLE_SELECTOR," in lifecycle_src

    checked_paths = [
        REPO_ROOT / "web/static/js/embedded-ui/modal-controller.js",
        *sorted(FEATURES_ROOT.rglob("ui/**/*.js")),
    ]
    violations: list[str] = []
    for path in checked_paths:
        if not path.is_file():
            continue
        src = path.read_text(encoding="utf-8")
        if "FOCUSABLE_SELECTOR = [" in src:
            violations.append(path.relative_to(REPO_ROOT).as_posix())

    assert not violations, (
        "Do not duplicate FOCUSABLE_SELECTOR literals outside web/static/js/modal-lifecycle.js; "
        "read ModalLifecycle.FOCUSABLE_SELECTOR instead:\n"
        + "\n".join(violations)
    )
