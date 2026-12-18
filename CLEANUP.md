# Cleanup record

Things agents left behind that can be removed, and abandoned work. One line per item; remove the
line once the item is gone.

## Files and folders

- Tailscale serve entry on the office server, port 8445 (points at a socket that no longer exists). Needs root, so the owner removes it: `sudo tailscale serve --https=8445 off`.

## Worktrees and branches

- `feat/plugin` (pushed, not merged) and `docs/readme` (pushed): keep or delete; the owner decides.

## Abandoned code

- The whole plugin, retired by the owner on 2026-12-18 because Claude Code's own cross-session messaging covers the need. Uninstalled from the office server; code kept on `feat/plugin`. Keep or delete the repo: the owner decides.
