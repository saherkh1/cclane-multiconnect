#!/usr/bin/env bash
# cclane-multiconnect installer.
#
#   ./install.sh               link the command and the Claude Code skill (every machine)
#   ./install.sh --hub         also write the hub's systemd --user unit (hub machine, Linux only)
#   ./install.sh --uninstall   remove whatever this script created
#   PREFIX=/usr/local/bin ./install.sh    put the command somewhere else
#
# Safe to run twice: links that are already right are left alone, anything different is moved
# to <name>.bak-<stamp>. It never enables, starts or stops a service: the steps are printed.
# It refuses to install without cclane, because the plugin cannot work without it.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX="${PREFIX:-$HOME/.local/bin}"
SKILL_DIR="${CLAUDE_SKILL_DIR:-$HOME/.claude/skills}"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT="cclane-multiconnect-hub.service"
STAMP="${STAMP:-$(date +%Y%m%d-%H%M%S)}"

HUB=0 UNINSTALL=0
for arg in "$@"; do
  case "$arg" in
    --hub)       HUB=1 ;;
    --uninstall) UNINSTALL=1 ;;
    -h|--help)   sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "install.sh: unknown option '$arg'" >&2; exit 1 ;;
  esac
done

link() {  # link <target> <dest>
  local target="$1" dest="$2"
  if [ -L "$dest" ] && [ "$(readlink "$dest")" = "$target" ]; then echo "  ok       $dest"; return; fi
  if [ -e "$dest" ] || [ -L "$dest" ]; then
    mv "$dest" "$dest.bak-$STAMP"; echo "  backup   $dest -> $dest.bak-$STAMP"
  fi
  ln -s "$target" "$dest"; echo "  linked   $dest -> $target"
}

unlink_ours() {  # unlink_ours <dest> <target>
  local dest="$1" target="$2"
  if [ -L "$dest" ] && [ "$(readlink "$dest")" = "$target" ]; then
    rm "$dest"; echo "  removed  $dest"
  elif [ -e "$dest" ] || [ -L "$dest" ]; then
    echo "  skipped  $dest (not created by this script)"
  fi
}

# The hub types into the tmux session cclane uses; a CC_SESSION set here goes into its unit.
case "${CC_SESSION:-}" in
  *[!A-Za-z0-9_.-]*) echo "install.sh: CC_SESSION may use only letters, digits, _ . -" >&2; exit 1 ;;
esac

# The hub needs cclane and tailscale on its PATH, wherever they are installed.
dir_of() { local p; p="$(command -v "$1" 2>/dev/null)" && dirname "$p"; }
UNIT_PATH="$PREFIX"
for d in "$(dir_of cclane || true)" "$(dir_of tailscale || true)" /usr/local/bin /usr/bin /bin; do
  case ":$UNIT_PATH:" in *":$d:"*) ;; *) [ -n "$d" ] && UNIT_PATH="$UNIT_PATH:$d" ;; esac
done

unit_text() {
  cat <<UNIT_EOF
[Unit]
Description=cclane-multiconnect hub (unix sockets only; published by tailscale serve)
After=network-online.target

[Service]
ExecStart=$REPO/bin/cclane-multiconnect hub
Environment=PATH=$UNIT_PATH
${CC_SESSION:+Environment=CC_SESSION=$CC_SESSION
}Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
UNIT_EOF
}

if [ "$UNINSTALL" = 1 ]; then
  echo "Uninstalling cclane-multiconnect:"
  unlink_ours "$PREFIX/cclane-multiconnect" "$REPO/bin/cclane-multiconnect"
  unlink_ours "$SKILL_DIR/cclane-multiconnect" "$REPO/skills/cclane-multiconnect"
  if [ -f "$UNIT_DIR/$UNIT" ] && grep -qxF "ExecStart=$REPO/bin/cclane-multiconnect hub" "$UNIT_DIR/$UNIT"; then
    echo "  ! stop it first if it runs: systemctl --user disable --now $UNIT"
    rm "$UNIT_DIR/$UNIT"; echo "  removed  $UNIT_DIR/$UNIT"
  fi
  echo "Done. Config and data were left in place (\${CCLANE_MULTICONNECT_CONFIG:-~/.config/cclane-multiconnect}, \${CCLANE_MULTICONNECT_DATA:-~/.local/share/cclane-multiconnect})."
  exit 0
fi

if ! command -v cclane >/dev/null 2>&1; then
  echo "install.sh: cclane is not installed (no \`cclane\` command on PATH)." >&2
  echo "Install cclane first: https://github.com/saherkh1/cclane" >&2
  exit 1
fi
command -v python3 >/dev/null 2>&1 || { echo "install.sh: python3 (3.9+) is required" >&2; exit 1; }
command -v tmux >/dev/null 2>&1 || { echo "install.sh: tmux is required" >&2; exit 1; }

echo "Installing cclane-multiconnect:"
chmod +x "$REPO/bin/cclane-multiconnect"
mkdir -p "$PREFIX" "$SKILL_DIR"
link "$REPO/bin/cclane-multiconnect" "$PREFIX/cclane-multiconnect"
link "$REPO/skills/cclane-multiconnect" "$SKILL_DIR/cclane-multiconnect"

if [ "$HUB" = 1 ]; then
  [ "$(uname -s)" = Linux ] || { echo "install.sh: --hub needs Linux with systemd" >&2; exit 1; }
  mkdir -p "$UNIT_DIR"
  if [ -f "$UNIT_DIR/$UNIT" ] && [ "$(cat "$UNIT_DIR/$UNIT")" = "$(unit_text)" ]; then
    echo "  ok       $UNIT_DIR/$UNIT"
  else
    if [ -e "$UNIT_DIR/$UNIT" ]; then
      mv "$UNIT_DIR/$UNIT" "$UNIT_DIR/$UNIT.bak-$STAMP"; echo "  backup   $UNIT_DIR/$UNIT.bak-$STAMP"
    fi
    unit_text > "$UNIT_DIR/$UNIT"; echo "  wrote    $UNIT_DIR/$UNIT"
  fi
  echo
  echo "Next, on this hub machine (nothing was started):"
  echo "  cclane-multiconnect setup-hub --url https://<this device>.<tailnet>.ts.net:8445"
  echo "  systemctl --user daemon-reload && systemctl --user enable --now $UNIT"
  echo "  loginctl enable-linger \"\$USER\"   (keeps the hub running after logout and reboot)"
  echo "  sudo tailscale serve --bg --https=8445 unix:<the serve.sock path setup-hub prints>"
else
  echo
  echo "Next: cclane-multiconnect setup --hub https://<hub device>.<tailnet>.ts.net:8445"
  echo "then make first contact with: cclane-multiconnect status"
  echo "and start delivery by hand when you want it:"
  echo "  cclane-multiconnect agent"
fi
case ":$PATH:" in *":$PREFIX:"*) ;; *) echo "! $PREFIX is not on your PATH" ;; esac
