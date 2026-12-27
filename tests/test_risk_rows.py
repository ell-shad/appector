"""The confirmation dialog's risk rows carry the policy's reason."""

import unittest

from appector.models import AppEntry
from appector.policy import removal_risk_rows


def _app(name="Example", manager="Flatpak", package_id=None, metadata=None):
    return AppEntry(
        name=name,
        manager=manager,
        source="test",
        package_id=package_id if package_id is not None else name.lower(),
        apt_metadata=metadata or {},
    )


class RemovalRiskRowTests(unittest.TestCase):
    def test_row_carries_the_policy_reason(self):
        rows = removal_risk_rows([_app(name="GraphicsEditor")])
        self.assertEqual(
            rows,
            [
                (
                    "GraphicsEditor",
                    "low",
                    "Removes a Flatpak application.",
                )
            ],
        )

    def test_metadata_derived_block_reason_is_preserved(self):
        app = _app(
            name="Site Tool",
            manager="APT",
            package_id="site-tool",
            metadata={"essential": "yes"},
        )
        rows = removal_risk_rows([app])
        name, risk, reason = rows[0]
        self.assertEqual(name, "Site Tool")
        self.assertEqual(risk, "blocked")
        self.assertIn("essential", reason)

    def test_medium_risk_explains_shared_library_danger(self):
        app = _app(name="libfoo", manager="APT", package_id="libfoo")
        _, risk, reason = removal_risk_rows([app])[0]
        self.assertEqual(risk, "medium")
        self.assertIn("Shared library", reason)

    def test_normal_item_has_a_row_too(self):
        app = _app(name="Tool", manager="Manual")
        rows = removal_risk_rows([app])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], "normal")
        self.assertIn("launcher", rows[0][2])

    def test_order_and_names_are_preserved(self):
        apps = [_app(name="B", manager="Snap"), _app(name="A", manager="Snap")]
        rows = removal_risk_rows(apps)
        self.assertEqual([row[0] for row in rows], ["B", "A"])

    def test_missing_name_uses_a_placeholder(self):
        app = _app(name="", manager="Snap")
        self.assertEqual(removal_risk_rows([app])[0][0], "?")

    def test_empty_input(self):
        self.assertEqual(removal_risk_rows([]), [])
        self.assertEqual(removal_risk_rows(None), [])


if __name__ == "__main__":
    unittest.main()
