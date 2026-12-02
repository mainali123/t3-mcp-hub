#!/usr/bin/env bash
# Remove t3-mcp-hub. Servers the hub took over are first copied back into every agent,
# so nothing stops working. Pass --no-restore to skip that.
set -euo pipefail
DEST="${T3_MCP_HOME:-$HOME/.local/share/t3-mcp-hub}"
if [ -x "$DEST/.venv/bin/python" ]; then
  # stop the hub first so it doesn't pull the restored servers straight back in
  systemctl --user stop t3-mcp-hub.service 2>/dev/null || true
  [ "${1:-}" = "--no-restore" ] || "$HOME/.local/bin/t3-mcp" restore || true
  "$HOME/.local/bin/t3-mcp" unlink || true
fi
systemctl --user disable --now t3-mcp-hub.service 2>/dev/null || true
rm -f "$HOME/.config/systemd/user/t3-mcp-hub.service" "$HOME/.local/bin/t3-mcp"
systemctl --user daemon-reload 2>/dev/null || true
rm -rf "$DEST"
echo "Removed the hub. Your server list is kept at ~/.config/t3-mcp/servers.json and"
echo "the agent config backups at ~/.config/t3-mcp/backups/."
