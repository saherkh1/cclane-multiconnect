"""End to end: two machines, a hub, an agent and fake lanes, driven through the CLI."""
from __future__ import annotations

import json
import stat
from pathlib import Path

from conftest import BIN, expected_line, msg_id, typed, wait_for


def test_laptop_lane_to_hub_lane_delivered_then_read(net, lanes):
    api = lanes.start(net.office.session, "api")
    net.start_hub()

    out = net.laptop.ok("send", "office-box/api", "--from", "client",
                        input="Client is ready\n\nPlease run the contract tests.\n")
    mid = msg_id(out)
    assert out == f"sent {mid} to office-box/api (queued)\n"

    wait_for(lambda: typed(api))
    assert typed(api) == [expected_line(mid, "laptop-box/client", "Client is ready",
                                        net.office.data / "inbox")]
    body = (net.office.data / "inbox" / f"{mid}.md").read_text()
    assert body == "Client is ready\n\nPlease run the contract tests.\n"
    wait_for(lambda: "  state:     delivered" in net.laptop.ok("status", mid).splitlines())

    assert net.office.ok("ack", mid) == f"read {mid}\n"
    assert net.office.ok("ack", mid) == f"read {mid} (already)\n"
    status = net.laptop.ok("status", mid).splitlines()
    assert status[0] == mid
    assert [ln for ln in status if ln.split(":")[0].strip() in
            ("from", "to", "subject", "state")] == [
        "  from:      laptop-box/client", "  to:        office-box/api",
        "  subject:   Client is ready", "  state:     read"]


def test_hub_lane_to_laptop_lane_through_the_agent(net, lanes):
    client = lanes.start(net.laptop.session, "client")
    net.start_hub()
    net.start_agent()

    mid = msg_id(net.office.ok("send", "laptop-box/client", "--from", "api",
                               "--subject", "API v2 deployed", input="Endpoints changed.\n"))
    wait_for(lambda: typed(client))
    assert typed(client) == [expected_line(mid, "office-box/api", "API v2 deployed",
                                           net.laptop.data / "inbox")]
    assert (net.laptop.data / "inbox" / f"{mid}.md").read_text() == "Endpoints changed.\n"
    assert net.laptop.ok("ack", mid) == f"read {mid}\n"
    assert "  state:     read" in net.office.ok("status", mid).splitlines()


def test_hebrew_message_near_the_limit_is_delivered_intact(net, lanes):
    client = lanes.start(net.laptop.session, "client")
    net.start_hub()
    net.start_agent()
    body = "שלום " * 6000 + "\n"  # 54,001 UTF-8 bytes; JSON-escaped it would be far larger
    mid = msg_id(net.office.ok("send", "laptop-box/client", "--from", "api", "--subject", "שלום",
                               input=body))
    wait_for(lambda: typed(client))
    assert typed(client) == [expected_line(mid, "office-box/api", "שלום", net.laptop.data / "inbox")]
    assert (net.laptop.data / "inbox" / f"{mid}.md").read_text() == body


def test_agent_off_message_waits_then_is_delivered_once(net, lanes):
    client = lanes.start(net.laptop.session, "client")
    net.start_hub()

    mid = msg_id(net.office.ok("send", "laptop-box/client", "--from", "api", input="hello\n"))
    assert net.office.ok("status").splitlines() == [
        "machines:",
        "  laptop-box  NOT CONNECTED (agent off; messages wait until it connects)",
        "  office-box  connected (hub)",
        "sent from office-box:",
        f"  {mid}  to laptop-box/client  queued  hello"]

    agent = net.start_agent()
    wait_for(lambda: typed(client))
    net.laptop.stop(agent)
    net.start_agent()
    second = msg_id(net.office.ok("send", "laptop-box/client", "--from", "api", input="later\n"))
    wait_for(lambda: len(typed(client)) == 2)
    assert [ln.split()[2] for ln in typed(client)] == [mid, second]
    assert "  laptop-box  connected" in net.office.ok("status").splitlines()


def test_restart_of_hub_and_agent_never_types_twice(net, lanes):
    api = lanes.start(net.office.session, "api")
    client = lanes.start(net.laptop.session, "client")
    hub = net.start_hub()
    net.start_agent()
    one = msg_id(net.laptop.ok("send", "office-box/api", "--from", "client", input="one\n"))
    two = msg_id(net.office.ok("send", "laptop-box/client", "--from", "api", input="two\n"))
    wait_for(lambda: typed(api) and typed(client))

    net.office.stop(hub)
    net.start_hub()
    three = msg_id(net.office.ok("send", "laptop-box/client", "--from", "api", input="three\n"))
    wait_for(lambda: len(typed(client)) == 2)
    four = msg_id(net.laptop.ok("send", "office-box/api", "--from", "client", input="four\n"))
    wait_for(lambda: len(typed(api)) == 2)
    assert [ln.split()[2] for ln in typed(api)] == [one, four]
    assert [ln.split()[2] for ln in typed(client)] == [two, three]


def test_same_message_sent_twice_is_one_message(net, lanes):
    api = lanes.start(net.office.session, "api")
    net.start_hub()
    mid = msg_id(net.laptop.ok("send", "office-box/api", "--from", "client", input="same text\n"))
    wait_for(lambda: typed(api))
    again = net.laptop.ok("send", "office-box/api", "--from", "client", input="same text\n")
    assert again == f"already sent {mid} to office-box/api (delivered)\n"
    fresh = msg_id(net.laptop.ok("send", "office-box/api", "--from", "client", "--again",
                                 input="same text\n"))
    assert fresh != mid
    wait_for(lambda: len(typed(api)) == 2)
    assert [ln.split()[2] for ln in typed(api)] == [mid, fresh]


def _held(net, mid: str, note: str) -> None:
    wait_for(lambda: f"  note:      {note}" in net.laptop.ok("status", mid).splitlines())
    assert "  state:     queued" in net.laptop.ok("status", mid).splitlines()


def test_lane_in_a_menu_gets_nothing_until_it_is_free(net, lanes):
    lanes.start(net.office.session, "api", mode="menu")
    net.start_hub()
    mid = msg_id(net.laptop.ok("send", "office-box/api", "--from", "client", input="hi\n"))
    _held(net, mid, "held: lane is waiting on a menu")
    assert "cclane" not in lanes.screen(net.office.session, "api")

    lanes.kill(net.office.session, "api")
    api = lanes.start(net.office.session, "api")
    wait_for(lambda: typed(api), timeout=20)
    assert [ln.split()[2] for ln in typed(api)] == [mid]


def test_busy_lane_is_held_until_its_step_ends(net, lanes):
    lanes.start(net.office.session, "api", mode="busy")
    net.start_hub()
    mid = msg_id(net.laptop.ok("send", "office-box/api", "--from", "client", input="hi\n"))
    _held(net, mid, "held: lane is busy; it gets the line when its current step ends")


def _keys(lane: Path) -> str:
    keys = Path(str(lane) + ".keys")
    return keys.read_text() if keys.exists() else ""


def test_owner_draft_in_the_prompt_is_left_alone(net, lanes):
    api = lanes.start(net.office.session, "api", mode="draft")
    net.start_hub()
    mid = msg_id(net.laptop.ok("send", "office-box/api", "--from", "client", input="hi\n"))
    _held(net, mid, "held: lane has unsent input in its prompt")
    assert typed(api) == []
    assert _keys(api) == ""
    assert "❯ owner draft\n" in lanes.screen(net.office.session, "api")


def test_owner_unsent_paste_is_never_typed_after_or_sent(net, lanes):
    api = lanes.start(net.office.session, "api", mode="paste")
    net.start_hub()
    mid = msg_id(net.laptop.ok("send", "office-box/api", "--from", "client", input="hi\n"))
    _held(net, mid, "held: lane has unsent input in its prompt")
    assert typed(api) == []
    assert _keys(api) == ""
    assert "❯ [Pasted text #1 +40 lines]\n" in lanes.screen(net.office.session, "api")


def test_dimmed_suggestion_counts_as_an_empty_prompt(net, lanes):
    api = lanes.start(net.office.session, "api", mode="suggest")
    net.start_hub()
    mid = msg_id(net.laptop.ok("send", "office-box/api", "--from", "client", input="hi\n"))
    wait_for(lambda: typed(api), timeout=20)
    assert typed(api) == [expected_line(mid, "laptop-box/client", "hi",
                                        net.office.data / "inbox")]


def test_unverified_line_is_removed_until_the_prompt_is_empty(net, lanes):
    api = lanes.start(net.office.session, "api", mode="garble")
    net.start_hub()
    mid = msg_id(net.laptop.ok("send", "office-box/api", "--from", "client", input="hi\n"))
    _held(net, mid, "held: could not confirm the typed line; it was removed again")
    assert typed(api) == []
    assert "❯ \n" in lanes.screen(net.office.session, "api")


def test_missing_lane_is_reported_and_message_waits(net, lanes):
    net.start_hub()
    mid = msg_id(net.laptop.ok("send", "office-box/nolane", "--from", "client", input="hi\n"))
    _held(net, mid, "held: no lane named nolane on office-box")
    lane = lanes.start(net.office.session, "nolane")
    wait_for(lambda: typed(lane), timeout=20)
    assert [ln.split()[2] for ln in typed(lane)] == [mid]


def test_only_the_receiving_machine_can_ack(net, lanes):
    lanes.start(net.office.session, "api")
    net.start_hub()
    mid = msg_id(net.laptop.ok("send", "office-box/api", "--from", "client", input="x\n"))
    wait_for(lambda: "  state:     delivered" in net.laptop.ok("status", mid).splitlines())
    r = net.laptop.run("ack", mid)
    assert r.returncode == 1
    assert r.stderr == f"cclane-multiconnect: no message {mid} for this machine\n"


def test_a_second_agent_on_the_same_machine_is_refused(net):
    net.start_hub()
    net.start_agent()
    r = net.laptop.run("agent")
    assert r.returncode == 1
    assert r.stderr == ("cclane-multiconnect: another delivery loop (agent or hub) is already "
                        "running on this machine\n")


def test_sender_lane_comes_from_tmux_when_run_inside_a_lane(net, lanes):
    api = lanes.start(net.office.session, "api")
    net.start_hub()
    env = " ".join(f"{k}='{v}'" for k, v in net.laptop.env.items()
                   if k.startswith(("CCLANE", "PATH")))
    lanes.tmux("new-window", "-t", f"={net.office.session}", "-n", "client",
               f"echo body | env {env} {BIN} send office-box/api")
    wait_for(lambda: typed(api))
    mid = typed(api)[0].split()[2]
    assert typed(api) == [expected_line(mid, "laptop-box/client", "body", net.office.data / "inbox")]


def test_hub_writes_every_message_to_its_log(net, lanes):
    lanes.start(net.office.session, "api")
    net.start_hub()
    mid = msg_id(net.laptop.ok("send", "office-box/api", "--from", "client", input="logged body\n"))
    wait_for(lambda: "  state:     delivered" in net.laptop.ok("status", mid).splitlines())
    net.office.ok("ack", mid)
    log = net.office.data / "messages.jsonl"
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    events = [json.loads(x) for x in log.read_text().splitlines()]
    mine = [e for e in events if e["id"] == mid]
    assert [e["event"] for e in mine] == ["sent", "typing", "delivered", "read"]
    assert (mine[0]["body"], mine[0]["from"], mine[0]["to"]) == (
        "logged body\n", "laptop-box/client", "office-box/api")
