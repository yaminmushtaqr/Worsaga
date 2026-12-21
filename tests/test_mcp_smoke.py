"""The release smoke check, run against servers that serve and ones that do not.

``scripts/mcp_smoke.py`` is what CI and the publishing workflow ask of the
built wheel before it goes out. Its over-the-wire half starts a server the
way a host does and holds it to what a host needs; here that half is
pointed at the source tree's server, which has to pass, and at servers
broken in the ways an artifact can be, each of which has to fail it.

Every server started here is started by the check itself, with the
environment it builds: demo mode, and every store in the test's own
temporary directory.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "mcp_smoke.py"
SRC = ROOT / "src"

# scripts/ is not part of the sdist, and the suite has to stay runnable
# from an unpacked one.
pytestmark = pytest.mark.skipif(
    not SCRIPT.is_file(),
    reason="the smoke script is not present (scripts/ does not ship in the sdist)",
)


@pytest.fixture(scope="module")
def smoke():
    pytest.importorskip("mcp")
    spec = importlib.util.spec_from_file_location("mcp_smoke", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def expected():
    """What the source tree's server should answer, worked out in this process."""
    pytest.importorskip("mcp")
    import worsaga
    from worsaga import mcp_server
    from worsaga.demo import DemoMoodleClient
    from worsaga.models import course_record

    gated = {name for names in mcp_server.MCP_CAPABILITIES.values() for name in names}
    return {
        "version": worsaga.__version__,
        "tools": sorted(name for name in mcp_server.ALL_TOOLS if name not in gated),
        "courses": [course_record(course) for course in DemoMoodleClient().get_courses()],
    }


def _server(before: str = "") -> list[str]:
    """The source tree's server, started as its entry point starts it.

    *before* runs first, in the server's own process: that is where each
    broken server below is broken.
    """
    return [
        sys.executable, "-c",
        f"import sys\nsys.path.insert(0, {str(SRC)!r})\n{before}\n"
        "from worsaga.mcp_server import main\nmain()\n",
    ]


def _check(smoke, expected, tmp_path, command, **overrides):
    stores = tmp_path / "stores"
    stores.mkdir(exist_ok=True)
    with open(tmp_path / "server-stderr.txt", "w", encoding="utf-8") as errlog:
        smoke.check_over_stdio(
            command, stores, errlog=errlog, **{**expected, **overrides},
        )


def test_a_server_that_serves_passes(smoke, expected, tmp_path, capsys):
    _check(smoke, expected, tmp_path, _server())

    said = capsys.readouterr().out
    assert f"initialize as worsaga {expected['version']}" in said
    assert f"returned {len(expected['courses'])} demo courses" in said


@pytest.mark.parametrize(
    ("before", "complaint"),
    [
        pytest.param(
            "raise SystemExit(3)", "did not serve over stdio", id="it-exits-before-serving",
        ),
        pytest.param(
            "print('starting', flush=True)", "what is not protocol", id="it-writes-to-stdout",
        ),
        pytest.param(
            "import os\nos.environ['WORSAGA_MCP_CAPABILITIES'] = 'index'",
            "not the declared default profile",
            id="it-lists-another-profile",
        ),
        pytest.param(
            "import worsaga\nworsaga.__version__ = '0.0.0'",
            "the server that answered is another installation",
            id="it-is-another-version",
        ),
        pytest.param(
            "from worsaga.demo import DemoMoodleClient\n"
            "def _broken(self):\n    raise RuntimeError('no courses')\n"
            "DemoMoodleClient.get_courses = _broken",
            "answered over stdio with an error",
            id="its-tool-fails",
        ),
    ],
)
def test_a_server_that_does_not_serve_fails(
    smoke, expected, tmp_path, capsys, before, complaint,
):
    with pytest.raises(SystemExit) as stopped:
        _check(smoke, expected, tmp_path, _server(before))

    assert stopped.value.code == 1
    assert complaint in capsys.readouterr().err


def test_a_server_that_never_answers_fails_in_time(smoke, expected, tmp_path, capsys):
    """A server that hangs costs a bounded wait, not the platform's limit of hours."""
    with pytest.raises(SystemExit):
        _check(
            smoke, expected, tmp_path,
            [sys.executable, "-c", "import time\ntime.sleep(600)"],
            timeout=3,
        )

    assert "did not answer within 3 seconds" in capsys.readouterr().err


def test_the_server_gets_demo_mode_its_own_stores_and_nothing_else(
    smoke, expected, tmp_path, monkeypatch,
):
    """What reaches the server, read from inside it.

    This process's own settings are made to point elsewhere first. None of
    them may reach the server: a PYTHONPATH could put a checkout where the
    installed package should be, a capability setting would change the
    profile under test, and a store location would be somebody's real one.
    """
    elsewhere = tmp_path / "elsewhere"
    monkeypatch.setenv("PYTHONPATH", str(SRC))
    monkeypatch.setenv("WORSAGA_MCP_CAPABILITIES", "index")
    monkeypatch.setenv("WORSAGA_DEMO", "0")
    for name in smoke.STORES:
        monkeypatch.setenv(name, str(elsewhere / name))
    seen = tmp_path / "seen.json"
    record = (
        "import json, os\n"
        f"json.dump({{'cwd': os.getcwd(), 'environ': dict(os.environ)}}, "
        f"open({str(seen)!r}, 'w'))\n"
    )

    with pytest.raises(SystemExit):
        _check(smoke, expected, tmp_path, [sys.executable, "-c", record])

    found = json.loads(seen.read_text())
    stores = (tmp_path / "stores").resolve()
    environ = found["environ"]
    assert Path(found["cwd"]).resolve() == stores
    assert environ["WORSAGA_DEMO"] == "1"
    assert "PYTHONPATH" not in environ
    assert "WORSAGA_MCP_CAPABILITIES" not in environ
    for name in smoke.STORES:
        assert Path(environ[name]).resolve().parent == stores, name


def test_this_process_is_put_in_demo_mode_with_its_stores_in_the_folder(
    smoke, tmp_path,
):
    """Replaced, not defaulted: an inherited value is the user's own."""
    environ = {
        "WORSAGA_DEMO": "0",
        "WORSAGA_MCP_CAPABILITIES": "index",
        **{name: str(tmp_path / "real" / name) for name in smoke.STORES},
    }

    smoke.isolate(tmp_path / "stores", environ)

    assert environ["WORSAGA_DEMO"] == "1"
    assert "WORSAGA_MCP_CAPABILITIES" not in environ
    for name in smoke.STORES:
        assert Path(environ[name]).parent == tmp_path / "stores", name


def test_every_store_the_package_lets_a_variable_move_is_moved(smoke):
    """A store added later, with a variable of its own, is not left behind.

    The package's own source is read for each ``WORSAGA_..._PATH`` or
    ``..._DIR`` variable it consults.
    """
    named = {
        found
        for path in (SRC / "worsaga").rglob("*.py")
        for found in re.findall(
            r"""["'](WORSAGA_[A-Z_]+_(?:PATH|DIR))["']""",
            path.read_text(encoding="utf-8"),
        )
    }

    assert named
    assert named == set(smoke.STORES)


def test_the_server_started_is_the_one_this_environment_installed(
    smoke, tmp_path, monkeypatch, capsys,
):
    """Not one on PATH, nor one in the working directory.

    Somebody running this by hand can have another installation's
    worsaga-mcp on PATH, and on Windows a program in the working directory
    is found before PATH; either would answer for a wheel whose own entry
    point was never installed.
    """
    name = "worsaga-mcp.exe" if os.name == "nt" else "worsaga-mcp"
    scripts, decoys = tmp_path / "scripts", tmp_path / "decoys"
    scripts.mkdir()
    decoys.mkdir()
    (decoys / name).write_text("")
    monkeypatch.chdir(decoys)
    monkeypatch.setenv("PATH", str(decoys) + os.pathsep + os.environ.get("PATH", ""))
    real = smoke.sysconfig.get_path

    def get_path(key, *rest, **named):
        return str(scripts) if key == "scripts" else real(key, *rest, **named)

    monkeypatch.setattr(smoke.sysconfig, "get_path", get_path)

    with pytest.raises(SystemExit):
        smoke.installed_server()
    assert "is not in this environment's scripts directory" in capsys.readouterr().err

    (scripts / name).write_text("")
    assert smoke.installed_server() == scripts / name
