"""Which course files an agent may not have saved to disk unasked.

The MCP server can save any file a course offers into the downloads
directory, and it does so because an agent asked, not because the person
did. Most course files are documents. A few are things that run: a
program, a script, a shortcut that launches one, an Office document
carrying macros. Worsaga never opens what it saves, but a file in a
downloads folder gets opened sooner or later, by a person who did not
choose it and may not have looked at what kind of file it is.

So the server refuses those by default. The rule for what is on the list
is one sentence: **a file that runs or installs something when it is
opened on an ordinary desktop**, where "opened" means double-clicked, and
the desktop is one Worsaga itself can be running on.

- *Programs and installers*: native executables, installer packages for
  Windows, macOS, Linux and phones, and Java archives, which start with a
  double-click where Java is installed.
- *Scripts the system runs when opened*: batch files and the Windows
  Script Host family, which includes ``.js`` on Windows; PowerShell;
  macOS ``.command`` files and compiled AppleScript; and Python, because
  a machine that runs Worsaga has Python, and its Windows installer makes
  ``.py`` open by running. A shell script is not on the list: no desktop
  runs a downloaded ``.sh`` on a double-click, it opens in an editor.
- *Shortcuts and launchers*: files whose whole content is "start this",
  with a name and icon of the author's choosing.
- *Office documents that carry macros*: the macro-enabled formats, the
  add-ins, and the execute-only Access databases.
- *Disk images*: they mount when opened and present whatever is inside
  as a drive, which is how installers are delivered and almost never how
  course material is.

Deliberately **not** on the list:

- *Archives* (``.zip``, ``.7z``, ``.tar.gz`` ...). Opening one shows a
  listing and runs nothing, and a zipped folder of data or starter code
  is ordinary course material. What is inside is the reader's to judge
  when they unpack it.
- *The older Office formats* (``.doc``, ``.xls``, ``.ppt``). They can
  carry macros too, but nothing in a name or a declared type says
  whether one does, and they are among the most common course files
  there are. Refusing them all would be refusing lecture notes.
- *HTML, SVG and PDF*, whose scripts run inside a browser's or a
  reader's own sandbox.
- *Source code in general*. It opens in an editor.

A file is judged by its name **and** by the type the server declares for
it, and either is enough. The name is what decides how a desktop treats
the file; a declared type that says "program" for a file named like a
document is a mismatch nobody should be relying on.

This is a default for agents, not a rule for people. ``worsaga
download`` on the command line is the person's own request and saves
what it is asked to (it prints one line of caution for the same kinds).
The MCP default is lifted by setting :data:`RISKY_DOWNLOADS_ENV` to
``allow`` in the server's environment, where the capability profile is
set - somewhere the person controls and a tool call cannot reach.
"""

from __future__ import annotations

import os
import unicodedata

from worsaga.controls import strip_control_sequences
from worsaga.redact import fit_to_leave

__all__ = [
    "ALLOW_VALUE",
    "RISKY_DOWNLOADS_ENV",
    "RISK_KINDS",
    "caution",
    "refusal",
    "risk_kind",
    "risky_downloads_allowed",
]

#: Environment variable that lifts the MCP default. Read when a download
#: is asked for, from the server's own environment.
RISKY_DOWNLOADS_ENV = "WORSAGA_MCP_RISKY_DOWNLOADS"

#: The one value of :data:`RISKY_DOWNLOADS_ENV` that lifts it.
ALLOW_VALUE = "allow"

#: The kinds of file refused, and how each is described to a reader.
RISK_KINDS = {
    "program": "a program or an installer",
    "script": "a script that runs when it is opened",
    "shortcut": "a shortcut that launches something when it is opened",
    "macro": "an Office file that can carry macros",
    "disk_image": "a disk image",
}

_EXTENSIONS = {
    "program": (
        "exe com scr pif cpl gadget msi msp mst msix msixbundle appx "
        "appxbundle appinstaller application appref-ms xbap chm "
        "pkg mpkg deb rpm run appimage snap flatpakref "
        "apk xapk aab ipa jar jnlp xll wll"
    ),
    "script": (
        "bat cmd ps1 psm1 psd1 ps1xml vbs vbe vb js jse mjs wsf wsh wsc sct "
        "hta msc reg command scpt scptd applescript workflow action "
        "py pyw pyz pyzw pyc pyo"
    ),
    "shortcut": (
        "lnk url scf website webloc inetloc desktop library-ms search-ms "
        "settingcontent-ms diagcab diagcfg diagpkg"
    ),
    "macro": (
        "docm dotm xlsm xltm xlam xlsb xla pptm potm ppsm ppam sldm "
        "ade adp mde accde"
    ),
    "disk_image": "iso img dmg vhd vhdx toast",
}

_KIND_BY_EXTENSION = {
    extension: kind
    for kind, extensions in _EXTENSIONS.items()
    for extension in extensions.split()
}

#: Declared types that say "one of the kinds above" and nothing else. A
#: type is listed when it names only formats refused by extension: the
#: spellings in common use, the ones Python's own type tables give those
#: extensions (``mimetypes``, which on Windows reads the registry), and
#: IANA's registrations. One that also covers ordinary files is not
#: listed, however often it comes with a refused one - Python gives
#: ``.xla`` the type of every Excel sheet, ``.ade`` that of any Access
#: database, ``.bat`` plain text and ``.pyz`` a zip - because refusing it
#: would refuse those too, and the name is judged as well.
_KIND_BY_TYPE = {
    "application/x-msdownload": "program",
    "application/x-msdos-program": "program",
    "application/x-dosexec": "program",
    "application/x-ms-dos-executable": "program",
    "application/vnd.microsoft.portable-executable": "program",
    "application/x-executable": "program",
    "application/x-elf": "program",
    "application/x-mach-binary": "program",
    "application/x-msi": "program",
    "application/x-ms-installer": "program",
    "application/x-ms-application": "program",
    "application/vnd.ms-htmlhelp": "program",
    "application/vnd.apple.installer+xml": "program",
    "application/vnd.debian.binary-package": "program",
    "application/x-debian-package": "program",
    "application/x-rpm": "program",
    "application/x-redhat-package-manager": "program",
    "application/vnd.android.package-archive": "program",
    "application/java-archive": "program",
    "application/x-java-archive": "program",
    "application/x-jar": "program",
    "application/x-java-jnlp-file": "program",
    "application/x-ms-xbap": "program",
    "application/x-bat": "script",
    "application/x-msdos-batch": "script",
    "application/x-powershell": "script",
    "application/hta": "script",
    "text/vbscript": "script",
    "application/javascript": "script",
    "application/x-javascript": "script",
    "application/ecmascript": "script",
    "text/javascript": "script",
    "text/ecmascript": "script",
    "text/x-python": "script",
    "text/x-script.python": "script",
    "application/x-python-code": "script",
    "application/x-applescript": "script",
    "text/scriptlet": "script",
    "application/x-ms-shortcut": "shortcut",
    "application/x-mswinurl": "shortcut",
    "application/internet-shortcut": "shortcut",
    "application/x-desktop": "shortcut",
    "application/x-mswebsite": "shortcut",
    "application/windows-library+xml": "shortcut",
    "application/msaccess.exec": "macro",
    "application/x-iso9660-image": "disk_image",
    "application/x-cd-image": "disk_image",
    "application/x-apple-diskimage": "disk_image",
    "application/x-raw-disk-image": "disk_image",
    "application/vnd.efi.iso": "disk_image",
    "application/vnd.efi.img": "disk_image",
}


def _extension(name: object) -> str:
    """Return the extension a desktop would act on for a file called *name*.

    The name is read the way it ends up on disk and on screen rather than
    the way it was sent: characters that hide or reorder text are removed,
    compatibility forms are folded (a full-width full stop is a full stop
    to the file system that matters), and trailing dots and spaces are
    dropped, because Windows drops them and ``notes.exe.`` is an ``.exe``.
    """
    text = unicodedata.normalize("NFKC", strip_control_sequences(str(name or "")))
    text = text.replace("\\", "/").rsplit("/", 1)[-1]
    # An NTFS stream name after a colon is not part of the file's type.
    text = text.split(":", 1)[0].rstrip(". \t\n")
    _stem, dot, extension = text.rpartition(".")
    return extension.lower() if dot else ""


def risk_kind(*names: object, declared_type: object = "") -> str | None:
    """Return which kind of refused file this is, or ``None`` if it is not.

    *names* are every spelling the file is known by - the name the server
    sent and the name it will be saved under - and *declared_type* is the
    server's MIME type for it. Any one of them is enough.
    """
    for name in names:
        kind = _KIND_BY_EXTENSION.get(_extension(name))
        if kind:
            return kind
    declared = strip_control_sequences(str(declared_type or ""))
    declared = declared.split(";", 1)[0].strip().lower()
    if "macroenabled" in declared:
        return "macro"
    return _KIND_BY_TYPE.get(declared)


def risky_downloads_allowed(environ: dict[str, str] | None = None) -> bool:
    """Whether the person running the server lifted the default."""
    source = os.environ if environ is None else environ
    return source.get(RISKY_DOWNLOADS_ENV, "").strip().lower() == ALLOW_VALUE


def refusal(
    *names: object,
    declared_type: object = "",
    action: str = "saved",
    environ: dict[str, str] | None = None,
) -> dict[str, str] | None:
    """Return the structured error for a file the server will not handle.

    ``None`` when the file is not of a refused kind, or when the default
    has been lifted. Otherwise a result an agent can branch on:
    ``error_code`` is ``download_refused``, ``reason`` is the kind (a key
    of :data:`RISK_KINDS`), and the message says what would lift the
    refusal and that doing so is the person's decision.
    """
    kind = risk_kind(*names, declared_type=declared_type)
    if kind is None or risky_downloads_allowed(environ):
        return None
    shown = fit_to_leave(str(names[0] if names else "")) or "This file"
    return {
        "error": (
            f"{shown} is {RISK_KINDS[kind]}, so it was not {action}. Worsaga "
            "does not do that for an agent by default: such a file acts "
            "when somebody opens it. The person running this server can "
            f"permit it by setting {RISKY_DOWNLOADS_ENV}={ALLOW_VALUE} in "
            "the server's environment, or fetch the file themselves with "
            "`worsaga download`. Neither is something a tool call can do."
        ),
        "error_code": "download_refused",
        "reason": kind,
    }


def caution(*names: object, declared_type: object = "") -> str | None:
    """Return the line ``worsaga download`` prints for a refused kind.

    ``None`` for any other file. The command line saves such a file
    anyway, because there the request is the person's own, but a file
    picked by ``--index`` or ``--match`` is not always one somebody looked
    at closely, so the command says once what kind of file it saved.
    """
    kind = risk_kind(*names, declared_type=declared_type)
    if kind is None:
        return None
    shown = fit_to_leave(str(names[0] if names else "")) or "This file"
    return (
        f"Caution: {shown} is {RISK_KINDS[kind]}. Worsaga never opens what "
        "it saves; check what it is before you open it."
    )
