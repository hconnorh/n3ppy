"""Unit tests for the decision in who-moved.py. No network, no git.

    python3 -m pytest -q deploy/test_who_moved.py      (or: make test-deploy)
"""
import importlib.util
import pathlib

_spec = importlib.util.spec_from_file_location("who_moved", pathlib.Path(__file__).with_name("who-moved.py"))
wm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wm)

ZERO = "0" * 40
D = "d" * 40   # deployed
A = "a" * 40
B = "b" * 40
C = "c" * 40


def act(before, after, who="Owner", kind="pr_merge"):
    return {"before": before, "after": after, "activity_type": kind, "actor": {"login": who}}


def settled(sha):
    return sha == D


def decide(acts, tip=B, approver="owner"):
    return wm.decide(acts, tip, approver, settled)[0]


def test_approver_merge_is_ok():
    assert decide([act(D, B)]) == wm.OK


def test_login_match_ignores_case():
    assert decide([act(D, B, who="OWNER")]) == wm.OK


def test_bot_merge_is_refused():
    assert decide([act(D, B, who="agent-bot")]) == wm.REFUSED


def test_bot_push_is_refused():
    assert decide([act(D, B, who="agent-bot", kind="push")]) == wm.REFUSED


def test_every_move_since_deploy_is_checked():
    # The bot merged A, then the approver merged B on top within one tick.
    acts = [act(A, B), act(D, A, who="agent-bot")]
    assert decide(acts) == wm.REFUSED


def test_chain_of_approver_moves_is_ok():
    acts = [act(A, B), act(D, A, kind="push")]
    assert decide(acts) == wm.OK


def test_moves_before_the_deploy_are_not_checked():
    acts = [act(D, B), act(C, D, who="agent-bot")]
    assert decide(acts) == wm.OK


def test_branch_creation_ends_the_walk():
    acts = [act(A, B), act(ZERO, A, kind="branch_creation")]
    assert decide(acts) == wm.OK


def test_bot_creating_the_branch_is_refused():
    acts = [act(A, B), act(ZERO, A, who="agent-bot", kind="branch_creation")]
    assert decide(acts) == wm.REFUSED


def test_bot_force_push_under_approver_merge_is_refused():
    acts = [act(A, B), act(D, A, who="agent-bot", kind="force_push")]
    assert decide(acts) == wm.REFUSED


def test_no_record_of_tip_is_pending():
    assert decide([act(D, A)]) == wm.PENDING


def test_broken_chain_is_refused():
    acts = [act(C, B)]   # nothing says how C got onto the branch
    assert decide(acts) == wm.REFUSED


def test_missing_actor_is_refused():
    acts = [{"before": D, "after": B, "activity_type": "push", "actor": None}]
    assert decide(acts) == wm.REFUSED


def test_no_approver_is_refused():
    assert decide([act(D, B)], approver="") == wm.REFUSED


def test_loop_is_refused():
    acts = [act(A, B), act(B, A)]
    assert decide(acts) == wm.REFUSED
