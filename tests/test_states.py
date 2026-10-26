import itertools

import pytest

from fusion_drawing_parser.tasks import states
from fusion_drawing_parser.tasks.states import InvalidTransition, assert_transition, can_transition


def test_happy_path_pipeline():
    path = [states.QUEUED, states.RENDERING, states.SLICING, states.OCR, states.ASSEMBLING, states.DONE]
    for current, target in itertools.pairwise(path):
        assert can_transition(current, target)


def test_queued_can_cancel_or_fail():
    assert can_transition(states.QUEUED, states.CANCELLED)
    assert can_transition(states.QUEUED, states.FAILED)


def test_failed_can_retry_to_queued():
    assert can_transition(states.FAILED, states.QUEUED)


def test_terminal_states_are_final():
    assert states.TRANSITIONS[states.DONE] == set()
    assert states.TRANSITIONS[states.CANCELLED] == set()
    assert states.TRANSITIONS[states.FAILED] == {states.QUEUED}


def test_illegal_transition_raises():
    with pytest.raises(InvalidTransition):
        assert_transition("tsk_x", states.DONE, states.QUEUED)
    with pytest.raises(InvalidTransition):
        assert_transition("tsk_x", states.QUEUED, states.DONE)


def test_suspended_recovers_to_queued():
    assert can_transition(states.SUSPENDED, states.QUEUED)
    assert can_transition(states.SUSPENDED, states.CANCELLED)
    assert not can_transition(states.SUSPENDED, states.DONE)
