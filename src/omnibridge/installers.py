"""Put each app's bridge where the app loads it from, and register it so the app
loads it with no manual step. Windows paths; every function only touches folders
that belong to the bridge (plus one marked block in Maya's userSetup.py, one line in
a QGIS profile's settings and pyRevit's own registration commands).

Every step is idempotent: running `omnibridge install <app>` twice changes nothing
the second time, and each step prints what it did."""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
from importlib import resources
from pathlib import Path

from . import adapters


class InstallError(RuntimeError):
    pass


def _source(*parts: str) -> Path:
    return Path(str(resources.files("omnibridge").joinpath("bridges", *parts)))


CORE = ("_core", "omnibridge_core.py")
MAYA_BEGIN = "# >>> OmniBridge >>>"
MAYA_END = "# <<< OmniBridge <<<"
MAYA_BLOCK = (f"{MAYA_BEGIN}\nimport maya.utils\n"
              "maya.utils.executeDeferred(\"import omnibridge_maya; omnibridge_maya.start()\")\n"
              f"{MAYA_END}\n")


def _appdata() -> Path:
    return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")


def _localappdata() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")


def _documents() -> Path:
    if os.name == "nt":
        try:
            import ctypes

            buffer = ctypes.create_unicode_buffer(260)
            if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buffer) == 0:
                return Path(buffer.value)
        except Exception:
            pass
    return Path.home() / "Documents"


def _copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)


def _stable(app: str) -> Path:
    """A fixed folder under ~/.omnibridge for bridges that are loaded by path."""
    folder = adapters.home() / "bridges" / app
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _folders(pattern: str) -> list[Path]:
    return [Path(p) for p in sorted(glob.glob(pattern)) if os.path.isdir(p)]


def _need(found: list, what: str) -> None:
    if not found:
        raise InstallError(f"{what} was not found on this PC (start the app once, then retry).")


# ------------------------------------------------------------ helper commands
def _run(cmd: list, timeout: float = 600) -> subprocess.CompletedProcess:
    """Run a program and capture its output. Never raises: a missing program, a
    timeout or a failure all come back as a non-zero return code."""
    args = [str(part) for part in cmd]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        return subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, creationflags=flags)
    except (OSError, subprocess.SubprocessError) as error:
        return subprocess.CompletedProcess(args, 1, "", str(error))


def _program_files() -> list[Path]:
    seen, out = set(), []
    for name in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
        value = os.environ.get(name)
        if value and value.lower() not in seen:
            seen.add(value.lower())
            out.append(Path(value))
    return out or [Path("C:/Program Files")]


def _tail(proc: subprocess.CompletedProcess) -> str:
    text = (proc.stderr or proc.stdout or "").strip().splitlines()
    return text[-1] if text else f"exit code {proc.returncode}"


def _marker(text: str, name: str) -> str | None:
    """Value printed by one of our probe scripts as NAME=value."""
    for line in (text or "").splitlines():
        if line.startswith(name + "="):
            return line[len(name) + 1:].strip()
    return None


# -------------------------------------------------------------------- Blender
BLENDER_PROBE = ("import bpy; print('OMNIBRIDGE_ADDONS=' + "
                 "bpy.utils.user_resource('SCRIPTS', path='addons', create=True))")
BLENDER_ENABLE = ("import addon_utils, bpy; "
                  "addon_utils.enable('omnibridge', default_set=True, persistent=True); "
                  "bpy.ops.wm.save_userpref(); "
                  "print('OMNIBRIDGE_ENABLED=' + str(addon_utils.check('omnibridge')[1]))")
BLENDER_DISABLE = ("import addon_utils, bpy; "
                   "addon_utils.disable('omnibridge', default_set=True); "
                   "bpy.ops.wm.save_userpref(); print('OMNIBRIDGE_DISABLED=True')")


def _blender_exes() -> list[Path]:
    """blender.exe from OMNIBRIDGE_BLENDER, PATH, Program Files and Steam."""
    candidates = []
    if os.environ.get("OMNIBRIDGE_BLENDER"):
        candidates.append(Path(os.environ["OMNIBRIDGE_BLENDER"]))
    on_path = shutil.which("blender")
    if on_path:
        candidates.append(Path(on_path))
    for base in _program_files():
        candidates += [Path(p) for p in sorted(
            glob.glob(str(base / "Blender Foundation" / "Blender*" / "blender.exe")))]
        candidates.append(base / "Steam" / "steamapps" / "common" / "Blender" / "blender.exe")
    out, seen = [], set()
    for exe in candidates:
        key = os.path.normcase(os.path.abspath(exe))
        if key not in seen and exe.is_file():
            seen.add(key)
            out.append(exe)
    return out


def _blender() -> list[str]:
    out: list[str] = []
    exes = _blender_exes()
    targets: dict[str, Path] = {}
    # Every settings folder that exists, plus the one each Blender would create
    # on its first start (asked from Blender itself, so new versions just work).
    for root in _folders(str(_appdata() / "Blender Foundation" / "Blender" / "*")):
        addons = root / "scripts" / "addons"
        targets[os.path.normcase(str(addons))] = addons
    for exe in exes:
        proc = _run([exe, "--background", "--factory-startup", "--python-expr", BLENDER_PROBE],
                    timeout=180)
        addons = _marker(proc.stdout, "OMNIBRIDGE_ADDONS")
        if addons:
            targets[os.path.normcase(addons)] = Path(addons)
        else:
            out.append(f"[blender] could not ask {exe} for its add-on folder: {_tail(proc)}")
    if not targets:
        raise InstallError("Blender was not found on this PC. Install it, or set "
                           "OMNIBRIDGE_BLENDER to the full path of blender.exe, then retry.")
    for addons in targets.values():
        target = addons / "omnibridge"
        _copy(_source("blender", "__init__.py"), target / "__init__.py")
        _copy(_source(*CORE), target / "omnibridge_core.py")
        out.append(f"[blender] add-on files in {target}")
    if not exes:
        out.append("[blender] blender.exe was not found, so the add-on could not be switched on "
                   "for you: Edit > Preferences > Add-ons > search 'OmniBridge' > tick "
                   "(or set OMNIBRIDGE_BLENDER and run this again).")
        return out
    for exe in exes:
        proc = _run([exe, "--background", "--python-expr", BLENDER_ENABLE], timeout=180)
        if _marker(proc.stdout, "OMNIBRIDGE_ENABLED") == "True":
            out.append(f"[blender] add-on enabled and saved in the preferences of {exe}")
        else:
            out.append(f"[blender] could not enable the add-on with {exe}: {_tail(proc)}")
    out.append("[blender] restart Blender if it is open.")
    return out


def _blender_disable() -> list[str]:
    out = []
    for exe in _blender_exes():
        proc = _run([exe, "--background", "--python-expr", BLENDER_DISABLE], timeout=180)
        if _marker(proc.stdout, "OMNIBRIDGE_DISABLED") == "True":
            out.append(f"[blender] add-on disabled in the preferences of {exe}")
    return out


def _rhino() -> list[str]:
    folder = _stable("rhino")
    _copy(_source("rhino", "omnibridge_rhino.py"), folder / "omnibridge_rhino.py")
    _copy(_source(*CORE), folder / "omnibridge_core.py")
    script = folder / "omnibridge_rhino.py"
    return [
        f"[rhino] installed in {folder}",
        "[rhino] in Rhino: Tools > Options > General > 'Run these commands every time Rhino "
        "starts', paste this line, then restart Rhino:",
        f'        _-RunPythonScript "{script}"',
    ]


def _max() -> list[str]:
    folder = _stable("3dsmax")
    _copy(_source("max", "omnibridge_max.py"), folder / "omnibridge_max.py")
    _copy(_source(*CORE), folder / "omnibridge_core.py")
    roots = _folders(str(_localappdata() / "Autodesk" / "3dsMax" / "*" / "ENU"))
    _need(roots, "A 3ds Max user folder")
    out = []
    for root in roots:
        stub = root / "scripts" / "startup" / "omnibridge_startup.ms"
        stub.parent.mkdir(parents=True, exist_ok=True)
        stub.write_text(f'python.ExecuteFile @"{folder / "omnibridge_max.py"}"\n', "utf-8")
        out.append(f"[3dsmax] startup script written to {stub}")
    out.append("[3dsmax] restart 3ds Max.")
    return out


def _sketchup() -> list[str]:
    roots = _folders(str(_appdata() / "SketchUp" / "SketchUp 20*" / "SketchUp"))
    _need(roots, "A SketchUp settings folder")
    out = []
    for root in roots:
        target = root / "Plugins" / "omnibridge.rb"
        _copy(_source("sketchup", "omnibridge.rb"), target)
        out.append(f"[sketchup] installed {target}")
    out.append("[sketchup] restart SketchUp.")
    return out


def _freecad() -> list[str]:
    base = _appdata() / "FreeCAD"
    if not base.is_dir():
        raise InstallError("A FreeCAD settings folder was not found (start FreeCAD once).")
    roots = [base] + _folders(str(base / "v*"))
    out = []
    for root in roots:
        target = root / "Mod" / "OmniBridge"
        for name in ("InitGui.py", "omnibridge_freecad.py"):
            _copy(_source("freecad", "OmniBridge", name), target / name)
        _copy(_source(*CORE), target / "omnibridge_core.py")
        out.append(f"[freecad] installed in {target}")
    out.append("[freecad] restart FreeCAD.")
    return out


def _maya() -> list[str]:
    scripts = _documents() / "maya" / "scripts"
    if not (scripts.parent).is_dir():
        raise InstallError("Documents/maya was not found (start Maya once).")
    _copy(_source("maya", "omnibridge_maya.py"), scripts / "omnibridge_maya.py")
    _copy(_source(*CORE), scripts / "omnibridge_core.py")
    setup = scripts / "userSetup.py"
    text = setup.read_text("utf-8") if setup.exists() else ""
    if MAYA_BEGIN not in text:
        setup.write_text(text + ("\n" if text and not text.endswith("\n") else "") + MAYA_BLOCK,
                         "utf-8")
    return [f"[maya] installed in {scripts} and added a marked block to userSetup.py",
            "[maya] restart Maya."]


def _fusion() -> list[str]:
    roots = [p for p in (_appdata() / "Autodesk" / "Autodesk Fusion 360" / "API",
                         _appdata() / "Autodesk" / "Autodesk Fusion" / "API") if p.is_dir()]
    _need(roots, "The Fusion API folder")
    out = []
    for root in roots:
        target = root / "AddIns" / "OmniBridge"
        for name in ("OmniBridge.py", "OmniBridge.manifest"):
            _copy(_source("fusion", "OmniBridge", name), target / name)
        _copy(_source(*CORE), target / "omnibridge_core.py")
        out.append(f"[fusion] installed in {target}")
    out.append("[fusion] restart Fusion: the add-in is marked to run on startup (if it does "
               "not, Utilities > Add-Ins > OmniBridge > Run once).")
    return out


def _c4d() -> list[str]:
    roots = _folders(str(_appdata() / "Maxon" / "*"))
    roots = [r for r in roots if "cinema 4d" in r.name.lower()]
    _need(roots, "A Cinema 4D preferences folder")
    out = []
    for root in roots:
        target = root / "plugins" / "omnibridge"
        _copy(_source("c4d", "omnibridge", "omnibridge.pyp"), target / "omnibridge.pyp")
        _copy(_source(*CORE), target / "omnibridge_core.py")
        out.append(f"[c4d] installed in {target}")
    out.append("[c4d] restart Cinema 4D.")
    return out


def _houdini() -> list[str]:
    folder = _stable("houdini")
    python = folder / "scripts" / "python"
    for name in ("omnibridge_houdini.py", "uiready.py"):
        _copy(_source("houdini", "scripts", "python", name), python / name)
    _copy(_source(*CORE), python / "omnibridge_core.py")
    roots = _folders(str(_documents() / "houdini*"))
    _need(roots, "A Houdini preferences folder (Documents/houdiniX.Y)")
    out = []
    for root in roots:
        package = root / "packages" / "omnibridge.json"
        package.parent.mkdir(parents=True, exist_ok=True)
        package.write_text(json.dumps({"hpath": folder.as_posix()}, indent=2), "utf-8")
        out.append(f"[houdini] package written to {package}")
    out.append("[houdini] restart Houdini.")
    return out


def _qgis() -> list[str]:
    roots = (_folders(str(_appdata() / "QGIS" / "QGIS3" / "profiles" / "*"))
             + _folders(str(_appdata() / "QGIS" / "QGIS4" / "profiles" / "*")))
    _need(roots, "A QGIS profile folder")
    out = []
    for root in roots:
        target = root / "python" / "plugins" / "omnibridge"
        for name in ("__init__.py", "metadata.txt"):
            _copy(_source("qgis", "omnibridge", name), target / name)
        _copy(_source(*CORE), target / "omnibridge_core.py")
        out.append(f"[qgis] installed in {target}")
        ini = _qgis_ini(root)
        if _ini_set(ini, "PythonPlugins", "omnibridge", "true"):
            out.append(f"[qgis] plugin enabled in {ini}")
        else:
            out.append(f"[qgis] plugin already enabled in {ini}")
    out.append("[qgis] restart QGIS if it is open (close it first: QGIS rewrites its settings "
               "when it quits).")
    return out


def _qgis_ini(profile: Path) -> Path:
    """The settings file of a QGIS profile: QGIS/QGIS3.ini (or QGIS4.ini)."""
    found = sorted((profile / "QGIS").glob("QGIS*.ini"))
    if found:
        return found[0]
    return profile / "QGIS" / f"{profile.parent.parent.name}.ini"


def _ini_set(path: Path, section: str, key: str, value: str) -> bool:
    """Set key=value in [section] of a Qt-style ini file, keeping every other line as it
    is. Returns False when it was already set."""
    lines = path.read_text("utf-8", errors="replace").splitlines() if path.exists() else []
    header = f"[{section}]"
    entry = f"{key}={value}"
    try:
        start = next(i for i, line in enumerate(lines) if line.strip() == header)
    except StopIteration:
        if lines and lines[-1].strip():
            lines.append("")
        lines += [header, entry]
    else:
        end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("[")),
                   len(lines))
        for i in range(start + 1, end):
            if lines[i].split("=", 1)[0].strip() == key:
                if lines[i].strip() == entry:
                    return False
                lines[i] = entry
                break
        else:
            lines.insert(start + 1, entry)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", "utf-8")
    return True


def _ini_remove(path: Path, section: str, key: str) -> bool:
    if not path.exists():
        return False
    lines = path.read_text("utf-8", errors="replace").splitlines()
    inside, kept, removed = False, [], False
    for line in lines:
        if line.startswith("["):
            inside = line.strip() == f"[{section}]"
        elif inside and line.split("=", 1)[0].strip() == key:
            removed = True
            continue
        kept.append(line)
    if removed:
        path.write_text("\n".join(kept) + "\n", "utf-8")
    return removed


# --------------------------------------------------------------- Revit (pyRevit)
PYREVIT_WINGET = ["winget", "install", "--id", "pyRevit.pyRevit", "-e",
                  "--accept-source-agreements", "--accept-package-agreements",
                  "--disable-interactivity"]
PYREVIT_RELEASES = "https://api.github.com/repos/pyrevitlabs/pyRevit/releases/latest"


def _pyrevit_exe() -> Path | None:
    on_path = shutil.which("pyrevit")
    if on_path:
        return Path(on_path)
    candidates = [base / "pyRevit-Master" / "bin" / "pyrevit.exe"
                  for base in (*_program_files(), _appdata())]
    candidates += [base / "pyRevit CLI" / "pyrevit.exe" for base in _program_files()]
    return next((exe for exe in candidates if exe.is_file()), None)


def _pyrevit_from_github(out: list[str]) -> None:
    """Fallback when winget is missing or failed: the signed per-user installer from
    the latest pyRevit release, checked for a valid Authenticode signature first."""
    try:
        request = urllib.request.Request(PYREVIT_RELEASES,
                                         headers={"User-Agent": "omnibridge-installer"})
        with urllib.request.urlopen(request, timeout=60) as reply:
            release = json.load(reply)
    except Exception as error:  # network, proxy, rate limit
        out.append(f"[revit] could not read the latest pyRevit release: {error}")
        return
    assets = [a for a in release.get("assets", [])
              if re.fullmatch(r"pyRevit_[\d.+]+_signed\.exe", a.get("name", ""))]
    if not assets:
        out.append("[revit] the latest pyRevit release has no signed installer to download")
        return
    asset = assets[0]
    folder = Path(tempfile.mkdtemp(prefix="omnibridge-pyrevit-"))
    setup = folder / asset["name"]
    try:
        out.append(f"[revit] downloading {asset['name']} from github.com/pyrevitlabs/pyRevit")
        urllib.request.urlretrieve(asset["browser_download_url"], setup)
        check = _run(["powershell", "-NoProfile", "-Command",
                      f"(Get-AuthenticodeSignature -LiteralPath '{setup}').Status"], timeout=60)
        if check.stdout.strip() != "Valid":
            out.append(f"[revit] the downloaded installer's signature is not valid "
                       f"({check.stdout.strip() or _tail(check)}); not running it")
            return
        proc = _run([setup, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-"],
                    timeout=900)
        if proc.returncode == 0:
            out.append(f"[revit] installed pyRevit {release.get('tag_name', '')}".rstrip())
        else:
            out.append(f"[revit] the pyRevit installer failed: {_tail(proc)}")
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _ensure_pyrevit(out: list[str]) -> Path:
    exe = _pyrevit_exe()
    if exe:
        out.append(f"[revit] pyRevit found: {exe}")
        return exe
    out.append("[revit] pyRevit is not installed: installing it (this takes a minute)")
    if shutil.which("winget"):
        proc = _run(PYREVIT_WINGET, timeout=900)
        if proc.returncode == 0:
            out.append("[revit] installed pyRevit with winget")
        else:
            out.append(f"[revit] winget could not install pyRevit: {_tail(proc)}")
    exe = _pyrevit_exe()
    if not exe:
        _pyrevit_from_github(out)
        exe = _pyrevit_exe()
    if not exe:
        raise InstallError("pyRevit could not be installed automatically. Install it from "
                           "https://github.com/pyrevitlabs/pyRevit/releases, then run "
                           "`omnibridge install revit` again.")
    out.append(f"[revit] pyRevit found: {exe}")
    return exe


def _years(text: str, pattern: str) -> set[str]:
    return set(re.findall(pattern, text or "", flags=re.MULTILINE))


def _same_path(a: str, b: Path) -> bool:
    return os.path.normcase(os.path.normpath(a.strip().strip('"'))) == \
        os.path.normcase(os.path.normpath(str(b)))


def _revit() -> list[str]:
    folder = adapters.home() / "pyrevit"
    extension = folder / "OmniBridge.extension"
    _copy(_source("revit", "OmniBridge.extension", "startup.py"), extension / "startup.py")
    _copy(_source(*CORE), extension / "lib" / "omnibridge_core.py")
    out = [f"[revit] pyRevit extension written to {extension}"]
    exe = _ensure_pyrevit(out)

    # 1. pyRevit loads into every installed Revit version.
    installed = _years(_run([exe, "revits", "--installed"], timeout=120).stdout,
                       r"^\s*(\d{4})\b")
    attached = _years(_run([exe, "attached"], timeout=120).stdout, r'Product:\s*"(\d{4})')
    if not installed:
        out.append("[revit] no installed Revit was found by pyRevit; pyRevit will attach to it "
                   "once Revit is installed (run this command again then)")
    elif installed <= attached:
        out.append(f"[revit] pyRevit already attached to Revit {', '.join(sorted(attached))}")
    else:
        proc = _run([exe, "attach", "master", "default", "--installed"], timeout=300)
        if proc.returncode == 0:
            out.append(f"[revit] pyRevit attached to Revit "
                       f"{', '.join(sorted(installed - attached))}")
        else:
            out.append(f"[revit] pyRevit could not attach to Revit "
                       f"{', '.join(sorted(installed - attached))}: {_tail(proc)}")

    # 2. pyRevit knows where the OmniBridge extension is.
    paths = _run([exe, "extensions", "paths"], timeout=120).stdout or ""
    if any(_same_path(line, folder) for line in paths.splitlines()):
        out.append(f"[revit] extension folder already registered with pyRevit: {folder}")
    else:
        proc = _run([exe, "extensions", "paths", "add", folder], timeout=120)
        if proc.returncode != 0:
            raise InstallError(f"pyRevit could not register {folder}: {_tail(proc)}")
        out.append(f"[revit] extension folder registered with pyRevit: {folder}")

    # 3. The Routes server, which the extension's endpoints run on, is on.
    status = _run([exe, "configs", "routes"], timeout=120).stdout or ""
    if "enabled" in status.lower() and "disabled" not in status.lower():
        out.append("[revit] pyRevit Routes server already enabled")
    else:
        proc = _run([exe, "configs", "routes", "enable"], timeout=120)
        if proc.returncode != 0:
            raise InstallError(f"pyRevit could not enable Routes: {_tail(proc)}")
        out.append("[revit] pyRevit Routes server enabled")
    out.append("[revit] restart Revit if it is open (or pyRevit tab > Reload).")
    return out


def _revit_unregister() -> list[str]:
    folder = adapters.home() / "pyrevit"
    exe = _pyrevit_exe()
    if not exe:
        return []
    paths = _run([exe, "extensions", "paths"], timeout=120).stdout or ""
    if not any(_same_path(line, folder) for line in paths.splitlines()):
        return []
    proc = _run([exe, "extensions", "paths", "forget", folder], timeout=120)
    if proc.returncode == 0:
        return [f"[revit] extension folder forgotten by pyRevit: {folder} "
                "(pyRevit itself stays installed)"]
    return [f"[revit] pyRevit could not forget {folder}: {_tail(proc)}"]


_INSTALLERS = {
    "blender": _blender, "rhino": _rhino, "3dsmax": _max, "sketchup": _sketchup,
    "freecad": _freecad, "maya": _maya, "fusion": _fusion, "c4d": _c4d,
    "houdini": _houdini, "qgis": _qgis, "revit": _revit,
}

# Paths (globs) removed by uninstall. Only ever our own files and folders.
_REMOVE = {
    "blender": [("APPDATA", "Blender Foundation/Blender/*/scripts/addons/omnibridge")],
    "rhino": [("HOME", "bridges/rhino")],
    "3dsmax": [("HOME", "bridges/3dsmax"),
               ("LOCALAPPDATA", "Autodesk/3dsMax/*/ENU/scripts/startup/omnibridge_startup.ms")],
    "sketchup": [("APPDATA", "SketchUp/SketchUp 20*/SketchUp/Plugins/omnibridge.rb")],
    "freecad": [("APPDATA", "FreeCAD/Mod/OmniBridge"), ("APPDATA", "FreeCAD/v*/Mod/OmniBridge")],
    "maya": [("DOCUMENTS", "maya/scripts/omnibridge_maya.py"),
             ("DOCUMENTS", "maya/scripts/omnibridge_core.py")],
    "fusion": [("APPDATA", "Autodesk/Autodesk Fusion*/API/AddIns/OmniBridge")],
    "c4d": [("APPDATA", "Maxon/*/plugins/omnibridge")],
    "houdini": [("HOME", "bridges/houdini"), ("DOCUMENTS", "houdini*/packages/omnibridge.json")],
    "qgis": [("APPDATA", "QGIS/QGIS*/profiles/*/python/plugins/omnibridge")],
    "revit": [("HOME", "pyrevit/OmniBridge.extension")],
}


def installable() -> list[str]:
    return list(_INSTALLERS)


def install(app_id: str) -> list[str]:
    from .registry import find

    try:
        app = find(app_id)
    except KeyError as error:
        raise InstallError(str(error.args[0])) from None
    if app.id not in _INSTALLERS:
        return [f"[{app.id}] nothing to install: {app.setup}"]
    adapters.token()  # make sure the shared secret exists before any app starts
    return _INSTALLERS[app.id]()


def uninstall(app_id: str) -> list[str]:
    from .registry import find

    try:
        app = find(app_id)
    except KeyError as error:
        raise InstallError(str(error.args[0])) from None
    roots = {"APPDATA": _appdata(), "LOCALAPPDATA": _localappdata(),
             "DOCUMENTS": _documents(), "HOME": adapters.home()}
    out = []
    # Unregister first, while the files are still there.
    if app.id == "blender" and glob.glob(str(_appdata() / "Blender Foundation" / "Blender" / "*"
                                              / "scripts" / "addons" / "omnibridge")):
        out += _blender_disable()
    if app.id == "revit":
        out += _revit_unregister()
    if app.id == "qgis":
        for profile in (_folders(str(_appdata() / "QGIS" / "QGIS*" / "profiles" / "*"))):
            ini = _qgis_ini(profile)
            if _ini_remove(ini, "PythonPlugins", "omnibridge"):
                out.append(f"[qgis] plugin entry removed from {ini}")
    for root, pattern in _REMOVE.get(app.id, []):
        for path in glob.glob(str(roots[root] / pattern)):
            if os.path.isdir(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                os.remove(path)
            out.append(f"[{app.id}] removed {path}")
    if app.id == "maya":
        setup = _documents() / "maya" / "scripts" / "userSetup.py"
        if setup.exists():
            text = setup.read_text("utf-8")
            if MAYA_BEGIN in text and MAYA_END in text:
                start = text.index(MAYA_BEGIN)
                end = text.index(MAYA_END) + len(MAYA_END)
                setup.write_text(text[:start] + text[end:].lstrip("\n"), "utf-8")
                out.append("[maya] removed the OmniBridge block from userSetup.py")
    return out or [f"[{app.id}] nothing was installed"]
