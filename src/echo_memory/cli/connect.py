"""echo-memory connect: use the hosted service, with no database of your own.

The self-hosted path needs Docker and a Postgres with Apache AGE. That is the
right default for a tool that promises your memory never leaves your machine,
and it is a lot to ask of somebody deciding whether the idea is any good. This
is the other door: paste a key, and every agent tool on the machine is pointed
at the hosted service.

It writes the same configuration files `install` writes, with one difference
that matters: the hosted server is reached over HTTP with a bearer token rather
than spawned as a local process, so there is no database URL anywhere and
nothing to keep running.

The key is not minted here. Getting one means signing in, which means a
browser, and a CLI that asks for an email and a password would be collecting
credentials it has no business seeing. So this prints where to get one and
takes it as an argument.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

DEFAULT_ENDPOINT = "https://api.echo-mem.com"

# Pinned, not floating. `-y mcp-remote@latest` resolves at every client
# launch, so a breaking release upstream would break every Desktop install at
# once, with no change on this side to point at. Raising this is a deliberate
# act with a release behind it.
MCP_REMOTE_VERSION = "0.16.7"

# Keys are minted as em_live_<random>. Checked before anything is written,
# because a config file containing a typo fails at the client with an
# authentication error that says nothing about which of five files is wrong.
KEY_PREFIX = "em_live_"


class ConnectError(Exception):
    pass


def validate(api_key: str) -> str:
    key = (api_key or "").strip()
    if not key:
        raise ConnectError(
            "no key given. Get one at https://api.echo-mem.com - sign in, create a "
            "key for the tool you use, then run: echo-memory connect <key>"
        )
    if not key.startswith(KEY_PREFIX):
        raise ConnectError(
            f"that does not look like an Echo Memory key (they start {KEY_PREFIX!r}). "
            "Copy it from the page that created it; it is shown only once."
        )
    return key


def mcp_entry(api_key: str, endpoint: str = DEFAULT_ENDPOINT) -> dict:
    """The hosted server is HTTP with a bearer token, not a spawned process.

    Nothing here carries a database URL, which is the whole point: a machine
    connected this way has no Postgres, no container and no local state.
    """
    return {
        "type": "http",
        "url": f"{endpoint.rstrip('/')}/mcp",
        "headers": {"Authorization": f"Bearer {api_key}"},
    }


def stdio_entry(api_key: str, endpoint: str = DEFAULT_ENDPOINT) -> dict:
    """The same server, reached through a stdio bridge.

    Claude Desktop does not accept the HTTP entry above. It reads the file,
    rejects the entry, logs

        Skipped invalid MCP server config entries: [echo-memory]

    to ~/Library/Logs/Claude/main.log, and starts with no memory at all - while
    `echo-memory connect` printed "replaced Claude Desktop" and read as a
    success. Verified 2026-11-25. A connect command that reports success and
    leaves the agent with no memory is worse than one that fails, because the
    person has no reason to look at a log.

    So Desktop gets `mcp-remote`, which speaks stdio to the client and HTTP to
    us. `npx` is not used directly as the command: Desktop launches servers
    without a login shell, so a node installed by nvm or Homebrew is not on the
    PATH it inherits and the entry fails with ENOENT. Resolving the absolute
    interpreter and CLI path here means the config works under the environment
    Desktop actually provides.

    The token goes in `env` rather than inline in `args`. mcp-remote expands
    `${AUTH}` itself, and an argument vector is visible to every process on the
    machine through `ps` while an environment is not.
    """
    node, npx_cli = _resolve_node()
    return {
        "command": node,
        "args": [
            npx_cli, "-y", f"mcp-remote@{MCP_REMOTE_VERSION}",
            f"{endpoint.rstrip('/')}/mcp",
            "--header", "Authorization:${AUTH}",
        ],
        "env": {"AUTH": f"Bearer {api_key}"},
    }


def _resolve_node() -> tuple[str, str]:
    """Absolute paths to the node binary and npm's npx-cli.js.

    Raises rather than guessing. A config naming a node that is not there
    fails inside the client, where the only evidence is a line in a log file
    nobody opens; failing here puts the problem in front of the person who can
    fix it, while they are looking at a terminal.
    """
    node = shutil.which("node")
    if not node:
        raise ConnectError(
            "Claude Desktop needs Node.js to reach the hosted service, and "
            "`node` is not on PATH. Install Node 18 or newer and run this "
            "again, or connect Claude Code instead, which needs nothing."
        )
    npx = shutil.which("npx")
    if not npx:
        raise ConnectError("`node` was found but `npx` was not; reinstall Node.js.")

    # npx on PATH is a shim whose shebang re-resolves node from the
    # environment, which is the problem being avoided. The real entry point is
    # npm's npx-cli.js, and where that sits depends on how Node was installed.
    #
    # Under fnm and nvm the PATH entry is a symlink straight AT npx-cli.js, so
    # resolving it lands on the file itself; under Homebrew and the official
    # installer it lands in a bin directory with the script alongside or one
    # level up. A first version only handled the second shape and raised on
    # this machine, which is the usual result of writing a path layout from
    # memory instead of looking at one.
    real = Path(npx).resolve()
    if real.name == "npx-cli.js" and real.is_file():
        return node, str(real)
    for candidate in (
        real.parent / "npx-cli.js",
        real.parent / "node_modules/npm/bin/npx-cli.js",
        real.parent.parent / "lib/node_modules/npm/bin/npx-cli.js",
        real.parent.parent / "node_modules/npm/bin/npx-cli.js",
    ):
        if candidate.is_file():
            return node, str(candidate)
    raise ConnectError(
        f"found npx at {npx}, resolving to {real}, but no npx-cli.js near it. "
        "Reinstall Node.js, or connect Claude Code instead, which needs "
        "nothing beyond this command."
    )


def _merge_json(path: Path, key_path: list[str], entry: dict) -> str:
    """Add our server to a config without disturbing anyone else's.

    These files belong to the user's editor, not to this project. Rewriting one
    wholesale would remove every other MCP server they have registered, which
    is a worse outcome than not being installed.
    """
    existing: dict = {}
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8")) or {}
        except json.JSONDecodeError as e:
            raise ConnectError(
                f"{path} is not valid JSON, so it was left alone: {e}. "
                "Fix or move it and run this again."
            ) from e

    node = existing
    for part in key_path[:-1]:
        node = node.setdefault(part, {})
    was = key_path[-1] in node
    node[key_path[-1]] = entry

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    return "replaced" if was else "added"


def targets(home: Path) -> list[tuple[str, Path, list[str], str]]:
    """Where each client keeps its MCP servers, and how it wants to be told.

    Only clients that are actually present. Creating Cursor's config on a
    machine with no Cursor leaves a file nobody asked for, and "installed into
    4 tools" on a machine with one is a lie the next person has to debug.
    """
    found: list[tuple[str, Path, list[str], str]] = []
    claude_desktop = home / "Library/Application Support/Claude/claude_desktop_config.json"
    if claude_desktop.parent.is_dir():
        # stdio, not http. See stdio_entry for the log line Desktop emits when
        # given the http form, and why a silent rejection is worse than a
        # failure.
        found.append(
            ("Claude Desktop", claude_desktop, ["mcpServers", "echo-memory"], "stdio")
        )
    if (home / ".cursor").is_dir():
        found.append(
            ("Cursor", home / ".cursor/mcp.json", ["mcpServers", "echo-memory"], "http")
        )
    return found


def connect(api_key: str, home: Path, endpoint: str = DEFAULT_ENDPOINT) -> dict:
    key = validate(api_key)
    http = mcp_entry(key, endpoint)
    written = []
    for name, path, key_path, transport in targets(home):
        entry = http if transport == "http" else stdio_entry(key, endpoint)
        action = _merge_json(path, key_path, entry)
        written.append(
            {"client": name, "path": str(path), "action": action,
             "transport": transport}
        )
    return {"endpoint": endpoint, "written": written, "entry": http}


def render(result: dict) -> str:
    lines = ["Connected to the hosted service.", "", f"  endpoint   {result['endpoint']}/mcp"]
    for w in result["written"]:
        via = "" if w.get("transport") != "stdio" else "  via mcp-remote (stdio)"
        lines.append(f"  {w['action']:<9}  {w['client']} ({w['path']}){via}")
    if not result["written"]:
        lines.append("  no client config files found on this machine")

    # Claude Code is not written to as a file: it owns its own registry and
    # `claude mcp add` is the supported way in. Printing the command is honest
    # about which door each client uses.
    header = result["entry"]["headers"]["Authorization"]
    lines += [
        "",
        "Claude Code keeps its own registry, so add it with:",
        "",
        f"  claude mcp add --transport http --scope user echo-memory {result['endpoint']}/mcp \\",
        f'    --header "{header}"',
        "",
        "Then restart each client. An MCP server holds the code and config it",
        "started with, so a running one will not pick this up.",
        "",
        "Nothing was written for the engine itself: connected this way there is no",
        "local database, and no memory stored on this machine.",
    ]
    return "\n".join(lines) + "\n"


def run(args, _config=None, _conn=None) -> int:
    try:
        result = connect(
            getattr(args, "api_key", "") or "",
            Path.home(),
            getattr(args, "endpoint", None) or DEFAULT_ENDPOINT,
        )
    except ConnectError as e:
        print(f"error: {e}")
        return 1
    print(render(result), end="")
    return 0
