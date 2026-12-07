"""CANCEL-1: the flow state machine's rules."""

import unittest

from appector.flow import (
    Flow,
    FlowState,
    InvalidTransition,
)


class FlowTransitionTests(unittest.TestCase):
    def test_happy_path(self):
        flow = Flow()
        self.assertIs(flow.state, FlowState.IDLE)
        flow.start()
        flow.ask_confirmation()
        flow.start_running()
        flow.succeed()
        self.assertIs(flow.state, FlowState.SUCCEEDED)
        self.assertTrue(flow.terminal)

    def test_transitions_are_only_the_documented_ones(self):
        flow = Flow()
        with self.assertRaises(InvalidTransition):
            flow.start_running()  # cannot skip confirmation
        # A preview-only flow may succeed straight from PREPARING, but a
        # flow that awaited consent still has to run before succeeding.
        consent = Flow()
        consent.start()
        consent.ask_confirmation()
        with self.assertRaises(InvalidTransition):
            consent.succeed()  # nothing ran

    def test_preview_flow_succeeds_without_running(self):
        """CONCUR-1: update-check style flows never mutate, never run."""
        flow = Flow()
        flow.start()
        flow.succeed()
        self.assertIs(flow.state, FlowState.SUCCEEDED)
        self.assertTrue(flow.terminal)

    def test_cannot_start_a_second_flow(self):
        flow = Flow()
        flow.start()
        with self.assertRaises(InvalidTransition):
            flow.start()

    def test_reset_only_from_a_terminal_state(self):
        flow = Flow()
        flow.start()
        with self.assertRaises(InvalidTransition):
            flow.reset()
        flow.request_cancel()
        self.assertIs(flow.state, FlowState.CANCELLED)
        flow.reset()
        self.assertIs(flow.state, FlowState.IDLE)

    def test_fail_is_terminal_from_any_live_state(self):
        for prepare in (False, True):
            flow = Flow()
            flow.start()
            if prepare:
                flow.ask_confirmation()
            flow.fail()
            self.assertIs(flow.state, FlowState.FAILED)
            with self.assertRaises(InvalidTransition):
                flow.fail()


class FlowCancellationTests(unittest.TestCase):
    def test_cancel_before_confirmation_is_immediately_terminal(self):
        flow = Flow()
        flow.start()
        self.assertTrue(flow.request_cancel())
        self.assertIs(flow.state, FlowState.CANCELLED)
        self.assertTrue(flow.terminal)

    def test_cancel_after_confirmation_but_before_running(self):
        flow = Flow()
        flow.start()
        flow.ask_confirmation()
        self.assertTrue(flow.request_cancel())
        self.assertIs(flow.state, FlowState.CANCELLED)

    def test_cancel_while_running_waits_for_the_worker(self):
        flow = Flow()
        flow.start()
        flow.ask_confirmation()
        flow.start_running()
        self.assertTrue(flow.request_cancel())
        self.assertIs(flow.state, FlowState.CANCELLING)
        self.assertTrue(flow.cancelling)
        self.assertFalse(flow.terminal)
        self.assertFalse(flow.close_allowed)

    def test_second_cancel_is_a_no_op(self):
        flow = Flow()
        flow.start()
        flow.ask_confirmation()
        flow.start_running()
        flow.request_cancel()
        self.assertFalse(flow.request_cancel())
        self.assertIs(flow.state, FlowState.CANCELLING)

    def test_cancel_outside_a_live_flow_is_refused(self):
        flow = Flow()
        self.assertFalse(flow.request_cancel())
        self.assertIs(flow.state, FlowState.IDLE)

        flow.start()
        flow.ask_confirmation()
        flow.start_running()
        flow.succeed()
        self.assertFalse(flow.request_cancel())
        self.assertIs(flow.state, FlowState.SUCCEEDED)

    def test_nothing_completed_is_cancelled(self):
        flow = Flow()
        flow.start()
        flow.ask_confirmation()
        flow.start_running()
        flow.request_cancel()
        flow.finish_cancelled(completed=0)
        self.assertIs(flow.state, FlowState.CANCELLED)

    def test_completed_work_is_partial_not_cancelled(self):
        flow = Flow()
        flow.start()
        flow.ask_confirmation()
        flow.start_running()
        flow.request_cancel()
        flow.finish_cancelled(completed=2)
        self.assertIs(flow.state, FlowState.PARTIALLY_COMPLETED)
        self.assertTrue(flow.terminal)

    def test_cannot_finish_cancelled_without_requesting_it(self):
        flow = Flow()
        flow.start()
        flow.ask_confirmation()
        flow.start_running()
        with self.assertRaises(InvalidTransition):
            flow.finish_cancelled(completed=0)

    def test_a_cancelled_flow_cannot_then_succeed(self):
        flow = Flow()
        flow.start()
        flow.ask_confirmation()
        flow.start_running()
        flow.request_cancel()
        flow.finish_cancelled(completed=0)
        with self.assertRaises(InvalidTransition):
            flow.succeed()

    def test_close_is_blocked_until_terminal(self):
        flow = Flow()
        self.assertFalse(flow.close_allowed)
        flow.start()
        self.assertFalse(flow.close_allowed)
        flow.ask_confirmation()
        flow.start_running()
        self.assertFalse(flow.close_allowed)
        flow.request_cancel()
        self.assertFalse(flow.close_allowed)
        flow.finish_cancelled(completed=1)
        self.assertTrue(flow.close_allowed)


if __name__ == "__main__":
    unittest.main()
