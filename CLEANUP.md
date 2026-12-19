# Cleanup record

Things agents left behind that can be removed, and abandoned work. One line per item; remove the
line once the item is gone.

## Files and folders

- Tailscale serve entry on the office server, port 8445 (points at a socket that no longer exists). Needs root, so the owner removes it: `sudo tailscale serve --https=8445 off`.

## Worktrees and branches

- `feat/plugin` and `docs/readme` (both pushed; `feat/plugin` merged into `main`): can be deleted with `git push origin --delete feat/plugin docs/readme`; the owner decides.

## Abandoned code

- The plugin is not installed anywhere: uninstalled from the office server on 2026-12-18, when the owner found Claude Code's own cross-session messaging enough. The code stays in this repo, merged to `main` and public on the owner's word of 2026-12-19.
