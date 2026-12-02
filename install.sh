#!/usr/bin/env bash
# Install t3-mcp-hub: one MCP endpoint for every coding agent on this machine.
# Safe to re-run; it updates in place and never deletes your servers.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="${T3_MCP_HOME:-$HOME/.local/share/t3-mcp-hub}"
CONF_DIR="$HOME/.config/t3-mcp"
PORT="${T3_MCP_PORT:-47900}"
ABSORB="${T3_MCP_ABSORB:-move}"
BIN_DIR="$HOME/.local/bin"

say()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31mxx\033[0m %s\n' "$*" >&2; exit 1; }

command -v python3 >/dev/null || die "python3 is required"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || die "Python 3.10+ is required"
command -v systemctl >/dev/null && systemctl --user show-environment >/dev/null 2>&1 \
  || die "systemd user services are required (see README for running the hub manually)"
command -v npx >/dev/null || warn "npx (Node.js) not found: remote/OAuth servers and npx-based servers won't start until you install Node.js"

say "Installing to $DEST"
mkdir -p "$DEST" "$CONF_DIR/logs" "$BIN_DIR"
cp "$REPO_DIR"/src/{hub.py,agents.py,t3mcp.py,acp_inject.py} "$DEST/"

if [ ! -x "$DEST/.venv/bin/python" ]; then
  if command -v uv >/dev/null; then uv venv -q "$DEST/.venv"; else python3 -m venv "$DEST/.venv"; fi
fi
say "Installing Python packages (mcp<2, uvicorn, starlette)"
if command -v uv >/dev/null; then
  uv pip install -q --python "$DEST/.venv/bin/python" -r "$REPO_DIR/requirements.txt"
else
  "$DEST/.venv/bin/python" -m pip install -q --upgrade -r "$REPO_DIR/requirements.txt"
fi

cat > "$BIN_DIR/t3-mcp" <<CLI
#!/usr/bin/env bash
export T3_MCP_PORT="$PORT"
exec "$DEST/.venv/bin/python" "$DEST/t3mcp.py" "\$@"
CLI
chmod +x "$BIN_DIR/t3-mcp"

# For ACP agents with no MCP config file of their own (e.g. GLM Agent in T3 Code): this wrapper
# starts the agent T3 Code installed and adds t3-hub to every ACP session. `t3-mcp link` points T3 Code at it.
rm -f "$BIN_DIR/t3-hub-npx"
cat > "$BIN_DIR/t3-hub-acp-glm" <<WRAP
#!/usr/bin/env bash
export T3_MCP_PORT="$PORT"
exec "$DEST/.venv/bin/python" "$DEST/acp_inject.py" --agent glm-acp-agent -- "\$@"
WRAP
chmod +x "$BIN_DIR/t3-hub-acp-glm"

if [ ! -f "$CONF_DIR/servers.json" ]; then
  printf '{\n  "mcpServers": {}\n}\n' > "$CONF_DIR/servers.json"
  chmod 600 "$CONF_DIR/servers.json"
fi

# The service needs the same Node/npx your shell uses (nvm/fnm/mise installs aren't on systemd's PATH).
NODE_DIR=""
if command -v node >/dev/null; then NODE_DIR="$(dirname "$(readlink -f "$(command -v node)")")"; fi
[ -d "$HOME/.local/share/fnm/aliases/default/bin" ] && NODE_DIR="$HOME/.local/share/fnm/aliases/default/bin"
# Use your login PATH too, so the hub can find agent CLIs (claude, codex...) installed via mise/asdf/npm.
SVC_PATH="${NODE_DIR:+$NODE_DIR:}$BIN_DIR:$PATH:/usr/local/bin:/usr/bin:/bin"
SVC_PATH="$(printf '%s' "$SVC_PATH" | tr ':' '\n' | grep -v -e '^$' -e '/run/user/' | awk '!seen[$0]++' | paste -sd: -)"

mkdir -p "$HOME/.config/systemd/user"
cat > "$HOME/.config/systemd/user/t3-mcp-hub.service" <<UNIT
[Unit]
Description=t3-mcp-hub: one MCP endpoint for all agents (http://127.0.0.1:$PORT/mcp)
After=network-online.target

[Service]
Environment=PATH=$SVC_PATH
Environment=T3_MCP_PORT=$PORT
Environment=T3_MCP_ABSORB=$ABSORB
ExecStart=$DEST/.venv/bin/python $DEST/hub.py
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
UNIT
systemctl --user daemon-reload
systemctl --user enable t3-mcp-hub.service >/dev/null 2>&1
systemctl --user restart t3-mcp-hub.service

say "Waiting for the hub"
for _ in $(seq 1 30); do
  curl -fsS "http://127.0.0.1:$PORT/status" >/dev/null 2>&1 && break
  sleep 1
done
curl -fsS "http://127.0.0.1:$PORT/status" >/dev/null 2>&1 || die "hub didn't start: journalctl --user -u t3-mcp-hub -n 50"

if [ "$ABSORB" != "off" ]; then
  say "Moving MCP servers already configured in your agents into the hub"
  "$BIN_DIR/t3-mcp" absorb $([ "$ABSORB" = copy ] && echo --copy)
fi
say "Linking every installed agent to the hub"
"$BIN_DIR/t3-mcp" link

case ":$PATH:" in *":$BIN_DIR:"*) ;; *) warn "$BIN_DIR is not on your PATH; add it to use 't3-mcp'";; esac
echo
say "Done. Servers come up over the next minute; check with:  t3-mcp status"
say "Restart running agents / T3 Code threads so they load 't3-hub'."
