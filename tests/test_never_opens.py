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
    """Every way *source* could open a file or start a shell, as messages."""
    tree = ast.parse(source, name)
    docstrings = _docstrings(tree)
    problems = []
    for node in ast.walk(tree):
        where = f"{name}:{getattr(node, 'lineno', '?')}"
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in ("webbrowser", "pty"):
                    problems.append(f"{where} imports {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            module = (node.module or "").split(".")[0]
            if module in ("webbrowser", "pty"):
                problems.append(f"{where} imports from {node.module}")
            if module == "os":
                for alias in node.names:
                    if alias.name in _OS_LAUNCHERS or alias.name.startswith(
                        _OS_LAUNCHER_PREFIXES,
                    ):
                        problems.append(f"{where} imports os.{alias.name}")
        elif isinstance(node, ast.Attribute):
            if node.attr == "startfile" or node.attr == "create_subprocess_shell":
                problems.append(f"{where} uses .{node.attr}")
            elif (
                isinstance(node.value, ast.Name) and node.value.id == "os"
                and (
                    node.attr in _OS_LAUNCHERS
                    or node.attr.startswith(_OS_LAUNCHER_PREFIXES)
                )
            ):
                problems.append(f"{where} uses os.{node.attr}")
        elif isinstance(node, ast.Call):
            for keyword in node.keywords:
                if (
                    keyword.arg == "shell"
                    and not (
                        isinstance(keyword.value, ast.Constant)
                        and keyword.value.value is False
                    )
                ):
                    problems.append(f"{where} passes shell=")
        elif isinstance(node, (ast.List, ast.Tuple)) and node.elts:
            first = node.elts[0]
            if (
                isinstance(first, ast.Constant) and isinstance(first.value, str)
                and first.value.lower() in _LAUNCHERS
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
