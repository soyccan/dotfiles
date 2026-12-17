"""Run from ~/.local/bin with python3 -m unittest discover -s tests."""

import unittest
from dataclasses import replace

import uefitool as u

IFR = """FormSet Title: "Setup"
\tVarStore Guid: E770BB69-BCB4-4D04-9E97-23FF9456FEAC, VarStoreId: 0xF000, Size: 0x1, Name: "SystemAccess"
\tForm FormId: 0x1, Title: "Setup"
\t\tRef Prompt: "Settings", FormId: 0x2
\tForm FormId: 0x2, Title: "Settings"
\t\tGrayOutIf
\t\t\tEqIdVal QuestionId: 0x159A, Value: 0x1
\t\t\tNumeric Prompt: "Level", QuestionId: 0x159A, VarStoreId: 0xF000, VarOffset: 0x0, Flags: 0x0, Size: 8
"""


def filters(*args: str) -> u.Filters:
    """Resolve a CLI selection without requiring external tools or a ROM."""
    return u.Filters.from_args(u.build_parser().parse_args(["rom", *args]))


class SettingsTests(unittest.TestCase):
    """Exercise access simulation, path selection and tag semantics."""

    def setUp(self) -> None:
        """Start with a visible question and a measured user access level."""
        self.snapshot = {u.SYSTEM_ACCESS_VAR: b"\x01"}
        self.row = next(u.decode_all_settings([IFR], self.snapshot, "admin"))

    def test_access(self) -> None:
        """Assumptions affect conditions but never replace measured or missing data."""
        self.assertEqual(u.build_parser().parse_args(["rom"]).access, "admin")
        self.assertEqual(self.row.value, 1)
        self.assertEqual(self.row.state.grayout, "no")
        self.assertEqual(next(u.decode_all_settings([IFR], self.snapshot, "auto")).state.grayout, "yes")
        for access, expected in (("admin", "no"), ("user", "yes"), ("auto", "unknown")):
            row = next(u.decode_all_settings([IFR], {}, access))
            self.assertIsNone(row.value)
            self.assertEqual(row.state.grayout, expected)
            self.assertEqual(row.to_dict(access)["assumed_access"], None if access == "auto" else access)

    def test_shortcut(self) -> None:
        """Keep inclusion independent from tabs and reject ambiguous shortcuts."""
        self.assertEqual(filters("-a"), filters("--include", "all", "--tabs", "all"))
        self.assertEqual(filters("--include", "all").tabs, filters().tabs)
        self.assertEqual(filters("--tabs", "all").excluded, u.DEFAULT_EXCLUDED)
        self.assertEqual(filters("-a", "--exclude", "missing").excluded, {u.Tag.MISSING})
        for args in (("-a", "--tabs", "all"), ("--include", "hidden", "--all"), ("--tabs", " ")):
            with self.assertRaises(u.UefiToolError):
                filters(*args)
        with self.assertRaisesRegex(u.UefiToolError, "Settings"):
            filters("--tabs", "Setings").select([self.row], per_path=True)

    def test_independent_tags(self) -> None:
        """Unknown grayout and visibility can be filtered separately."""
        row = replace(self.row, state=u.MenuState("unknown", "unknown"), value=None)
        self.assertIn("[H?][G?][M]", u.format_setting_line(row))
        self.assertEqual(filters().select([row], per_path=True), [])
        for tag in ("hidden-unknown", "grayed-unknown"):
            selected = filters("-a", "--exclude", tag)
            self.assertEqual(selected.select([row], per_path=True), [])
            other = u.MenuState(grayout="unknown") if tag == "hidden-unknown" else u.MenuState("unknown")
            self.assertTrue(selected.select([replace(row, state=other)], per_path=True))

    def test_best_path(self) -> None:
        """JSON cannot fall back to a hidden route when the best route is excluded."""
        hidden = replace(self.row, form_path=(*self.row.form_path, "Debug"), state=u.MenuState("hidden"))
        rows = [hidden, replace(self.row, state=u.MenuState(grayout="yes"))]
        selection = filters("-a", "--exclude", "grayed")
        self.assertEqual(selection.select(rows, per_path=True), [hidden])
        self.assertEqual(selection.select(rows, per_path=False), [])
        self.assertEqual(filters("-a", "--search", "DEBUG").select(rows, per_path=False), [hidden])

    def test_unnamed(self) -> None:
        """Keep unnamed questions in JSON only."""
        rows = [replace(self.row, prompt="")]
        self.assertEqual(filters().select(rows, per_path=True), [])
        self.assertEqual(filters().select(rows, per_path=False), rows)
