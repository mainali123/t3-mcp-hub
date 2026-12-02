#!/usr/bin/env python3
"""ACP pass-through that adds the t3-hub MCP server to every session.

Some ACP agents (e.g. GLM ACP Agent) have no global MCP config file; they only use the MCP
servers the client (T3 Code, Zed...) sends in session/new|load|resume. This wrapper sits
between the client and the agent and appends t3-hub to that list.

usage: acp_inject.py --agent AGENT_ID [--] [ARGS...]   resolve the agent from T3's ACP registry
       acp_inject.py --exec PROGRAM [--] [ARGS...]     run PROGRAM directly
"""
import glob, json, os, platform, subprocess, sys, threading

PORT = int(os.environ.get("T3_MCP_PORT", "47900"))
HUB_URL = f"http://127.0.0.1:{PORT}/mcp"
SESSION_METHODS = {"session/new", "session/load", "session/resume", "session/fork"}
T3_HOME = os.path.expanduser(os.environ.get("T3_HOME", "~/.t3"))


def platform_key():
    m = platform.machine().lower()
    arch = "aarch64" if m in ("arm64", "aarch64") else "x86_64"
    osname = {"linux": "linux", "darwin": "darwin", "win32": "windows"}.get(sys.platform, sys.platform)
    return f"{osname}-{arch}"


def resolve_agent(agent_id):
    """Find the executable T3 Code would run for a registry agent. T3 passes the registry's
    arguments itself; we only need the program."""
    reg = json.load(open(os.path.join(T3_HOME, "caches", "acp-registry", "registry.json")))
    agent = next((a for a in reg.get("agents", []) if a.get("id") == agent_id), None)
    if not agent:
        sys.exit(f"acp_inject: agent '{agent_id}' not in T3's ACP registry")
    dist = agent.get("distribution", {})
    for kind in ("npx", "uvx"):
        if kind in dist:
            # T3 Code installs npx agents under ~/.t3/tools/<id>/<version>/npm/bin/<id>
            bins = glob.glob(os.path.join(T3_HOME, "tools", agent_id, "*", "npm", "bin", "*"))
            if bins:
                return [max(bins, key=os.path.getmtime)]
            return [kind, "-y", dist[kind]["package"], *dist[kind].get("args", [])]
    if "binary" in dist:
        cmd = dist["binary"].get(platform_key(), {}).get("cmd", "")
        cmd = cmd[2:] if cmd.startswith("./") else cmd
        versions = sorted(glob.glob(os.path.join(T3_HOME, "tools", agent_id, "*", platform_key(), cmd)),
                          key=lambda p: [int(x) if x.isdigit() else x for x in p.split(os.sep)[-3].replace("-", ".").split(".")])
        if versions:
            return [versions[-1]]
    sys.exit(f"acp_inject: can't find an installed executable for '{agent_id}'")


def main():
    argv = sys.argv[1:]
    if len(argv) >= 2 and argv[0] == "--agent":
        cmd, rest = resolve_agent(argv[1]), argv[2:]
    elif len(argv) >= 2 and argv[0] == "--exec":
        cmd, rest = [argv[1]], argv[2:]
    else:
        sys.exit(__doc__)
    if rest[:1] == ["--"]:
        rest = rest[1:]

    child = subprocess.Popen([*cmd, *rest], stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
    http_ok = {"v": True}  # updated from the agent's initialize response
    pending_init = set()

    def hub_entry():
        if http_ok["v"]:
            return {"type": "http", "name": "t3-hub", "url": HUB_URL, "headers": []}
        # agent only speaks stdio MCP: bridge to the hub with mcp-remote
        return {"name": "t3-hub", "command": "npx", "args": ["-y", "mcp-remote", HUB_URL, "--allow-http"], "env": []}

    def client_to_agent():
        for line in sys.stdin.buffer:
            try:
                msg = json.loads(line)
                meth = msg.get("method")
                if meth == "initialize" and "id" in msg:
                    pending_init.add(msg["id"])
                elif meth in SESSION_METHODS and isinstance(msg.get("params"), dict):
                    servers = msg["params"].setdefault("mcpServers", [])
                    if isinstance(servers, list) and not any(isinstance(s, dict) and s.get("name") == "t3-hub" for s in servers):
                        servers.append(hub_entry())
                        line = (json.dumps(msg) + "\n").encode()
            except (ValueError, AttributeError):
                pass
            try:
                child.stdin.write(line); child.stdin.flush()
            except BrokenPipeError:
                break
        try:
            child.stdin.close()
        except Exception:
            pass

    def agent_to_client():
        for line in child.stdout:
            if pending_init:
                try:
                    msg = json.loads(line)
                    if msg.get("id") in pending_init and "result" in msg:
                        pending_init.discard(msg["id"])
                        caps = (msg["result"].get("agentCapabilities") or {}).get("mcpCapabilities") or {}
                        http_ok["v"] = bool(caps.get("http"))
                except ValueError:
                    pass
            sys.stdout.buffer.write(line); sys.stdout.buffer.flush()

    t = threading.Thread(target=client_to_agent, daemon=True); t.start()
    agent_to_client()
    sys.exit(child.wait())


if __name__ == "__main__":
    main()
