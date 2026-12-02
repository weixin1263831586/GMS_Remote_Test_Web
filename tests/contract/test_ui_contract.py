import unittest

from tests.contract.snapshot_tools import read_json, ui_controls, ui_source_groups


class UiContractTests(unittest.TestCase):
    def test_gerrit_contract_includes_rendered_controls(self):
        controls = ui_controls(ui_source_groups())["gerrit-dashboard"]
        self.assertTrue(
            {"owner", "personalProfile", "departmentProfile"} <= set(controls["ids"])
        )
        self.assertTrue(
            {"saveChangeToWiki", "setTrendStartDate", "showGerritTrendDetail"}
            <= set(controls["handlers"])
        )

    def test_control_ids_and_handlers_match_contract(self):
        actual = ui_controls(ui_source_groups())
        expected = read_json('ui_controls.json')
        self.assertEqual(set(actual), set(expected))
        differences = []
        for page in sorted(actual):
            for field in ("ids", "handlers"):
                added = sorted(set(actual[page][field]) - set(expected[page][field]))
                removed = sorted(set(expected[page][field]) - set(actual[page][field]))
                if added or removed:
                    differences.append(f"{page}/{field}: added={added}, removed={removed}")
        self.assertEqual(differences, [], "\n".join(differences))
