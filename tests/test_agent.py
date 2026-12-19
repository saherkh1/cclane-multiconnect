"""The delivery loop's crash rules, against a real hub store and a recording typist."""
from __future__ import annotations

import pytest

from conftest import expected_line
from cclane_multiconnect.agent import Agent, LocalTransport
from cclane_multiconnect.errors import Conflict, Fail
from cclane_multiconnect.lane import NotSafe
from cclane_multiconnect.store import Store
from cclane_multiconnect.tailnet import Device

MID = "m-000000000001"


class Typist:
    """Stands in for tmux: records typed lines. `refuse` makes type_line raise NotSafe;
    `broken` makes it fail after typing began (a tmux error)."""

    def __init__(self):
        self.state = "idle"
        self.refuse: str | None = None
        self.broken = False
        self.lines: list[tuple[str, str]] = []

    def lane_state(self, lane: str) -> str:
        return self.state

    def type_line(self, lane: str, line: str) -> None:
        if self.refuse:
            raise NotSafe(self.refuse)
        if self.broken:
            raise RuntimeError("tmux died")
        self.lines.append((lane, line))


@pytest.fixture
def world(tmp_path):
    store = Store(tmp_path / "hub.db", tmp_path / "messages.jsonl")
    store.set_hub(Device("nOffice", "office-box"))
    store.seen(Device("nLaptop", "laptop-box"))
    store.add(MID, "nOffice", "api", "nLaptop", "client", "hello", "hello\n")
    typist = Typist()

    def agent() -> Agent:  # a fresh process: same journal file, nothing else kept
        return Agent(LocalTransport(store, "nLaptop"), typist, tmp_path / "agent.db",
                     tmp_path / "inbox", say=lambda text: None)

    return store, typist, agent, tmp_path / "inbox"


def line(inbox) -> tuple[str, str]:
    return ("client", expected_line(MID, "office-box/api", "hello", inbox))


def test_one_pass_types_once_and_marks_delivered(world):
    store, typist, agent, inbox = world
    a = agent()
    a.run_once(wait=0)
    a.run_once(wait=0)
    assert typist.lines == [line(inbox)]
    assert store.get(MID)["state"] == "delivered"
    assert (inbox / f"{MID}.md").read_text() == "hello\n"


def test_claimed_but_never_typed_is_delivered_after_a_restart(world):
    store, typist, agent, inbox = world
    a = agent()
    a._set(MID, "claiming", "tok-1")
    assert store.claim(MID, "nLaptop", "tok-1") is True  # then the process died
    agent().run_once(wait=0)
    assert typist.lines == [line(inbox)]
    assert store.get(MID)["state"] == "delivered"


def test_stopped_while_typing_is_unconfirmed_and_never_retyped(world):
    store, typist, agent, inbox = world
    typist.broken = True
    agent().run_once(wait=0)  # the tmux error is logged; the message stays claimed
    assert store.get(MID)["state"] == "typing"
    typist.broken = False
    agent().run_once(wait=0)
    assert typist.lines == []
    assert store.get(MID)["state"] == "unconfirmed"


def test_typed_but_report_lost_is_reported_on_restart_not_retyped(world):
    store, typist, agent, inbox = world
    a = agent()

    def hub_gone(*_):
        raise Fail("cannot reach the hub at https://hub.example.ts.net:8445")

    a.transport.report = hub_gone
    with pytest.raises(Fail):
        a.run_once(wait=0)
    assert store.get(MID)["state"] == "typing"

    agent().run_once(wait=0)
    assert typist.lines == [line(inbox)]
    assert store.get(MID)["state"] == "delivered"


def test_unsafe_lane_at_typing_time_releases_with_its_reason(world):
    store, typist, agent, inbox = world
    typist.refuse = "draft"
    agent().run_once(wait=0)
    assert typist.lines == []
    row = store.get(MID)
    assert (row["state"], row["note"]) == ("queued", "held: lane has unsent input in its prompt")

    typist.refuse = None
    agent().run_once(wait=0)
    assert typist.lines == [line(inbox)]


def test_refused_lane_with_the_hub_gone_is_still_delivered_later(world):
    store, typist, agent, inbox = world
    typist.refuse = "working"
    a = agent()

    def hub_gone(*_):
        raise Fail("cannot reach the hub at https://hub.example.ts.net:8445")

    a.transport.release = hub_gone
    with pytest.raises(Fail):
        a.run_once(wait=0)
    assert store.get(MID)["state"] == "typing"

    typist.refuse = None
    agent().run_once(wait=0)
    assert typist.lines == [line(inbox)]
    assert store.get(MID)["state"] == "delivered"


def test_claim_whose_record_was_lost_ends_unconfirmed_not_stuck(world, tmp_path):
    store, typist, agent, inbox = world
    assert store.claim(MID, "nLaptop", "tok-of-a-wiped-journal") is True
    agent().run_once(wait=0)
    assert typist.lines == []
    row = store.get(MID)
    assert (row["state"], row["note"]) == (
        "unconfirmed", "the receiving machine lost its claim on this message; it may have been"
        " typed, so it is not typed again")
    assert store.claim(MID, "nLaptop", "tok-again") is False


def test_one_failing_message_does_not_block_the_next(world):
    store, typist, agent, inbox = world
    second = "m-000000000002"
    store.add(second, "nOffice", "api", "nLaptop", "client", "two", "two\n")
    a = agent()
    real = a.transport.body

    def body(mid):
        if mid == MID:
            raise OSError("disk full")
        return real(mid)

    a.transport.body = body
    a.run_once(wait=0)
    assert [ln[1].split()[2] for ln in typist.lines] == [second]
    assert store.get(second)["state"] == "delivered"


def test_two_loops_of_one_device_never_both_type(world, tmp_path):
    store, typist, agent, inbox = world
    other = Agent(LocalTransport(store, "nLaptop"), typist, tmp_path / "other-agent.db",
                  tmp_path / "other-inbox", say=lambda text: None)
    first = agent()
    store.claim(MID, "nLaptop", "someone-else")  # the other loop claimed first
    first.run_once(wait=0)
    other.run_once(wait=0)
    assert typist.lines == []
    assert store.get(MID)["state"] == "unconfirmed"


def test_no_device_can_take_the_hub_name(world):
    store = world[0]
    with pytest.raises(Conflict) as e:
        store.seen(Device("nTaker9", "office-box"))
    assert str(e.value) == "the name office-box belongs to the hub"
    assert store.hub() == Device("nOffice", "office-box")
