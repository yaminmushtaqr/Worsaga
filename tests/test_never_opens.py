"""Nothing Worsaga does opens, launches or previews a file it saved.

Worsaga starts programs in two places, both on purpose and neither with a
downloaded file: the desktop notifier (``notify.py``) and the scheduler
registration of auto-sync (``autosync.py``). Everything that could hand a
file to whatever the desktop associates with it - ``os.startfile``, the
``webbrowser`` module, ``xdg-open``, macOS ``open``, Windows ``start``, a
shell - is absent from the source, and this keeps it that way.
"""

import ast
import os
import subprocess
import webbrowser
from pathlib import Path
from unittest.mock import patch

import pytest

from worsaga import mcp_server
from worsaga.cli import main

SRC = Path(__file__).resolve().parent.parent / "src" / "worsaga"

#: Programs whose job is to open a file or address with whatever the
#: desktop associates with it, or to run a command line through a shell.
_LAUNCHERS = {
    "xdg-open", "gio", "gnome-open", "kde-open", "kde-open5", "wslview",
    "open", "start", "explorer", "explorer.exe", "rundll32",
    "rundll32.exe", "cmd", "cmd.exe", "sh", "bash", "zsh",
}

#: Spellings of the same thing inside a script Worsaga hands to another
#: program (the notifier passes PowerShell a script, for instance).
_LAUNCHING_WORDS = (
    "xdg-open", "start-process", "invoke-item", "shellexecute", "startfile",
    "webbrowser", "open -a", "cmd /c", "cmd.exe /c",
)

#: Words that may appear in one named module because it only prints them.
#: ``autosync.render_command`` shows the user, on Windows, a PowerShell
#: line they can paste to run the scheduled command themselves; Worsaga
#: never executes that text (the scheduler is given an argv list).
_SHOWN_NOT_RUN = {("autosync.py", "start-process")}

_OS_LAUNCHERS = {"startfile", "system", "popen"}
_OS_LAUNCHER_PREFIXES = ("spawn", "exec", "posix_spawn")

#: Functions that hand what they are given to the desktop or a shell,
#: by their full dotted name. Any function of the ``webbrowser`` and
#: ``pty`` modules counts.
_LAUNCH_FUNCTIONS = {
    "os.startfile", "os.system", "os.popen",
    "click.launch", "click.termui.launch", "click.utils.launch",
    "asyncio.create_subprocess_shell",
    "subprocess.getoutput", "subprocess.getstatusoutput",
}
_LAUNCH_MODULES = ("webbrowser", "pty")

#: Functions that start the program their first argument names.
_PROGRAM_STARTERS = {
    "subprocess.run", "subprocess.Popen", "subprocess.call",
    "subprocess.check_call", "subprocess.check_output",
    "asyncio.create_subprocess_exec",
}


def _program_name(value):
    """The file name of the program at the path *value*, as a desktop reads it."""
    return value.strip().replace("\\", "/").rsplit("/", 1)[-1].lower()


def _is_launch_function(dotted):
    if dotted in _LAUNCH_FUNCTIONS or dotted.split(".")[0] in _LAUNCH_MODULES:
        return True
    module, _, name = dotted.rpartition(".")
    return module == "os" and name.startswith(_OS_LAUNCHER_PREFIXES)


def _aliases(tree):
    """Map each name an import binds to the dotted name it stands for."""
    bound = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    bound[alias.asname] = alias.name
                else:
                    head = alias.name.split(".")[0]
                    bound[head] = head
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for alias in node.names:
                bound[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return bound


def _dotted(node, aliases):
    """The dotted name an expression like ``a.b.c`` stands for, or ``None``."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(aliases.get(node.id, node.id))
    return ".".join(reversed(parts))


def _docstrings(tree):
    found = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef),
        ):
            body = getattr(node, "body", [])
            if (
                body and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                found.add(id(body[0].value))
    return found


def _launches(source, name="<source>"):
    """Every way *source* could open a file or start a shell, as messages.

    Names are read through the imports that bound them, so a launcher
    renamed on import (``from click import launch as show``, ``import os
    as system_api``) is still the launcher, and a program is recognised
    by the name of its file whatever directory it is given in.
    """
    tree = ast.parse(source, name)
    docstrings = _docstrings(tree)
    aliases = _aliases(tree)
    problems = []
    for node in ast.walk(tree):
        where = f"{name}:{getattr(node, 'lineno', '?')}"
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in _LAUNCH_MODULES:
                    problems.append(f"{where} imports {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            module = (node.module or "").split(".")[0]
            if module in _LAUNCH_MODULES:
                problems.append(f"{where} imports from {node.module}")
            for alias in node.names:
                if _is_launch_function(f"{node.module}.{alias.name}"):
                    problems.append(f"{where} imports {node.module}.{alias.name}")
        elif isinstance(node, ast.Attribute):
            dotted = _dotted(node, aliases)
            if node.attr in ("startfile", "create_subprocess_shell"):
                problems.append(f"{where} uses .{node.attr}")
            elif dotted and _is_launch_function(dotted):
                problems.append(f"{where} uses {dotted}")
        elif isinstance(node, ast.Call):
            dotted = _dotted(node.func, aliases) or ""
            if dotted != getattr(node.func, "id", None) and _is_launch_function(dotted):
                # A bare name that an import bound to a launcher.
                problems.append(f"{where} calls {dotted}")
            for keyword in node.keywords:
                if (
                    keyword.arg == "shell"
                    and not (
                        isinstance(keyword.value, ast.Constant)
                        and keyword.value.value is False
                    )
                ):
                    problems.append(f"{where} passes shell=")
            first = node.args[0] if node.args else None
            if (
                (dotted in _PROGRAM_STARTERS or _is_launch_function(dotted))
                and isinstance(first, ast.Constant)
                and isinstance(first.value, str)
                and _program_name(first.value) in _LAUNCHERS
            ):
                problems.append(f"{where} starts {first.value!r}")
        elif isinstance(node, (ast.List, ast.Tuple)) and node.elts:
            first = node.elts[0]
            if (
                isinstance(first, ast.Constant) and isinstance(first.value, str)
                and _program_name(first.value) in _LAUNCHERS
            ):
                problems.append(f"{where} builds a command for {first.value!r}")
        elif (
            isinstance(node, ast.Constant) and isinstance(node.value, str)
            and id(node) not in docstrings
        ):
            lowered = node.value.lower()
            for word in _LAUNCHING_WORDS:
                if word in lowered and (name, word) not in _SHOWN_NOT_RUN:
                    problems.append(f"{where} spells {word!r}")
    return problems


def test_nothing_in_the_source_can_open_a_file():
    problems = []
    for path in sorted(SRC.rglob("*.py")):
        problems += _launches(path.read_text(encoding="utf-8"), path.name)
    assert problems == []


@pytest.mark.parametrize(
    "snippet",
    [
        "import os\nos.startfile(path)\n",
        "from os import startfile\n",
        "import webbrowser\nwebbrowser.open(url)\n",
        "from webbrowser import open as browse\n",
        "import subprocess\nsubprocess.run(['xdg-open', path])\n",
        "import subprocess\nsubprocess.Popen(('open', path))\n",
        "import subprocess\nsubprocess.run(['cmd', '/c', 'start', path])\n",
        "import subprocess\nsubprocess.run(f'open {path}', shell=True)\n",
        "import os\nos.system('xdg-open ' + path)\n",
        "import os\nos.popen(command)\n",
        "import os\nos.execvp('open', ['open', path])\n",
        "import os\nos.spawnl(os.P_NOWAIT, launcher, path)\n",
        "import asyncio\nasyncio.create_subprocess_shell(command)\n",
        "SCRIPT = \"Start-Process -FilePath '{path}'\"\n",
        "SCRIPT = \"Invoke-Item '{path}'\"\n",
        # Launch helpers, and every one of the above under another name.
        "import click\nclick.launch(path)\n",
        "import click\nclick.launch(path, locate=True)\n",
        "from click import launch as show\nshow(path)\n",
        "import click.termui as terminal\nterminal.launch(path)\n",
        "import os as system_api\nsystem_api.system('open ' + path)\n",
        "import os as x\nx.startfile(path)\n",
        "from os import system as sh\nsh(command)\n",
        "import webbrowser as wb\nwb.open_new_tab(url)\n",
        "import subprocess as sp\nsp.getoutput(command)\n",
        # A program named by its path, whatever directory it is in.
        "from subprocess import run as invoke\ninvoke(['/usr/bin/open', path])\n",
        "import subprocess as sp\nsp.Popen(('/usr/bin/xdg-open', path))\n",
        "import subprocess\n"
        "subprocess.run([r'C:\\Windows\\explorer.exe', path])\n",
        "import subprocess\nsubprocess.run(['START', path])\n",
        "import os\nos.execv('/usr/bin/open', ['open', path])\n",
        "import asyncio\nasyncio.create_subprocess_exec('xdg-open', path)\n",
    ],
)
def test_the_check_would_catch_it(snippet):
    # The scan above proves nothing unless it recognises each form.
    assert _launches(snippet), snippet


def test_the_check_leaves_ordinary_code_alone():
    assert _launches(
        '"""Saved files are never opened; os.startfile is not used."""\n'
        "import subprocess\n"
        "subprocess.run(['notify-send', '--', title, body], shell=False)\n"
        "with open(path, 'rb') as handle:\n    data = handle.read()\n"
    ) == []


def test_renaming_on_import_is_not_itself_a_launch():
    # The same names, under other names, doing what Worsaga does with them.
    assert _launches(
        "import os as system_api\n"
        "import subprocess as sp\n"
        "from click import echo as say\n"
        "from subprocess import run as invoke\n"
        "say(system_api.path.join(a, b))\n"
        "sp.run(['/usr/bin/notify-send', '--', title], check=False)\n"
        "invoke(['schtasks', '/Query'])\n"
        "MESSAGES = ('Start the sync now', 'Open the folder')\n"
    ) == []


def test_no_worsaga_module_holds_a_launcher_under_its_own_name():
    # The run below patches the launchers on their own modules. A name a
    # module bound with "from ... import" would still point at the
    # original, so the patch would not see it; nothing may do that.
    import importlib
    import sys

    for path in sorted(SRC.rglob("*.py")):
        importlib.import_module(
            "worsaga." + ".".join(path.relative_to(SRC).with_suffix("").parts)
            if path.stem != "__init__" else "worsaga",
        )
    launchers = {
        id(getattr(module, name))
        for module, names in (
            (subprocess, ("run", "Popen", "call", "check_call", "check_output")),
            (webbrowser, ("open", "open_new", "open_new_tab")),
            (os, ("startfile", "system", "popen")),
        )
        for name in names if hasattr(module, name)
    }
    held = [
        f"{module_name}.{name}"
        for module_name, module in list(sys.modules.items())
        if module_name == "worsaga" or module_name.startswith("worsaga.")
        for name, value in vars(module).items()
        if id(value) in launchers
    ]
    assert held == []


def test_downloading_starts_nothing(tmp_path, monkeypatch, capsys):
    started = []

    def record(name):
        def attempt(*args, **kwargs):
            started.append(name)
            raise OSError("refused by the test")
        return attempt

    for name in ("run", "Popen", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, record(f"subprocess.{name}"))
    for name in ("open", "open_new", "open_new_tab"):
        monkeypatch.setattr(webbrowser, name, record(f"webbrowser.{name}"))
    for name in ("startfile", "system", "popen"):
        if hasattr(os, name):
            monkeypatch.setattr(os, name, record(f"os.{name}"))

    main(["--demo", "download", "ECON101", "--week", "3", "--index", "0",
          "--output", str(tmp_path / "cli")])
    with patch.object(mcp_server, "default_downloads_dir", return_value=tmp_path):
        monkeypatch.setenv("WORSAGA_DEMO", "1")
        result = mcp_server.download_material("ECON101", "3", index=0)
    assert "error" not in result, result
    assert "Saved:" in capsys.readouterr().out
    assert started == []
