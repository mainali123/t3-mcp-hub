#!/usr/bin/env python3
"""t3-mcp: manage t3-mcp-hub, one MCP endpoint shared by all your coding agents.

  t3-mcp status                       servers behind the hub, their state and tool counts
  t3-mcp list                         servers in the hub's config
  t3-mcp add NAME --url URL           add a remote server (OAuth handled by mcp-remote)
  t3-mcp add NAME --url URL --header "Authorization=Bearer xyz"   (static-auth remote)
  t3-mcp add NAME [--env K=V] -- COMMAND [ARGS...]                 (local stdio server)
  t3-mcp remove|enable|disable NAME
  t3-mcp login NAME                   finish a browser sign-in for a remote server
  t3-mcp edit                         open servers.json in $EDITOR
  t3-mcp agents                       which agents are installed / linked
  t3-mcp link [AGENT...]              point agents at the hub (default: all installed)
  t3-mcp unlink [AGENT...]            remove the hub from agents
  t3-mcp absorb [--copy]              pull servers configured in agents into the hub now
  t3-mcp restore                      copy hub servers back into every agent (used by uninstall)
  t3-mcp logs [NAME]                  follow the hub log, or one server's log
  t3-mcp doctor                       check the whole setup

You can also add servers the normal way in any agent (e.g. `claude mcp add ...`): the hub
notices within a few seconds, moves the server into its config, and every agent gets it.
"""
import argparse, json, os, shutil, subprocess, sys, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agents as agent_cfg  # noqa: E402

CONFIG = os.path.expanduser(os.environ.get("T3_MCP_CONFIG", "~/.config/t3-mcp/servers.json"))
PORT = int(os.environ.get("T3_MCP_PORT", "47900"))


def load():
    try:
        with open(CONFIG) as f:
            return json.load(f)
    except FileNotFoundError:
        return {"mcpServers": {}}


def save(data):
    os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
    tmp = CONFIG + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, CONFIG)


def kv(pairs):
    out = {}
    for p in pairs or []:
        k, sep, v = p.partition("=")
        if not sep:
            k, _, v = p.partition(":")
        out[k.strip()] = v.strip()
    return out


def hub_status():
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/status", timeout=3) as r:
            return json.load(r)
    except Exception as e:
        return {"error": f"Hub not reachable on port {PORT} ({e}). Start it: systemctl --user restart t3-mcp-hub"}


def cmd_status(_):
    s = hub_status()
    if "error" in s:
        print(s["error"]); return 1
    print(f"Hub: http://127.0.0.1:{PORT}/mcp   config: {s['config']}")
    if not s["servers"]:
        print("  (no servers yet: t3-mcp add ... or add one in any agent)")
    total = 0
    for n, v in s["servers"].items():
        total += v["tools"]
        mark = {"ready": "✓", "error": "✗"}.get(v["state"], "…")
        err = f"\n      {v['error'][:200]}" if v.get("error") else ""
        print(f"  {mark} {n:<22} {v['state']:<10} {v['tools']:>3} tools{err}")
    print(f"  {total} tools in total")


def cmd_list(_):
    servers = load().get("mcpServers", {})
    if not servers:
        print("  (empty)")
    for n, v in servers.items():
        off = "  (disabled)" if v.get("enabled") is False else ""
        what = v.get("url") or " ".join([v.get("command", "")] + list(v.get("args", [])))
        print(f"  {n:<22} {what}{off}")


def cmd_add(a):
    data = load(); servers = data.setdefault("mcpServers", {})
    cmd = a.cmd[1:] if a.cmd and a.cmd[0] == "--" else a.cmd
    if a.url:
        spec = agent_cfg.remote_spec(a.url, kv(a.header) or None, "sse" if a.sse else None)
    elif cmd:
        spec = {"command": cmd[0], "args": cmd[1:]}
    else:
        sys.exit("Give --url URL, or -- COMMAND [ARGS...]")
    if a.env:
        spec["env"] = kv(a.env)
    servers[a.name] = spec
    save(data)
    print(f"Added '{a.name}'. All linked agents get its tools as {a.name}__<tool> within a few seconds.")
    if spec.get("command") == "npx" and "mcp-remote" in spec.get("args", []):
        print(f"If it needs a sign-in and `t3-mcp status` shows an error, run: t3-mcp login {a.name}")


def cmd_remove(a):
    data = load()
    if data.get("mcpServers", {}).pop(a.name, None) is None:
        sys.exit(f"No server named '{a.name}'")
    save(data); print(f"Removed '{a.name}'")


def cmd_toggle(a, on):
    data = load(); s = data.get("mcpServers", {}).get(a.name)
    if s is None:
        sys.exit(f"No server named '{a.name}'")
    if on:
        s.pop("enabled", None)
    else:
        s["enabled"] = False
    save(data); print(("Enabled" if on else "Disabled") + f" '{a.name}'")


def cmd_login(a):
    s = load().get("mcpServers", {}).get(a.name)
    if not s or "mcp-remote" not in s.get("args", []):
        sys.exit(f"'{a.name}' doesn't use a browser sign-in (only --url servers without --header do).")
    print("Your browser opens for the sign-in. When this terminal prints that the proxy is\n"
          "established (or Connected), press Ctrl+C.\n")
    try:
        subprocess.run([s["command"], *s["args"]], env={**os.environ, **(s.get("env") or {})})
    except KeyboardInterrupt:
        pass
    save(load())  # touch the file so the hub reconnects with the new token
    print("\nSigned in. The hub reconnects in a few seconds; check with: t3-mcp status")


def cmd_edit(_):
    subprocess.run([os.environ.get("EDITOR") or os.environ.get("VISUAL") or "nano", CONFIG])


def pick(names):
    ags = {a.name: a for a in agent_cfg.all_agents()}
    if not names:
        return [a for a in ags.values() if a.present()]
    bad = [n for n in names if n not in ags]
    if bad:
        sys.exit(f"Unknown agent(s): {', '.join(bad)}. Known: {', '.join(ags)}")
    return [ags[n] for n in names]


def cmd_link(a, on=True):
    for ag in pick(a.agents):
        try:
            ag.link(on)
            print(f"  ✓ {ag.name:<9} {'linked' if on else 'unlinked'}   {ag.where}")
        except Exception as e:
            print(f"  ✗ {ag.name:<9} {e}")
    if on:
        print("\nRestart running agents (or start new T3 Code threads) so they load 't3-hub'.")


def cmd_agents(_):
    for ag in agent_cfg.all_agents():
        if not ag.present():
            state = "not installed"
        else:
            state = "linked" if ag.linked() else "NOT linked"
            extra = ag.servers()
            if extra:
                state += f"  + direct: {', '.join(extra)}"
        print(f"  {ag.name:<9} {state:<40} {ag.where}")


def cmd_absorb(a):
    data = load(); servers = data.setdefault("mcpServers", {})
    if agent_cfg.absorb(servers, mode="copy" if a.copy else "move", log=lambda m: print("  " + m)):
        save(data)
    print("Done." if servers else "Nothing to absorb.")


def cmd_restore(_):
    agent_cfg.restore(load().get("mcpServers", {}), log=lambda m: print("  " + m))


def cmd_logs(a):
    if a.name:
        os.execvp("tail", ["tail", "-n", "80", "-f", os.path.join(os.path.dirname(CONFIG), "logs", f"{a.name}.log")])
    os.execvp("journalctl", ["journalctl", "--user", "-u", "t3-mcp-hub", "-n", "80", "-f"])


def cmd_doctor(_):
    ok = True
    def check(cond, good, bad):
        nonlocal ok
        print(("  ✓ " + good) if cond else ("  ✗ " + bad)); ok &= bool(cond)
    check(os.path.exists(CONFIG), f"config {CONFIG}", f"no config at {CONFIG} (run install.sh)")
    check(shutil.which("npx"), "npx found (needed for mcp-remote and npx-based servers)", "npx not found: install Node.js")
    svc = subprocess.run(["systemctl", "--user", "is-active", "t3-mcp-hub"], capture_output=True, text=True).stdout.strip()
    check(svc == "active", "service t3-mcp-hub is running", f"service t3-mcp-hub is '{svc}': systemctl --user restart t3-mcp-hub")
    s = hub_status()
    check("error" not in s, "hub answers on /status", s.get("error", ""))
    for n, v in (s.get("servers") or {}).items():
        check(v["state"] == "ready", f"{n}: {v['tools']} tools", f"{n}: {v['state']} {v.get('error') or ''}")
    for ag in agent_cfg.all_agents():
        if ag.present():
            check(ag.linked(), f"{ag.name} linked", f"{ag.name} not linked: t3-mcp link {ag.name}")
    return 0 if ok else 1


def main():
    p = argparse.ArgumentParser(prog="t3-mcp", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd")
    for c in ("status", "list", "edit", "agents", "doctor"):
        sub.add_parser(c)
    ad = sub.add_parser("add")
    ad.add_argument("name"); ad.add_argument("--url"); ad.add_argument("--sse", action="store_true")
    ad.add_argument("--header", action="append", help="K=V (repeatable)"); ad.add_argument("--env", action="append", help="K=V (repeatable)")
    ad.add_argument("cmd", nargs=argparse.REMAINDER)
    for c in ("remove", "enable", "disable", "login"):
        sub.add_parser(c).add_argument("name")
    for c in ("link", "unlink"):
        sub.add_parser(c).add_argument("agents", nargs="*")
    sub.add_parser("absorb").add_argument("--copy", action="store_true", help="keep the agents' own entries too")
    sub.add_parser("logs").add_argument("name", nargs="?")
    sub.add_parser("restore", help="copy hub servers back into every agent (before uninstalling)")
    a = p.parse_args()
    return {
        "status": cmd_status, "list": cmd_list, "add": cmd_add, "remove": cmd_remove,
        "enable": lambda a: cmd_toggle(a, True), "disable": lambda a: cmd_toggle(a, False),
        "login": cmd_login, "edit": cmd_edit, "link": cmd_link, "unlink": lambda a: cmd_link(a, False),
        "agents": cmd_agents, "absorb": cmd_absorb, "restore": cmd_restore, "logs": cmd_logs, "doctor": cmd_doctor,
    }.get(a.cmd or "status", cmd_status)(a)


if __name__ == "__main__":
    sys.exit(main() or 0)
