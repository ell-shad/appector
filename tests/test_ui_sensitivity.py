"""The window's action-availability table, without a display.

These are the rules the selection handler, the marked-items handler and the
context menu share. They used to live inline in three call sites, so a change
in one could leave the others out of step.
"""

import dataclasses
import unittest

from appector.ui.sensitivity import UiSensitivity, sensitivity_state


class SensitivityTableTests(unittest.TestCase):
    def test_nothing_selected_nothing_marked_disables_everything(self):
        self.assertEqual(sensitivity_state(), UiSensitivity())

    def test_a_selection_enables_mark_and_the_action_bar(self):
        state = sensitivity_state(selected_count=2)

        self.assertTrue(state.mark)
        self.assertTrue(state.action_bar)
        self.assertFalse(state.unmark)
        self.assertFalse(state.unmark_visible)

    def test_unmark_needs_a_marked_selection_and_is_hidden_otherwise(self):
        state = sensitivity_state(selected_count=2, selected_marked_count=1)

        self.assertTrue(state.mark)
        self.assertTrue(state.unmark)
        self.assertTrue(state.unmark_visible)

        unmarked = sensitivity_state(selected_count=2, selected_marked_count=0)
        self.assertFalse(unmarked.unmark)
        self.assertFalse(
            unmarked.unmark_visible,
            "the Unmark button hides when nothing selected is marked",
        )

    def test_a_blocked_mark_alone_does_not_enable_removal(self):
        state = sensitivity_state(marked_keys=1, removable_marked=0)

        self.assertFalse(
            state.remove_marked,
            "a mark the policy refuses must not enable a removal preview",
        )
        self.assertFalse(state.remove_revealer)
        self.assertTrue(state.marked_only)
        self.assertTrue(state.clear_marks)

    def test_a_removable_mark_enables_the_removal_bar(self):
        state = sensitivity_state(marked_keys=3, removable_marked=1)

        self.assertTrue(state.remove_marked)
        self.assertTrue(state.remove_revealer)
        self.assertTrue(state.marked_only)
        self.assertTrue(state.clear_marks)

    def test_filters_need_any_mark_not_a_removable_one(self):
        state = sensitivity_state(marked_keys=2, removable_marked=0)
        self.assertTrue(state.marked_only)
        self.assertTrue(state.clear_marks)

        cleared = sensitivity_state(marked_keys=0)
        self.assertFalse(cleared.marked_only)
        self.assertFalse(cleared.clear_marks)

    def test_the_state_is_immutable(self):
        state = sensitivity_state(selected_count=1)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            state.mark = False  # type: ignore[misc]


if __name__ == "__main__":
    unittest.main()
