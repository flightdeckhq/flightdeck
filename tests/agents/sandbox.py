"""Run a coding agent, or ``flightdeck connect``, with nothing of yours.

A ``Sandbox`` is a folder of its own with a home, a working directory and
an environment built from scratch. The recorders, the checks that run the
real agents and the playground start agents through it and never directly:

    with Sandbox(agents={"codex": "/path/to/codex"}) as box:
        box.write_config("codex", 'model = "gpt-5.6-luna"')
        result = box.run(["codex", "exec", "Reply with ok"], timeout=120)

What it guarantees, and raises ``SandboxRefused`` instead of breaking:

- ``claude`` is the stand-in (``scripts/fake-claude.sh``). ``PATH`` is one
  folder made here, then ``/usr/bin:/bin``; the caller's ``PATH`` is never
  extended. Before every start ``claude`` is resolved in that environment.
- The real Claude Code is not run, neither as the program nor as an
  argument that names an existing file or folder (``node <cli.js>``, also
  without the ``.js`` and as a flag's value, ``--require=<path>``). It is
  known by its name and by the paths its installers use, links followed.
- No variable, argument or configuration file names port 4000, where a
  developer's own Flightdeck listens.
- The working directory is a project of its own (an empty ``.git``), so an
  agent that reads instruction files such as ``AGENTS.md`` from its
  project's root down reads none of the caller's, and git finds no
  repository of the caller's.
- Every home and configuration variable points inside the sandbox.
- No credential is in an argument. Pass it with ``env``, for one run.
- Every run ends: it has a time limit, and its process group is stopped.

What it does not stop: a copy of Claude Code under another name in another
folder, whatever a program starts by itself, and an agent that looks for
instructions in every folder above, ``.git`` or not, or opens a path
outside. The sandbox is no file system jail, and its folder is below the
caller's home; ``base`` moves it.

README.md beside this file says when to use this and when to use the
Claude Code sandbox instead. Standard library only. Linux and macOS.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType

REPO = Path(__file__).resolve().parents[2]
STAND_IN_CLAUDE = REPO / "scripts" / "fake-claude.sh"
# Not under /tmp: Codex does not install its helper programs in a home
# below the system's temporary directory.
DEFAULT_BASE = Path.home() / ".cache" / "flightdeck-agent-sandbox"
SYSTEM_PATH = ("/usr/bin", "/bin")
# Where WSL mounts the Windows drives.
WINDOWS_DRIVES = Path("/mnt")

# The port a developer's own Flightdeck listens on, the default of
# `flightdeck` and of everything that connects to it.
REAL_FLIGHTDECK_PORT = 4000
# After a host, so that a number in an agent's JSON ("limit":4000) is none.
_REAL_PORT = re.compile(rf"(?<=[\w\].-]):{REAL_FLIGHTDECK_PORT}(?!\d)")
_SERVER_FLAG = re.compile(r"--?(?P<name>server|port)=(?P<value>.*)", re.DOTALL)
# Files an agent reads its settings from, looked through for that port.
_CONFIG_SUFFIXES = {".toml", ".json", ".jsonc", ".yaml", ".yml", ".env"}
# An agent's settings are a few KiB; anything larger is a cache of its own.
_CONFIG_MAX_BYTES = 1 << 20

# Variables that name a home or a configuration folder. A run may set one,
# to a folder inside the sandbox.
_FOLDER_VARIABLES = frozenset(
    {
        "HOME",
        "USERPROFILE",
        "LOCALAPPDATA",
        "APPDATA",
        "TMPDIR",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
        "CLAUDE_CONFIG_DIR",
        "CODEX_HOME",
        "COPILOT_HOME",
        "GEMINI_CLI_HOME",
        "OPENCODE_CONFIG_DIR",
        "FLIGHTDECK_DATA_DIR",
    }
)
# The shortest value of a credential variable worth looking for in an
# argument: a shorter one would match ordinary words.
_MIN_CREDENTIAL_LENGTH = 12
_CREDENTIAL_NAME = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD)")

# How often a running agent is looked at. Short beside any model call.
_POLL_SECS = 0.05
# What an agent gets between the request to stop and the kill: enough for
# Codex to close its telemetry, short enough not to matter in a test.
_STOP_GRACE_SECS = 3.0


class SandboxRefused(RuntimeError):
    """The sandbox would have broken one of its rules, so nothing ran."""


@dataclass(frozen=True)
class Agent:
    """How to keep one agent to its own folder and quiet."""

    command: str
    # Its own home variable -> the folder, relative to the sandbox's home.
    folders: Mapping[str, str] = field(default_factory=dict)
    env: Mapping[str, str] = field(default_factory=dict)
    # Its settings file and what turns updates and vendor telemetry off.
    config: str = ""
    quiet: str = ""


# By connector id. The switches are the ones the vendors document; each was
# seen to work when the agent's payloads were first captured.
AGENTS: dict[str, Agent] = {
    "codex": Agent(
        command="codex",
        folders={"CODEX_HOME": ".codex"},
        config=".codex/config.toml",
        # Dotted, so that a caller's own tables can follow.
        quiet="check_for_update_on_startup = false\nanalytics.enabled = false\n",
    ),
    "opencode": Agent(
        command="opencode",
        env={"OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_DISABLE_CLAUDE_CODE": "1"},
    ),
    "gemini-cli": Agent(
        command="gemini",
        folders={"GEMINI_CLI_HOME": "."},
        config=".gemini/settings.json",
        quiet=(
            '{"general": {"enableAutoUpdate": false, "enableAutoUpdateNotification": false},'
            ' "privacy": {"usageStatisticsEnabled": false}}\n'
        ),
    ),
    "copilot": Agent(
        command="copilot",
        folders={"COPILOT_HOME": ".copilot"},
        env={"COPILOT_AUTO_UPDATE": "false", "COPILOT_TELEMETRY_DISABLED": "true"},
    ),
}
# What `flightdeck connect` takes as an agent's name.
_CONNECTABLE = frozenset({*AGENTS, "claude-code", "cursor"})


@dataclass(frozen=True)
class Result:
    """How a run ended."""

    returncode: int
    stdout: str
    stderr: str
    # True when ``until`` ended the run rather than the program itself.
    stopped: bool


def _inside(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


def _is_windows_program(path: Path) -> bool:
    """A PE executable, which WSL starts under the Windows user's own
    account and settings, whatever the environment says."""
    try:
        with path.open("rb") as f:
            return f.read(2) == b"MZ"
    except OSError:
        return False


def _is_real_claude(path: Path) -> bool:
    """Whether a path is Claude Code itself or its package's folder, by its
    name or any of the places its installers put it, following links. A
    copy under another name in another folder is not recognised."""
    real = path.resolve()
    names = {path.name.lower(), real.name.lower()}
    # A folder may be called claude and hold anything.
    if names & {"claude", "claude.exe"} and not real.is_dir():
        return True
    return _in_claude_folder(real)


def _in_claude_folder(real: Path) -> bool:
    text = f"{real.as_posix()}/".lower()
    return "/claude/versions/" in text or "/@anthropic-ai/claude-code" in text


def _named_paths(argument: str, cwd: Path) -> list[Path]:
    """The files and folders an argument names: itself or, for a flag, the
    value after ``=``; also without the ``.js`` that node adds."""
    values = [argument]
    if argument.startswith("-") and "=" in argument:
        values.append(argument.split("=", 1)[1])
    # os.path.exists, because a prompt can be too long for a path, which
    # Path.exists raises for.
    return [
        cwd / name
        for value in values
        for name in (value, f"{value}.js")
        if os.path.exists(cwd / name)
    ]


class Sandbox:
    """A throwaway home, working directory and environment for agents.

    ``agents`` maps a connector id (``AGENTS``) to the program's path, or
    to ``None`` to take it from the caller's ``PATH``, which is refused when
    that leads into the caller's home. ``home_name`` names the home folder,
    for a home whose path has a space. ``base`` is the folder sandboxes are
    made in. ``keep`` leaves the folder behind, for a look at what an agent
    wrote."""

    def __init__(
        self,
        agents: Mapping[str, str | Path | None] | None = None,
        *,
        home_name: str = "home",
        base: Path | None = None,
        keep: bool = False,
    ) -> None:
        if sys.platform == "win32":
            raise SandboxRefused("the agent sandbox runs on Linux and macOS only")
        base = DEFAULT_BASE if base is None else base
        base.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="run-", dir=base)).resolve()
        self.keep = keep
        self._groups: list[subprocess.Popen[bytes]] = []
        try:
            self._build(agents or {}, home_name)
        except BaseException:
            self.close()
            raise

    def _build(self, agents: Mapping[str, str | Path | None], home_name: str) -> None:
        self.home = (self.root / home_name).resolve()
        if self.root not in self.home.parents:
            raise SandboxRefused(
                f"the home {home_name!r} is outside the sandbox's folder"
            )
        self.bin = self.root / "bin"
        self.work = self.root / "work"
        temp = self.root / "tmp"
        state = self.root / "claude-state"
        for folder in (self.home, self.bin, self.work, temp, state):
            folder.mkdir()
        # An agent takes the nearest folder with a .git for its project's
        # root. The root's own is for a run that starts beside work.
        for folder in (self.root, self.work):
            (folder / ".git").mkdir()
        shutil.copy(STAND_IN_CLAUDE, self.bin / "claude")
        (self.bin / "claude").chmod(0o755)
        self.env = {
            "HOME": str(self.home),
            # Read by an agent that looks for the Windows folders first.
            "USERPROFILE": str(self.home),
            "LOCALAPPDATA": str(self.home / "AppData" / "Local"),
            "TMPDIR": str(temp),
            "PATH": os.pathsep.join([str(self.bin), *SYSTEM_PATH]),
            # git passes over an empty .git and goes on upwards. It ignores a
            # ceiling that is the folder it starts in, so this is one above.
            "GIT_CEILING_DIRECTORIES": str(self.root.parent),
            "LANG": "C.UTF-8",
            # Local times in a recording tell where it was made.
            "TZ": "UTC",
            "TERM": "dumb",
            "FAKE_CLAUDE_STATE": str(state),
        }
        node = shutil.which("node")
        if node:
            self._link("node", Path(node))
        for name, program in agents.items():
            self._add_agent(name, program)

    def _add_agent(self, name: str, program: str | Path | None) -> None:
        agent = AGENTS.get(name)
        if agent is None:
            raise SandboxRefused(f"no agent named {name!r}; known: {sorted(AGENTS)}")
        if program is None:
            found = shutil.which(agent.command)
            if found is None:
                raise SandboxRefused(f"no {agent.command} command on PATH")
            path = Path(found)
            home = Path.home().resolve()
            if _inside(path.absolute(), home) or _inside(path.resolve(), home):
                raise SandboxRefused(
                    f"{agent.command} on PATH is in your home ({path}); name it by its path to use it"
                )
        else:
            path = Path(program).absolute()
            if not path.is_file():
                raise SandboxRefused(f"no such program: {path}")
        if _is_real_claude(path):
            raise SandboxRefused(f"{path} is Claude Code, which never runs here")
        if _inside(path, WINDOWS_DRIVES) or _inside(path.resolve(), WINDOWS_DRIVES):
            raise SandboxRefused(f"{path} is on a Windows drive")
        if _is_windows_program(path):
            raise SandboxRefused(f"{path} is a Windows executable")
        self._link(agent.command, path)
        self.env.update(agent.env)
        for variable, folder in agent.folders.items():
            target = (self.home / folder).resolve()
            target.mkdir(parents=True, exist_ok=True)
            self.env[variable] = str(target)
        if agent.quiet:
            self.write_config(name, "")

    def _link(self, name: str, program: Path) -> None:
        # The real path: a version manager's shim looks in HOME.
        (self.bin / name).symlink_to(program.resolve())

    def write_config(self, name: str, text: str) -> Path:
        """Write an agent's settings file: what keeps it quiet, then
        ``text``. For an agent whose settings are JSON, ``text`` replaces
        the whole file and has to repeat what keeps it quiet
        (``AGENTS[name].quiet``)."""
        agent = AGENTS[name]
        if not agent.config:
            raise SandboxRefused(f"{name} has no settings file known here")
        path = self.home / agent.config
        path.parent.mkdir(parents=True, exist_ok=True)
        if agent.config.endswith(".json") and text:
            path.write_text(text)
        else:
            path.write_text(agent.quiet + text)
        path.chmod(0o600)
        return path

    # -- the rules, checked before every start -------------------------------

    def _check(self, argv: Sequence[str], env: Mapping[str, str], cwd: Path) -> None:
        if env["PATH"] != self.env["PATH"]:
            raise SandboxRefused("PATH is the sandbox's own and cannot be set")
        for name in _FOLDER_VARIABLES & env.keys():
            if not _inside(Path(env[name]).resolve(), self.root):
                raise SandboxRefused(f"{name} points outside the sandbox")
        if not _inside(cwd.resolve(), self.root):
            raise SandboxRefused("the working directory is outside the sandbox")
        self._check_claude(env)
        self._check_program(argv, env, cwd)
        self._check_port(argv, env)
        credentials = [
            value
            for source in (os.environ, env)
            for name, value in source.items()
            if _CREDENTIAL_NAME.search(name) and len(value) >= _MIN_CREDENTIAL_LENGTH
        ]
        if any(value in arg for value in credentials for arg in argv):
            raise SandboxRefused(
                "an argument holds a credential; pass it with env, for this run only"
            )

    def _check_claude(self, env: Mapping[str, str]) -> None:
        found = shutil.which("claude", path=env["PATH"])
        stand_in = self.bin / "claude"
        if (
            found != str(stand_in)
            or stand_in.is_symlink()
            or stand_in.read_bytes() != STAND_IN_CLAUDE.read_bytes()
        ):
            raise SandboxRefused(f"claude is {found!r} here, not the stand-in")

    def _check_program(
        self, argv: Sequence[str], env: Mapping[str, str], cwd: Path
    ) -> None:
        found = shutil.which(argv[0], path=env["PATH"])
        if found is None:
            raise SandboxRefused(f"no program {argv[0]!r} in the sandbox")
        program = Path(found)
        named = [path for arg in argv[1:] for path in _named_paths(arg, cwd)]
        for path in (program, *named):
            if path != self.bin / "claude" and _is_real_claude(path):
                raise SandboxRefused(f"{path} is Claude Code, which never runs here")
        if _is_windows_program(program):
            raise SandboxRefused(f"{program} is a Windows executable")

    def _check_port(self, argv: Sequence[str], env: Mapping[str, str]) -> None:
        port = f"port {REAL_FLIGHTDECK_PORT}, your own Flightdeck"
        for name, value in env.items():
            if _REAL_PORT.search(value):
                raise SandboxRefused(f"the variable {name} names {port}")
        if any(_REAL_PORT.search(arg) for arg in argv):
            raise SandboxRefused(f"an argument names {port}")
        for folder, _, files in os.walk(self.home):
            for file in files:
                path = Path(folder) / file
                if path.suffix not in _CONFIG_SUFFIXES and file != ".env":
                    continue
                try:
                    info = path.stat()
                    if (
                        not stat.S_ISREG(info.st_mode)
                        or info.st_size > _CONFIG_MAX_BYTES
                    ):
                        continue
                    text = path.read_text(errors="replace")
                except OSError:
                    continue
                if _REAL_PORT.search(text):
                    raise SandboxRefused(f"{path.relative_to(self.root)} names {port}")
        if Path(argv[0]).name != "flightdeck":
            return
        # Its own flags, as Go reads them: one dash or two, the value in the
        # same word or the next.
        flags = [
            _SERVER_FLAG.fullmatch(f"{a}={b}" if "=" not in a else a)
            for a, b in zip(argv[1:], [*argv[2:], ""], strict=True)
        ]
        servers = [f for f in flags if f]
        if any(
            f["name"] == "port"
            and f["value"].strip().lstrip("0") == str(REAL_FLIGHTDECK_PORT)
            for f in servers
        ):
            raise SandboxRefused(f"an argument names {port}")
        if (
            "connect" in argv[1:2]
            and (_CONNECTABLE & set(argv[2:]) or "--all" in argv)
            and "--remove" not in argv
            and not servers
        ):
            raise SandboxRefused(
                f"flightdeck connect without --server or --port can fall back to {port}"
            )

    # -- running -------------------------------------------------------------

    def start(
        self,
        argv: Sequence[str | Path],
        *,
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
        stdin: int = subprocess.DEVNULL,
        stdout: int = subprocess.PIPE,
        stderr: int = subprocess.PIPE,
    ) -> subprocess.Popen[bytes]:
        """Start a program and return at once. ``close`` stops it."""
        words = [str(a) for a in argv]
        full = {**self.env, **(env or {})}
        cwd = self.work if cwd is None else cwd
        self._check(words, full, cwd)
        words[0] = shutil.which(words[0], path=full["PATH"]) or words[0]
        process = subprocess.Popen(
            words,
            env=full,
            cwd=cwd,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            start_new_session=True,
        )
        self._groups.append(process)
        return process

    def run(
        self,
        argv: Sequence[str | Path],
        *,
        timeout: float,
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
        until: Callable[[], bool] | None = None,
    ) -> Result:
        """Run a program to its end, with nothing on stdin.

        After ``timeout`` seconds it is stopped and
        ``subprocess.TimeoutExpired`` raised. ``until`` is asked while it
        runs; once it answers True the program is stopped, which is a
        normal end (``Result.stopped``). Whatever the program left running
        in its process group is stopped as well."""
        # Files, not pipes: a child that outlives the program would keep a
        # pipe open, and a pipe nobody reads fills up.
        with (
            tempfile.TemporaryFile(dir=self.root) as out,
            tempfile.TemporaryFile(dir=self.root) as err,
        ):
            process = self.start(
                argv, env=env, cwd=cwd, stdout=out.fileno(), stderr=err.fileno()
            )
            deadline = time.monotonic() + timeout
            stopped = expired = False
            try:
                while process.poll() is None:
                    if until is not None and until():
                        stopped = True
                        break
                    if time.monotonic() >= deadline:
                        expired = True
                        break
                    time.sleep(_POLL_SECS)
            finally:
                self._stop(process)
            texts = []
            for stream in (out, err):
                stream.seek(0)
                texts.append(stream.read().decode("utf-8", errors="replace"))
        if expired:
            raise subprocess.TimeoutExpired(
                [str(a) for a in argv], timeout, texts[0], texts[1]
            )
        return Result(process.returncode, texts[0], texts[1], stopped)

    def _stop(self, process: subprocess.Popen[bytes]) -> None:
        """Stop a process and whatever is left of its group."""

        def signal_group(number: int) -> None:
            try:
                os.killpg(process.pid, number)
            except (ProcessLookupError, PermissionError):
                # Gone already; macOS answers EPERM for a group of zombies.
                pass

        if process.poll() is None:
            signal_group(signal.SIGTERM)
            try:
                process.wait(_STOP_GRACE_SECS)
            except subprocess.TimeoutExpired:
                pass
        signal_group(signal.SIGKILL)
        process.wait()
        if process in self._groups:
            self._groups.remove(process)

    def close(self) -> None:
        """Stop everything that was started and delete the folder."""
        for process in list(self._groups):
            self._stop(process)
        if not self.keep:
            shutil.rmtree(self.root, ignore_errors=True)

    def __enter__(self) -> Sandbox:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self.close()
