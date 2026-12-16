# cclane-multiconnect

**Let your Claude Code lanes talk to each other, even when they run on different machines.**

> **Status: planned. Nothing here is built yet.** This repository holds the plan and the licence.
> The commands and parts below describe what the plugin *will* do. Do not try to install it yet.

[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)
[![cclane plugin](https://img.shields.io/badge/cclane-plugin-1F4FC9)](https://github.com/saherkh1/cclane)
[![Network](https://img.shields.io/badge/network-Tailscale%20only-5A5A5A)](#security)
[![Status](https://img.shields.io/badge/status-planned-lightgrey)](#status)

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

## What it will do

```text
  laptop                                        office server (the hub)
  ┌──────────────────────────┐                  ┌──────────────────────────────┐
  │ lane "client"            │                  │ hub (loopback only)          │
  │   cclane multiconnect    │                  │   ├─ message log             │
  │   send api msg.md ───────┼──── tailnet ───▶ │   ├─ types the line into     │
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
- **Proof of reading.** Each message shows two steps: *delivered* (the line was typed into the lane)
  and *read* (the lane confirmed it with `cclane multiconnect ack <id>`). The sender checks with
  `cclane multiconnect status`.
- **A record.** The hub keeps every message in a log.
- **Who sent it.** Every delivered line names the sender's machine and lane, for example
  `[cclane-multiconnect] from laptop/client: ...`.
- **Not the owner's word.** A message from another lane is information, never your approval. The
  delivered line and the plugin's Claude Code skill both say so, so a lane does not treat another
  lane's message as an order from you.

**Fast, not instant.** A lane that is busy with a long step sees the message when that step ends,
the same way it would see anything you type.

## Requirements

- **[cclane](https://github.com/saherkh1/cclane)**, installed on every machine that has lanes. The
  plugin refuses to run without it and says why.
- **[Tailscale](https://tailscale.com/)** on every machine, all in the same tailnet.
- **[cclane-questions](https://github.com/saherkh1/cclane-questions)** is **not** required. The two
  plugins work side by side or apart. They share no code, no port, no state and no service.

## Security

- **Tailnet only.** The hub listens on `127.0.0.1` and is reachable only through
  `tailscale serve`, so only devices in your tailnet can reach it. It is never put on the public
  internet: no public tunnel, no `tailscale funnel`.
- **Caller identity.** The hub checks the Tailscale identity of every caller and turns away anyone
  it does not know.
- **No secrets in messages or logs.** Messages are plain notes between your own lanes. Do not put
  passwords or tokens in them.
- **Your real names stay local.** Hostnames, logins and tailnet names go in a local config file that
  git ignores, never in this repository.

## Status

Planned. The design is being agreed. Nothing is built or released yet, and none of the commands
above exist yet. This section will list what works once the first release lands.

## Licence

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
