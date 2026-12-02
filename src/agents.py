"""Per-agent MCP config adapters.

Each adapter knows where one agent keeps its *user-level* MCP servers and can:
  - link / unlink the hub (an entry named "t3-hub" pointing at the hub URL)
  - list the other servers configured there, converted to the hub's format
  - remove a server from that agent (after it has been moved into the hub)
Every file is backed up before it is changed.
"""
import glob, json, os, re, shutil, subprocess, time

try:
    import tomllib
except ImportError:  # Python < 3.11
    tomllib = None

HUB_NAME = "t3-hub"
H = os.path.expanduser
BACKUP_DIR = H(os.environ.get("T3_MCP_BACKUPS", "~/.config/t3-mcp/backups"))


def hub_url():
    return f"http://127.0.0.1:{int(os.environ.get('T3_MCP_PORT', '47900'))}/mcp"


def backup(path):
    if os.path.exists(path):
        os.makedirs(BACKUP_DIR, exist_ok=True)
        name = path.replace(H("~"), "~").strip("/").replace("/", "_")
        shutil.copy2(path, os.path.join(BACKUP_DIR, f"{name}.{time.strftime('%Y%m%d-%H%M%S')}"))


def read_json(path):
    try:
        with open(path) as f:
            txt = f.read().strip()
        return json.loads(txt) if txt else {}
    except FileNotFoundError:
        return {}


def write_json(path, data):
    path = os.path.realpath(path)  # keep symlinked configs (e.g. Antigravity) intact
    backup(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".t3mcp.tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def which(*names):
    return any(shutil.which(n) for n in names)


def remote_spec(url, headers=None, transport=None):
    """Remote servers without static headers usually need OAuth; mcp-remote handles that (and
    plain no-auth servers) and caches tokens in ~/.mcp-auth."""
    if headers:
        spec = {"url": url, "headers": headers}
        if transport == "sse":
            spec["transport"] = "sse"
        return spec
    args = ["-y", "mcp-remote", url]
    if transport == "sse":
        args += ["--transport", "sse-only"]
    return {"command": "npx", "args": args}


def from_common(v):
    """Convert the common {"command","args","env"} / {"url"|"httpUrl"|"serverUrl","headers"} shape."""
    if not isinstance(v, dict):
        return None
    url = v.get("url") or v.get("httpUrl") or v.get("serverUrl")
    if url:
        t = v.get("type") or v.get("transport")
        return remote_spec(url, v.get("headers"), "sse" if t == "sse" else None)
    if v.get("command"):
        spec = {"command": v["command"], "args": list(v.get("args") or [])}
        if v.get("env"):
            spec["env"] = v["env"]
        if v.get("cwd"):
            spec["cwd"] = v["cwd"]
        return spec
    return None


def toml_str(v):
    return json.dumps(v)  # JSON strings are valid TOML basic strings


class Agent:
    name = ""
    where = ""
    url_key = "url"
    def add(self, name, spec): raise NotImplementedError
    def present(self): return False
    def linked(self): return False
    def link(self, on=True): raise NotImplementedError
    def servers(self): return {}          # {name: hub_spec}
    def remove(self, name): raise NotImplementedError


class JsonAgent(Agent):
    """Agents that store {"mcpServers": {name: {...}}} in one JSON file."""
    def __init__(self, name, path, entry, bins, home, key="mcpServers", disabled_key=None):
        self.name, self.path, self.entry, self.bins, self.home, self.key = name, H(path), entry, bins, home, key
        self.where = path
    def present(self): return which(*self.bins) or os.path.isdir(H(self.home))
    def _servers(self): return read_json(self.path).get(self.key, {}) or {}
    def linked(self): return HUB_NAME in self._servers()
    def link(self, on=True):
        d = read_json(self.path)
        s = d.setdefault(self.key, {})
        if on:
            if s.get(HUB_NAME) == self.entry(): return
            s[HUB_NAME] = self.entry()
        else:
            if HUB_NAME not in s: return
            s.pop(HUB_NAME)
        write_json(self.path, d)
    def servers(self):
        out = {}
        for n, v in self._servers().items():
            if n == HUB_NAME or (isinstance(v, dict) and v.get("disabled")):
                continue
            spec = from_common(v)
            if spec: out[n] = spec
        return out
    def remove(self, name):
        d = read_json(self.path)
        if d.get(self.key, {}).pop(name, None) is not None:
            write_json(self.path, d)
    def add(self, name, spec):
        d = read_json(self.path)
        if spec.get("url"):
            e = {k: v for k, v in self.entry().items() if k not in ("url", "httpUrl", "serverUrl")}
            e[[k for k in ("url", "httpUrl", "serverUrl") if k in self.entry()][0]] = spec["url"]
            if spec.get("headers"): e["headers"] = spec["headers"]
        else:
            e = {"command": spec["command"], "args": spec.get("args", [])}
            if spec.get("env"): e["env"] = spec["env"]
            if self.name == "copilot": e.update({"type": "local", "tools": ["*"]})
        d.setdefault(self.key, {})[name] = e
        write_json(self.path, d)


class Claude(Agent):
    """Claude Code keeps user-scope servers in ~/.claude.json; that file is rewritten by running
    Claude sessions, so changes go through the `claude mcp` CLI instead of editing it."""
    name, where, path = "claude", "~/.claude.json (user scope, via `claude mcp`)", H("~/.claude.json")
    def present(self): return which("claude")
    def _servers(self): return read_json(self.path).get("mcpServers", {}) or {}
    def linked(self): return HUB_NAME in self._servers()
    def _cli(self, *args):
        return subprocess.run(["claude", "mcp", *args], capture_output=True, text=True, timeout=60)
    def link(self, on=True):
        cur = self._servers().get(HUB_NAME)
        if on and cur and cur.get("url") == hub_url(): return
        if cur: self._cli("remove", "-s", "user", HUB_NAME)
        if on:
            r = self._cli("add", "--transport", "http", "-s", "user", HUB_NAME, hub_url())
            if r.returncode: raise RuntimeError((r.stderr or r.stdout).strip())
    def servers(self):
        out = {}
        for n, v in self._servers().items():
            if n == HUB_NAME: continue
            spec = from_common(v)
            if spec: out[n] = spec
        return out
    def add(self, name, spec):
        if spec.get("url"):
            e = {"type": "sse" if spec.get("transport") == "sse" else "http", "url": spec["url"]}
            if spec.get("headers"): e["headers"] = spec["headers"]
        else:
            e = {"type": "stdio", "command": spec["command"], "args": spec.get("args", [])}
            if spec.get("env"): e["env"] = spec["env"]
        r = self._cli("add-json", "-s", "user", name, json.dumps(e))
        if r.returncode: raise RuntimeError((r.stderr or r.stdout).strip())
    def remove(self, name):
        backup(self.path)
        r = self._cli("remove", "-s", "user", name)
        if r.returncode: raise RuntimeError((r.stderr or r.stdout).strip())


class Codex(Agent):
    name, where, path = "codex", "~/.codex/config.toml", H("~/.codex/config.toml")
    def present(self): return which("codex") or os.path.isdir(H("~/.codex"))
    def _text(self): return open(self.path).read() if os.path.exists(self.path) else ""
    def _data(self):
        if not tomllib: return {}
        try: return tomllib.loads(self._text())
        except Exception: return {}
    def linked(self): return HUB_NAME in self._data().get("mcp_servers", {})
    @staticmethod
    def _strip(txt, name):
        # drop [mcp_servers.NAME] and its sub-tables like [mcp_servers.NAME.env]
        pat = rf'(?ms)^\[mcp_servers\.(?:"{re.escape(name)}"|{re.escape(name)})(?:\.[^\]]+)?\]\n.*?(?=^\[|\Z)'
        return re.sub(pat, "", txt)
    def _write(self, txt):
        backup(self.path)
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w") as f:
            f.write(re.sub(r"\n{3,}", "\n\n", txt).strip() + "\n")
    def link(self, on=True):
        txt = self._text()
        block = f'[mcp_servers.{HUB_NAME}]\nurl = "{hub_url()}"\n'
        if on and block in txt: return
        if not on and f"[mcp_servers.{HUB_NAME}]" not in txt: return
        txt = self._strip(txt, HUB_NAME)
        if on: txt = txt.rstrip() + "\n\n" + block
        self._write(txt)
    def servers(self):
        out = {}
        for n, v in self._data().get("mcp_servers", {}).items():
            if n == HUB_NAME or v.get("enabled") is False: continue
            if v.get("url"):
                headers = dict(v.get("http_headers") or {})
                env_var = v.get("bearer_token_env_var")
                if env_var: headers["Authorization"] = "Bearer ${" + env_var + "}"
                out[n] = remote_spec(v["url"], headers or None)
            elif v.get("command"):
                spec = {"command": v["command"], "args": list(v.get("args") or [])}
                if v.get("env"): spec["env"] = v["env"]
                if v.get("cwd"): spec["cwd"] = v["cwd"]
                out[n] = spec
        return out
    def add(self, name, spec):
        lines = [f"[mcp_servers.{toml_str(name) if not re.match(r'^[A-Za-z0-9_-]+$', name) else name}]"]
        if spec.get("url"):
            lines.append(f"url = {toml_str(spec['url'])}")
            if spec.get("headers"):
                lines.append("http_headers = { " + ", ".join(f"{toml_str(k)} = {toml_str(v)}" for k, v in spec["headers"].items()) + " }")
        else:
            lines.append(f"command = {toml_str(spec['command'])}")
            lines.append("args = [" + ", ".join(toml_str(a) for a in spec.get("args", [])) + "]")
            if spec.get("env"):
                lines.append("env = { " + ", ".join(f"{toml_str(k)} = {toml_str(v)}" for k, v in spec["env"].items()) + " }")
        self._write(self._strip(self._text(), name).rstrip() + "\n\n" + "\n".join(lines) + "\n")
    def remove(self, name):
        txt = self._text()
        new = self._strip(txt, name)
        if new != txt: self._write(new)


class OpenCode(Agent):
    name, where, path = "opencode", "~/.config/opencode/opencode.json", H("~/.config/opencode/opencode.json")
    def present(self): return which("opencode") or os.path.isdir(H("~/.config/opencode"))
    def _mcp(self, d=None): return (d or read_json(self.path)).get("mcp", {}) or {}
    def linked(self): return HUB_NAME in self._mcp()
    def link(self, on=True):
        d = read_json(self.path); m = d.setdefault("mcp", {})
        entry = {"type": "remote", "url": hub_url(), "enabled": True}
        if on:
            if m.get(HUB_NAME) == entry: return
            m[HUB_NAME] = entry
        else:
            if HUB_NAME not in m: return
            m.pop(HUB_NAME)
        write_json(self.path, d)
    def _entries(self):
        m = self._mcp()
        items = [(n, v, None) for n, v in m.items() if n != "servers"]
        # some configs nest servers under "mcp.servers"
        if isinstance(m.get("servers"), dict) and "type" not in m["servers"]:
            items += [(n, v, "servers") for n, v in m["servers"].items()]
        return items
    def servers(self):
        out = {}
        for n, v, _ in self._entries():
            if n == HUB_NAME or not isinstance(v, dict) or v.get("enabled") is False: continue
            if v.get("type") == "remote" and v.get("url"):
                out[n] = remote_spec(v["url"], v.get("headers"))
            elif v.get("type") == "local" and v.get("command"):
                cmd = v["command"] if isinstance(v["command"], list) else [v["command"]]
                spec = {"command": cmd[0], "args": cmd[1:]}
                if v.get("environment"): spec["env"] = v["environment"]
                out[n] = spec
        return out
    def add(self, name, spec):
        d = read_json(self.path); m = d.setdefault("mcp", {})
        if spec.get("url"):
            e = {"type": "remote", "url": spec["url"], "enabled": True}
            if spec.get("headers"): e["headers"] = spec["headers"]
        else:
            e = {"type": "local", "command": [spec["command"], *spec.get("args", [])], "enabled": True}
            if spec.get("env"): e["environment"] = spec["env"]
        m[name] = e
        write_json(self.path, d)
    def remove(self, name):
        d = read_json(self.path); m = d.get("mcp", {})
        changed = m.pop(name, None) is not None
        if isinstance(m.get("servers"), dict) and m["servers"].pop(name, None) is not None:
            changed = True
            if not m["servers"]: m.pop("servers")
        if changed: write_json(self.path, d)


class Vibe(Agent):
    """Mistral Vibe: [[mcp_servers]] array-of-tables in ~/.vibe/config.toml."""
    name, where = "vibe", "~/.vibe/config.toml"
    path = H("~/.vibe/config.toml")
    def present(self): return which("vibe") or os.path.isdir(H("~/.vibe"))
    def _text(self):
        try: return open(self.path).read()
        except FileNotFoundError: return ""
    def _blocks(self, text):
        # returns [(start, end, name)] for each [[mcp_servers]] table
        out = []
        for m in re.finditer(r"(?m)^\[\[mcp_servers\]\][^\n]*\n(?:(?!\[)[^\n]*\n?)*", text):
            n = re.search(r'(?m)^\s*name\s*=\s*"([^"]*)"', m.group(0))
            out.append((m.start(), m.end(), n.group(1) if n else None))
        return out
    def _parsed(self):
        try:
            import tomllib
            return tomllib.loads(self._text()).get("mcp_servers", []) or []
        except Exception:
            return []
    def linked(self): return any(s.get("name") == HUB_NAME for s in self._parsed())
    def _write(self, text):
        backup(self.path); os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".t3mcp.tmp"
        with open(tmp, "w") as f: f.write(text)
        os.replace(tmp, self.path)
    def _drop(self, text, name):
        for a, b, n in reversed(self._blocks(text)):
            if n == name: text = text[:a] + text[b:]
        return text
    def _append(self, text, name, spec):
        lines = ["[[mcp_servers]]", f"name = {toml_str(name)}"]
        if spec.get("url"):
            lines += ['transport = "streamable-http"', f"url = {toml_str(spec['url'])}"]
            if spec.get("headers"):
                lines.append("headers = { " + ", ".join(f"{toml_str(k)} = {toml_str(v)}" for k, v in spec["headers"].items()) + " }")
        else:
            lines += ['transport = "stdio"', f"command = {toml_str(spec['command'])}",
                      "args = [" + ", ".join(toml_str(a) for a in spec.get("args", [])) + "]"]
            if spec.get("env"):
                lines.append("env = { " + ", ".join(f"{toml_str(k)} = {toml_str(v)}" for k, v in spec["env"].items()) + " }")
        return text.rstrip("\n") + ("\n\n" if text.strip() else "") + "\n".join(lines) + "\n"
    def link(self, on=True):
        t = self._drop(self._text(), HUB_NAME)
        if on: t = self._append(t, HUB_NAME, {"url": hub_url()})
        if t != self._text(): self._write(t)
    def servers(self):
        out = {}
        for s in self._parsed():
            n = s.get("name")
            if not n or n == HUB_NAME or s.get("disabled"): continue
            spec = from_common(s)
            if spec: out[n] = spec
        return out
    def remove(self, name):
        t = self._drop(self._text(), name)
        if t != self._text(): self._write(t)
    def add(self, name, spec):
        self._write(self._append(self._drop(self._text(), name), name, spec))


class T3Acp(Agent):
    """ACP agents in T3 Code that only take MCP servers from the client (no config file of their
    own). Linking sets their T3 Code `commandPath` to t3-hub-acp-glm, which adds t3-hub to each session."""
    AGENTS = {"glm-acp-agent"}
    name, where = "t3-acp", "~/.t3/userdata/settings.json (GLM Agent)"
    settings = H("~/.t3/userdata/settings.json")
    wrapper = H("~/.local/bin/t3-hub-acp-glm")
    def _instances(self, d):
        return [v for v in (d.get("providerInstances") or {}).values()
                if isinstance(v, dict) and v.get("driver") == "acpRegistry"
                and (v.get("config") or {}).get("agentId") in self.AGENTS]
    def present(self): return bool(self._instances(read_json(self.settings)))
    def linked(self):
        ins = self._instances(read_json(self.settings))
        return bool(ins) and all(i["config"].get("commandPath") == self.wrapper for i in ins)
    def link(self, on=True):
        d = read_json(self.settings); changed = False
        for i in self._instances(d):
            c = i["config"]
            if on and c.get("commandPath") != self.wrapper:
                c["commandPath"] = self.wrapper; changed = True
            elif not on and c.get("commandPath") == self.wrapper:
                c.pop("commandPath"); changed = True
        if changed: write_json(self.settings, d)


def all_agents():
    url = hub_url
    return [
        Claude(),
        Codex(),
        OpenCode(),
        JsonAgent("copilot", "~/.copilot/mcp-config.json", lambda: {"type": "http", "url": url(), "tools": ["*"]}, ("copilot",), "~/.copilot"),
        JsonAgent("cursor", "~/.cursor/mcp.json", lambda: {"url": url()}, ("cursor-agent", "cursor"), "~/.cursor"),
        JsonAgent("gemini", "~/.gemini/settings.json", lambda: {"httpUrl": url()}, ("gemini",), "~/.gemini"),
        JsonAgent("kiro", "~/.kiro/settings/mcp.json", lambda: {"url": url()}, ("kiro-cli", "kiro"), "~/.kiro"),
        JsonAgent("junie", "~/.junie/mcp/mcp.json", lambda: {"url": url()}, ("junie",), "~/.junie"),
        JsonAgent("antigravity", "~/.gemini/config/mcp_config.json", lambda: {"serverUrl": url()}, ("antigravity",), "~/.gemini/antigravity"),
        *[JsonAgent(f"t3-antigravity-{os.path.basename(d)[:8]}", os.path.join(d, "config", "mcp_config.json"),
                    lambda: {"serverUrl": url()}, (), d)
          for d in sorted(glob.glob(H("~/.t3/userdata/providers/antigravity/*")))],
        Vibe(),
        T3Acp(),
        JsonAgent("windsurf", "~/.codeium/windsurf/mcp_config.json", lambda: {"serverUrl": url()}, ("windsurf",), "~/.codeium/windsurf"),
    ]


def watched_paths():
    return [a.path for a in all_agents() if getattr(a, "path", None)]


def absorb(hub_servers, mode="move", log=print):
    """Copy servers found in any agent into hub_servers; with mode="move" also remove them from
    that agent so every agent reaches them through the hub instead. Returns True if hub_servers changed."""
    changed = False
    for ag in all_agents():
        if not ag.present():
            continue
        try:
            found = ag.servers()
        except Exception as e:
            log(f"{ag.name}: could not read servers ({e})"); continue
        for name, spec in found.items():
            target = name
            existing = hub_servers.get(name)
            if existing is not None and existing != spec:
                same_url = lambda s: (s.get("url") or (s.get("args") or [None])[-1])
                if same_url(existing) != same_url(spec):
                    target = f"{name}-{ag.name}"
                    existing = hub_servers.get(target)
            if existing is not None and existing.get("enabled") is False and existing != spec:
                existing = None  # a working copy replaces a disabled one (e.g. one with a placeholder token)
            if existing is None:
                hub_servers[target] = spec
                changed = True
                log(f"{ag.name}: added '{name}' to the hub" + (f" as '{target}'" if target != name else ""))
            if mode == "move":
                try:
                    ag.remove(name)
                    log(f"{ag.name}: '{name}' now comes from the hub (removed the direct entry)")
                except Exception as e:
                    log(f"{ag.name}: couldn't remove direct '{name}' ({e})")
        if mode != "off":
            try:
                ag.link(True)
            except Exception as e:
                log(f"{ag.name}: couldn't link the hub ({e})")
    return changed


def restore(hub_servers, log=print):
    """Put every hub server back into every installed agent (used by uninstall)."""
    for ag in all_agents():
        if not ag.present():
            continue
        have = ag.servers()
        for name, spec in hub_servers.items():
            if spec.get("enabled") is False or name in have:
                continue
            try:
                ag.add(name, spec); log(f"{ag.name}: restored '{name}'")
            except Exception as e:
                log(f"{ag.name}: couldn't restore '{name}' ({e})")
