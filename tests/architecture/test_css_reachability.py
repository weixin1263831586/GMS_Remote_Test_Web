"""No CSS class may outlive the markup that renders it.

Dead selectors are the residue of deleted features: they keep a token alive in
review, invite reuse of a retired visual, and hide which selectors the theme
actually needs. The reachability rule and its composition handling live in
:mod:`tests.architecture.css_reachability`.
"""

from __future__ import annotations

import unittest

from tests.architecture.css_reachability import unreferenced_classes


class CssReachabilityTests(unittest.TestCase):
    def test_every_declared_class_is_rendered_somewhere(self):
        report = unreferenced_classes()
        offenders = ';\n'.join(
            f'{path}: {", ".join("." + name for name in dead)}'
            for path, dead in report.items()
        )
        self.assertEqual(report, {}, f'unreferenced CSS selectors:\n{offenders}')

    def test_reachability_keeps_dynamic_names_alive_without_blanket_exemptions(self):
        """A composed name must resolve through its prefix, never through a whitelist."""
        import re

        from tests.architecture.css_reachability import _is_reachable, _source_blob

        blob = _source_blob()
        tokens = set(re.findall(r'[A-Za-z_][\w-]*', blob))
        markers = {
            match.group(1)
            for match in re.finditer(r'([A-Za-z][\w-]*?[-_]{1,2})(?=[\'"`$])', blob)
        }
        # log-${type} and is-${tone} are rendered compositions.
        self.assertTrue(_is_reachable('log-error', tokens, markers))
        self.assertTrue(_is_reachable('is-high', tokens, markers))
        # A class nothing renders and no prefix composes must stay dead.
        self.assertFalse(_is_reachable('totally-made-up-class', tokens, markers))


if __name__ == '__main__':
    unittest.main()
