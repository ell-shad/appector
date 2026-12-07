"""CONCUR-1: the app-wide gate that keeps one flow at a time.

The coordinator sits above the per-operation `Flow` (tests/test_flow.py):
it holds at most one flow, hands it out only when idle, releases it only
when terminal, and broadcasts every transition so the UI can drive
reactive sensitivity off coordinator state instead of per-handler
toggles.
"""

import unittest

from appector.flow import FlowCoordinator, FlowState, InvalidTransition


class CoordinatorGateTests(unittest.TestCase):
    def setUp(self):
        self.coordinator = FlowCoordinator()

    @staticmethod
    def _finish(flow):
        """Walk the legal happy path to a terminal state."""
        flow.ask_confirmation()
        flow.start_running()
        flow.succeed()

    def test_begin_returns_a_preparing_flow(self):
        flow = self.coordinator.begin("removal")
        self.assertIsNotNone(flow)
        self.assertIs(flow.state, FlowState.PREPARING)
        self.assertTrue(self.coordinator.busy)
        self.assertEqual(self.coordinator.kind, "removal")

    def test_second_begin_is_rejected_while_active(self):
        first = self.coordinator.begin("removal")
        second = self.coordinator.begin("install")
        # The caller turns None into the inline "other operation" toast.
        self.assertIsNone(second)
        self.assertIs(self.coordinator.flow, first)
        self.assertEqual(self.coordinator.kind, "removal")

    def test_begin_is_rejected_after_terminal_until_released(self):
        # A finished-but-still-displayed flow still owns the gate: the
        # dialog closing is what releases it.
        flow = self.coordinator.begin("removal")
        self._finish(flow)
        self.assertIsNone(self.coordinator.begin("install"))
        self.assertTrue(self.coordinator.busy)

    def test_release_requires_a_held_flow(self):
        self.assertFalse(self.coordinator.release())
        self.assertFalse(self.coordinator.busy)

    def test_release_refuses_a_live_flow(self):
        flow = self.coordinator.begin("removal")
        flow.ask_confirmation()
        with self.assertRaises(InvalidTransition):
            self.coordinator.release()
        # The refusal must not have dropped anything.
        self.assertIs(self.coordinator.flow, flow)
        self.assertTrue(self.coordinator.busy)

    def test_release_after_terminal_frees_the_gate(self):
        flow = self.coordinator.begin("removal")
        self._finish(flow)
        self.assertTrue(self.coordinator.release())
        self.assertFalse(self.coordinator.busy)
        self.assertIsNone(self.coordinator.kind)
        # A new flow may start and is a distinct object.
        again = self.coordinator.begin("install")
        self.assertIsNot(again, flow)
        self.assertEqual(self.coordinator.kind, "install")

    def test_failed_flow_releases_too(self):
        flow = self.coordinator.begin("update")
        flow.fail()
        self.assertTrue(self.coordinator.release())
        self.assertFalse(self.coordinator.busy)

    def test_cancelled_flow_releases_too(self):
        flow = self.coordinator.begin("removal")
        flow.request_cancel()  # PREPARING -> CANCELLED, nothing mutated
        self.assertTrue(self.coordinator.release())
        self.assertFalse(self.coordinator.busy)


class CoordinatorDialogTests(unittest.TestCase):
    """One progress dialog at a time, only while a flow is held."""

    def setUp(self):
        self.coordinator = FlowCoordinator()

    def test_dialog_can_only_be_attached_to_a_held_flow(self):
        with self.assertRaises(InvalidTransition):
            self.coordinator.attach_dialog(object())

    def test_dialog_round_trip(self):
        flow = self.coordinator.begin("removal")
        sentinel = object()
        self.coordinator.attach_dialog(sentinel)
        self.assertIs(self.coordinator.dialog, sentinel)
        # A second dialog for the same flow is refused: that is the
        # "one progress window at a time" rule.
        with self.assertRaises(InvalidTransition):
            self.coordinator.attach_dialog(object())
        flow.fail()
        self.coordinator.release()
        self.assertIsNone(self.coordinator.dialog)

    def test_release_clears_a_live_dialog(self):
        flow = self.coordinator.begin("install")
        self.coordinator.attach_dialog(object())
        flow.succeed()
        self.coordinator.release()
        self.assertIsNone(self.coordinator.dialog)


class CoordinatorObservationTests(unittest.TestCase):
    def setUp(self):
        self.coordinator = FlowCoordinator()
        self.seen = []
        self.coordinator.observe(lambda coordinator: self.seen.append(
            (coordinator.kind, coordinator.flow.state if coordinator.flow else None)
        ))

    def test_begin_notifies_once_with_the_new_flow(self):
        self.coordinator.begin("removal")
        self.assertEqual(self.seen, [("removal", FlowState.PREPARING)])

    def test_every_transition_is_broadcast(self):
        flow = self.coordinator.begin("removal")
        flow.ask_confirmation()
        flow.start_running()
        flow.succeed()
        self.coordinator.release()
        self.assertEqual(
            [state for _kind, state in self.seen],
            [
                FlowState.PREPARING,
                FlowState.AWAITING_CONFIRMATION,
                FlowState.RUNNING,
                FlowState.SUCCEEDED,
                None,  # released: no flow held
            ],
        )

    def test_a_broken_observer_cannot_break_the_flow(self):
        self.coordinator.observe(lambda _coordinator: 1 / 0)
        flow = self.coordinator.begin("removal")
        # The good observer above still ran, and the transition held.
        self.assertEqual(self.seen[-1], ("removal", FlowState.PREPARING))
        flow.ask_confirmation()
        flow.start_running()
        flow.succeed()
        self.assertIs(flow.state, FlowState.SUCCEEDED)

    def test_a_broken_observer_cannot_break_release(self):
        self.coordinator.observe(lambda _coordinator: 1 / 0)
        flow = self.coordinator.begin("removal")
        flow.fail()
        self.assertTrue(self.coordinator.release())
        self.assertFalse(self.coordinator.busy)


class FlowChangeHookTests(unittest.TestCase):
    """The Flow side of the wiring: on_change fires on every assignment."""

    def test_hook_sees_each_state(self):
        from appector.flow import Flow

        seen = []
        flow = Flow(on_change=lambda f: seen.append(f.state))
        flow.start()
        flow.ask_confirmation()
        flow.start_running()
        flow.fail()
        self.assertEqual(
            seen,
            [
                FlowState.PREPARING,
                FlowState.AWAITING_CONFIRMATION,
                FlowState.RUNNING,
                FlowState.FAILED,
            ],
        )

    def test_cancel_path_notifies_too(self):
        from appector.flow import Flow

        seen = []
        flow = Flow(on_change=lambda f: seen.append(f.state))
        flow.start()
        flow.ask_confirmation()
        flow.start_running()
        flow.request_cancel()  # -> CANCELLING
        flow.finish_cancelled(completed=2)  # -> PARTIALLY_COMPLETED
        self.assertEqual(
            seen,
            [
                FlowState.PREPARING,
                FlowState.AWAITING_CONFIRMATION,
                FlowState.RUNNING,
                FlowState.CANCELLING,
                FlowState.PARTIALLY_COMPLETED,
            ],
        )

    def test_no_hook_is_fine(self):
        from appector.flow import Flow

        flow = Flow()
        flow.start()
        self.assertIs(flow.state, FlowState.PREPARING)

    def test_hook_exception_is_swallowed(self):
        from appector.flow import Flow

        def boom(_flow):
            raise RuntimeError("observer bug")

        flow = Flow(on_change=boom)
        flow.start()  # must not raise
        self.assertIs(flow.state, FlowState.PREPARING)


if __name__ == "__main__":
    unittest.main()
