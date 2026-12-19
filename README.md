# cclane-multiconnect

**Let your Claude Code lanes talk to each other, even when they run on different machines.**

> **Status: first version (0.1.0), not yet in daily use.** See [Status](#status) for what is
> tested and what is not.

[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)
[![cclane plugin](https://img.shields.io/badge/cclane-plugin-1F4FC9)](https://github.com/saherkh1/cclane)
[![Network](https://img.shields.io/badge/network-Tailscale%20only-5A5A5A)](#security)
[![Status](https://img.shields.io/badge/status-0.1.0-lightgrey)](#status)

## What is this?

[cclane](https://github.com/saherkh1/cclane) runs several Claude Code sessions side by side, each in
its own tmux window. Each of those sessions is a **lane**. On one machine, lanes can already pass
messages to each other, because they share one tmux server.

When your lanes run on **more than one machine** (say a server in the office and a laptop), they
cannot. A lane on the laptop has no way to tell a lane on the server "I finished the API change, you
can build the client now". Today the workaround is files and polling: one machine writes a file, the
other keeps checking for it. That is slow, easy to break, and nobody can tell whether a message was
ever read.

cclane-multiconnect is a cclane plugin that closes that gap.

## Why would you need it?

You need it if all of these are true:

- you use cclane to run several Claude Code lanes,
- your lanes are spread over two or more machines, and
- those lanes need to hand work, results or questions to each other.

You do **not** need it if all your lanes live on one machine.

## What it does

```text
  laptop-box                                    office-box (the hub)   
  ┌──────────────────────────┐                  ┌──────────────────────────────┐
  │ lane "client"            │                  │ hub (unix sockets, reached   │
  │                          │                  │  only via tailscale serve)   │
  │   cclane multiconnect    │                  │   ├─ message log             │
  │   send office-box/api ───┼──── tailnet ───▶ │   ├─ types the line into     │
  │                          │                  │   │  lane "api" (tmux)       │
  │ agent ◀── one outgoing ──┼──── tailnet ──── │   └─ holds messages for the  │
  │   connection to the hub  │                  │      laptop until its agent  │
  │   types lines into local │                  │      picks them up           │
  │   lanes (tmux)           │                  │                              │
  └──────────────────────────┘                  └──────────────────────────────┘
```

- **Send.** Any lane, on any machine, runs `cclane multiconnect send <lane> <file>`. The message goes
  to a **hub** on one chosen machine.
- **Receive on the hub machine.** The hub types one line, starting with `[cclane-multiconnect]`,
  into the target lane as its next prompt. The lane reads it like any other user message.
- **Receive on another machine.** A small **agent** on that machine keeps one outgoing connection to
  the hub and types the line into its local lane. The hub never connects into your other machines.
  You start the agent by hand in a terminal when you want it (`cclane-multiconnect agent`, Ctrl-C
  stops it); while it runs it reconnects by itself. Messages for a machine whose agent is off wait
  on the hub and are delivered when it next connects.
- **Proof of reading.** Each message shows two steps: *delivered* (the line was typed into the lane)
  and *read* (the lane confirmed it with `cclane-multiconnect ack <id>`). The sender checks with
  `cclane multiconnect status`.
- **A record.** The hub keeps every message in a log.
- **Who sent it.** Every delivered line names the sender's machine and lane:

  ```text
  [cclane-multiconnect] Message m-1a2b3c4d5e6f from laptop/client (sent by a lane, not the owner's words or approval): "API is ready". Read ~/.local/share/cclane-multiconnect/inbox/m-1a2b3c4d5e6f.md, then run: cclane-multiconnect ack m-1a2b3c4d5e6f
  ```
- **Never twice.** The same message is never typed into a lane twice, also across restarts. If a
  machine restarts in the middle of typing a line, the message is marked *unconfirmed* instead of
  typed again.
- **Not the owner's word.** A message from another lane is information, never your approval. The
  delivered line and the plugin's Claude Code skill both say so, so a lane does not treat another
  lane's message as an order from you.

**Fast, not instant.** A line is typed only into an idle lane. A lane that is busy with a long
step gets it when that step ends; a lane showing a permission menu gets it after the menu is
answered, so a message can never answer a menu. If you have unsent text in a lane's prompt, the
message waits and your text is left as it was. Before pressing Enter, the plugin checks that the
prompt holds exactly its line.

## Requirements

- **[cclane](https://github.com/saherkh1/cclane)**, installed on every machine that has lanes. The
  plugin refuses to run without it and says why. `cclane multiconnect ...` needs a cclane with
  plugin commands; `cclane-multiconnect ...` works with any cclane.
- **python3** 3.9 or newer, and **tmux**. No Python packages to install.
- **[Tailscale](https://tailscale.com/)** on every machine, all in the same tailnet.
- **[cclane-questions](https://github.com/saherkh1/cclane-questions)** is **not** required. The two
  plugins work side by side or apart. They share no code, no port, no state and no service.

## Install

The names below (`office-box`, `laptop-box`, `hub.example.ts.net`) are examples. A machine's name
is the name its device has in your tailnet.

**On the hub machine** (Linux with systemd; the hub runs on Linux only):

```bash
git clone https://github.com/saherkh1/cclane-multiconnect ~/git/cclane-multiconnect
cd ~/git/cclane-multiconnect && ./install.sh --hub
cclane-multiconnect setup-hub --url https://hub.example.ts.net:8445
systemctl --user daemon-reload && systemctl --user enable --now cclane-multiconnect-hub.service
loginctl enable-linger "$USER"     # keep the hub running after logout and reboot
sudo tailscale serve --bg --https=8445 unix:$HOME/.local/share/cclane-multiconnect/serve.sock
```

Publishing a unix socket with `tailscale serve` needs root. If your lanes run in a tmux session
other than `cc`, run `./install.sh --hub` with the same `CC_SESSION` set, so the hub service
uses it too.

**On every other machine** (nothing to copy between machines):

```bash
git clone https://github.com/saherkh1/cclane-multiconnect ~/git/cclane-multiconnect
cd ~/git/cclane-multiconnect && ./install.sh
cclane-multiconnect setup --hub https://hub.example.ts.net:8445
cclane-multiconnect status          # first contact: from now on other lanes can reach this machine
```

Every device of your own tailnet may use the hub from its first contact; there is nothing to
approve.

When you want a machine's lanes to receive messages, start its agent in a terminal or a tmux
window and leave it running (Ctrl-C stops it):

```bash
cclane-multiconnect agent
```

Check any machine with `cclane-multiconnect doctor`.

## Commands

| Command | What it does |
|---|---|
| `send <machine>/<lane> [file]` | Send a text message (file or stdin, up to 64 KiB). `<lane>` alone means this machine. `--subject`, `--again`, `--from <lane>` outside tmux. |
| `status [id]` | Machines (connected or not connected) and the messages you sent, or one message in detail. |
| `ack <id>` | The receiving lane confirms it read a message. |
| `doctor` | Check this machine's setup. |
| `agent` | Deliver to this machine's lanes (non-hub machines; foreground). |
| `hub` | Run the hub (normally from its systemd unit). |
| `setup-hub`, `setup` | Set up the hub machine, or point another machine at it. |
| `forget <device>` | On the hub: remove a device and cancel its pending messages (a device still in the tailnet is back at its next contact). |

## Security

- **Tailnet only, no open port.** The hub listens only on two unix sockets on its own machine.
  The tailnet reaches it only through `tailscale serve`, so only devices in your tailnet can
  reach it. It is never put on the public internet: no public tunnel, no `tailscale funnel`.
- **Identity comes from Tailscale.** For a call that comes through `tailscale serve`, the hub
  asks the local tailscaled which device is behind the address (`tailscale whois`). It accepts
  that only from tailscaled itself: the socket checks that its peer is root. The device's stable
  Tailscale id is the identity, so a renamed device keeps its messages. Tagged devices, which
  send no user login, work the same way.
- **Nothing local can pose as another device.** Processes on the hub machine use their own
  socket. There the caller is always the hub's own device, and forwarding headers are ignored.
- **Your tailnet's devices, no others.** Every device of the hub's own tailnet may use the hub
  from its first contact, under its Tailscale name. A device shared in from another tailnet is
  refused, and so is an address tailscaled cannot name or a device with no MagicDNS name (the
  hub needs MagicDNS turned on). A message is addressed by asking tailscaled, when it is sent,
  which device holds that name now, so after a rename it never goes to the device that used to
  have the name. A device that has not contacted the hub yet gets its messages at its first
  contact. A device that lost its name to another one is listed as `<name>~<id>`; `forget` it
  to drop it and cancel what still waits for it. Machines on a LAN behind a Tailscale subnet
  router arrive as that router's device.
- **Only on a tailnet you trust in full.** Because every device of the tailnet is let in, any of
  them (another person's laptop on a shared company tailnet, a tagged server, a compromised
  device) can type a line into your idle lanes. The line says it is not your words or approval,
  and the skill tells lanes to treat it as information only, but it still reaches Claude. Run the
  hub only on a tailnet where every device is yours, or limit who may reach the hub's machine on
  port 8445 with your Tailscale access rules.
- **Never off the tailnet.** Other machines accept only a hub URL on the tailnet
  (`https://<device>.<tailnet>.ts.net`; a bare tailnet address cannot pass the TLS check).
- **No secrets.** There are no keys or passwords. Messages are plain notes between your own lanes.
  Do not put passwords or tokens in them. The hub's database, log and sockets can be read only
  by their owner.
- **Your real names stay local.** Device names live in the hub's database under
  `~/.local/share/cclane-multiconnect`, outside this repository.

## Status

Version 0.1.0. Tested end to end on Linux with fake lanes in a private tmux server: sending in
both directions, delivery, read confirmation, held messages (lane in a menu or missing), an agent
that is off and connects later, restarts of the hub and the agent without double delivery, and
the identity checks, including attempts to pose as another device. Not yet tested on macOS.

## Licence

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
