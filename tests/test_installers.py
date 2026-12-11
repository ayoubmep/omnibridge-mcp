"""`omnibridge install` / `uninstall` with every outside program faked: no app,
pyRevit, winget or network is touched. Folders live in pytest's tmp_path."""
import subprocess
from pathlib import Path

import pytest

from omnibridge import installers


def _done(cmd, code=0, out="", err=""):
    return subprocess.CompletedProcess([str(c) for c in cmd], code, out, err)


@pytest.fixture
def pc(tmp_path, monkeypatch):
    """A fake Windows profile: APPDATA, Program Files and ~/.omnibridge under tmp_path."""
    appdata = tmp_path / "AppData" / "Roaming"
    program_files = tmp_path / "Program Files"
    home = tmp_path / "home" / ".omnibridge"
    for folder in (appdata, program_files, home):
        folder.mkdir(parents=True)
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "AppData" / "Local"))
    monkeypatch.delenv("OMNIBRIDGE_BLENDER", raising=False)
    monkeypatch.setattr(installers, "_program_files", lambda: [program_files])
    monkeypatch.setattr(installers.adapters, "home", lambda: home)
    monkeypatch.setattr(installers.adapters, "token", lambda: "secret")
    which = {}
    monkeypatch.setattr(installers.shutil, "which", lambda name: which.get(name))

    class PC:
        pass

    machine = PC()
    machine.appdata, machine.program_files, machine.home, machine.which = (
        appdata, program_files, home, which)
    return machine


def _fake_run(monkeypatch, handler):
    calls = []

    def run(cmd, timeout=600):
        calls.append([str(c) for c in cmd])
        return handler([str(c) for c in cmd])

    monkeypatch.setattr(installers, "_run", run)
    return calls


def _exe(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")
    return path


# ------------------------------------------------------------------- pyRevit
class FakePyRevit:
    """Just enough of the pyrevit CLI, with real 7.1 output formats."""

    def __init__(self, installed=("2026",), attached=(), paths=(), routes=False):
        self.installed, self.attached = list(installed), list(attached)
        self.paths, self.routes = list(paths), routes

    def __call__(self, cmd):
        args = cmd[1:]
        if args == ["revits", "--installed"]:
            lines = [f'{y} First Customer Ship | Version: 26.0 | Path: "C:\\Revit {y}\\"'
                     for y in self.installed]
            return _done(cmd, out="==> Installed Revits\n" + "\n".join(lines))
        if args == ["attached"]:
            lines = [f'master | Product: "{y} First Customer Ship" | Engine: DEFAULT'
                     for y in self.attached]
            return _done(cmd, out="==> Attachments\n" + "\n".join(lines))
        if args == ["attach", "master", "default", "--installed"]:
            self.attached = list(self.installed)
            return _done(cmd)
        if args == ["extensions", "paths"]:
            return _done(cmd, out="==> Default Extension Search Path\nC:\\x\n"
                                  "==> Extension Search Paths\n" + "\n".join(self.paths))
        if args[:3] == ["extensions", "paths", "add"]:
            self.paths.append(args[3])
            return _done(cmd)
        if args[:3] == ["extensions", "paths", "forget"]:
            self.paths = [p for p in self.paths if p.lower() != args[3].lower()]
            return _done(cmd)
        if args == ["configs", "routes"]:
            return _done(cmd, out=f"Routes Server is {'Enabled' if self.routes else 'Disabled'}")
        if args == ["configs", "routes", "enable"]:
            self.routes = True
            return _done(cmd)
        raise AssertionError(f"unexpected pyrevit call {args}")


def test_revit_registers_everything_when_pyrevit_is_there(pc, monkeypatch):
    exe = _exe(pc.program_files / "pyRevit-Master" / "bin" / "pyrevit.exe")
    fake = FakePyRevit()
    calls = _fake_run(monkeypatch, fake)

    lines = installers.install("revit")

    assert (pc.home / "pyrevit" / "OmniBridge.extension" / "startup.py").is_file()
    assert (pc.home / "pyrevit" / "OmniBridge.extension" / "lib" / "omnibridge_core.py").is_file()
    assert fake.attached == ["2026"]
    assert fake.paths == [str(pc.home / "pyrevit")]
    assert fake.routes is True
    assert all(call[0] == str(exe) for call in calls)
    text = "\n".join(lines)
    assert "attached to Revit 2026" in text
    assert "registered with pyRevit" in text
    assert "Routes server enabled" in text


def test_revit_install_is_idempotent(pc, monkeypatch):
    _exe(pc.program_files / "pyRevit-Master" / "bin" / "pyrevit.exe")
    fake = FakePyRevit()
    calls = _fake_run(monkeypatch, fake)
    installers.install("revit")
    calls.clear()

    lines = installers.install("revit")

    changing = [c[1:] for c in calls if c[1:] in (["attach", "master", "default", "--installed"],
                                                  ["configs", "routes", "enable"])
                or c[1:3] == ["extensions", "paths"] and len(c) > 3]
    assert changing == []
    assert fake.paths == [str(pc.home / "pyrevit")]
    text = "\n".join(lines)
    assert "already attached" in text and "already registered" in text
    assert "already enabled" in text


def test_revit_attaches_only_when_a_revit_is_missing(pc, monkeypatch):
    _exe(pc.program_files / "pyRevit-Master" / "bin" / "pyrevit.exe")
    fake = FakePyRevit(installed=("2025", "2026"), attached=("2025",), routes=True)
    _fake_run(monkeypatch, fake)

    lines = installers.install("revit")

    assert "pyRevit attached to Revit 2026" in "\n".join(lines)


def test_revit_installs_pyrevit_with_winget(pc, monkeypatch):
    pc.which["winget"] = "winget.exe"
    exe = pc.program_files / "pyRevit-Master" / "bin" / "pyrevit.exe"
    fake = FakePyRevit()

    def handler(cmd):
        if cmd[0] == "winget":
            assert cmd == installers.PYREVIT_WINGET
            _exe(exe)
            return _done(cmd)
        return fake(cmd)

    calls = _fake_run(monkeypatch, handler)
    lines = installers.install("revit")

    assert calls[0][0] == "winget"
    assert "installed pyRevit with winget" in "\n".join(lines)
    assert fake.routes and fake.paths


def test_revit_falls_back_to_github_when_winget_fails(pc, monkeypatch):
    pc.which["winget"] = "winget.exe"
    exe = pc.appdata / "pyRevit-Master" / "bin" / "pyrevit.exe"
    fake = FakePyRevit()
    tried = []

    def github(out):
        tried.append(True)
        _exe(exe)

    monkeypatch.setattr(installers, "_pyrevit_from_github", github)

    def handler(cmd):
        if cmd[0] == "winget":
            return _done(cmd, 1, err="No package found")
        return fake(cmd)

    _fake_run(monkeypatch, handler)
    lines = installers.install("revit")

    assert tried and f"pyRevit found: {exe}" in "\n".join(lines)


def test_revit_fails_clearly_when_pyrevit_cannot_be_installed(pc, monkeypatch):
    monkeypatch.setattr(installers, "_pyrevit_from_github", lambda out: None)
    _fake_run(monkeypatch, lambda cmd: _done(cmd, 1))

    with pytest.raises(installers.InstallError, match="pyRevit could not be installed"):
        installers.install("revit")
    # The extension itself is still written, ready for a later run.
    assert (pc.home / "pyrevit" / "OmniBridge.extension" / "startup.py").is_file()


def test_github_fallback_refuses_an_unsigned_installer(pc, monkeypatch):
    release = {"tag_name": "v7.1", "assets": [
        {"name": "pyRevit_CLI_7.1.0_signed.exe", "browser_download_url": "x"},
        {"name": "pyRevit_7.1.0.26319+1907_admin_signed.exe", "browser_download_url": "x"},
        {"name": "pyRevit_7.1.0.26319+1907_signed.exe", "browser_download_url": "u"}]}

    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, *args):
            import json
            return json.dumps(release).encode()

    downloaded = []
    monkeypatch.setattr(installers.urllib.request, "urlopen", lambda *a, **k: Reply())
    monkeypatch.setattr(installers.urllib.request, "urlretrieve",
                        lambda url, path: downloaded.append(Path(path).name))
    calls = _fake_run(monkeypatch, lambda cmd: _done(cmd, out="NotSigned"))

    out = []
    installers._pyrevit_from_github(out)

    assert downloaded == ["pyRevit_7.1.0.26319+1907_signed.exe"]
    assert len(calls) == 1 and calls[0][0] == "powershell"  # checked, never run
    assert "not running it" in out[-1]


def test_revit_uninstall_forgets_the_path_but_keeps_pyrevit(pc, monkeypatch):
    exe = _exe(pc.program_files / "pyRevit-Master" / "bin" / "pyrevit.exe")
    fake = FakePyRevit(attached=("2026",), routes=True)
    _fake_run(monkeypatch, fake)
    installers.install("revit")

    lines = installers.uninstall("revit")

    assert fake.paths == []
    assert fake.routes and fake.attached == ["2026"]  # pyRevit itself untouched
    assert exe.is_file()
    assert not (pc.home / "pyrevit" / "OmniBridge.extension").exists()
    assert "forgotten by pyRevit" in "\n".join(lines)


# ------------------------------------------------------------------- Blender
def _blender_handler(addons: Path, enabled: list):
    def handler(cmd):
        expr = cmd[cmd.index("--python-expr") + 1]
        if expr == installers.BLENDER_PROBE:
            assert "--factory-startup" in cmd
            addons.mkdir(parents=True, exist_ok=True)
            return _done(cmd, out=f"Blender 5.2\nOMNIBRIDGE_ADDONS={addons}\n")
        if expr == installers.BLENDER_ENABLE:
            assert "--factory-startup" not in cmd  # must not overwrite the user's prefs
            enabled.append(True)
            return _done(cmd, out="OMNIBRIDGE_ENABLED=True\n")
        if expr == installers.BLENDER_DISABLE:
            enabled.clear()
            return _done(cmd, out="OMNIBRIDGE_DISABLED=True\n")
        raise AssertionError(cmd)
    return handler


def test_blender_creates_the_settings_folder_and_enables_the_addon(pc, monkeypatch):
    exe = _exe(pc.program_files / "Blender Foundation" / "Blender 5.2" / "blender.exe")
    addons = pc.appdata / "Blender Foundation" / "Blender" / "5.2" / "scripts" / "addons"
    assert not addons.exists()  # a Blender that was never started
    enabled = []
    calls = _fake_run(monkeypatch, _blender_handler(addons, enabled))

    lines = installers.install("blender")

    assert (addons / "omnibridge" / "__init__.py").is_file()
    assert (addons / "omnibridge" / "omnibridge_core.py").is_file()
    assert enabled == [True]
    assert all(call[0] == str(exe) for call in calls)
    assert "add-on enabled" in "\n".join(lines)


def test_blender_uses_omnibridge_blender_for_an_unpacked_zip(pc, monkeypatch, tmp_path):
    exe = _exe(tmp_path / "blender-5.2-windows-x64" / "blender.exe")
    monkeypatch.setenv("OMNIBRIDGE_BLENDER", str(exe))
    addons = pc.appdata / "Blender Foundation" / "Blender" / "5.2" / "scripts" / "addons"
    enabled = []
    _fake_run(monkeypatch, _blender_handler(addons, enabled))

    installers.install("blender")

    assert enabled and (addons / "omnibridge" / "__init__.py").is_file()


def test_blender_without_exe_installs_files_and_says_how_to_enable(pc, monkeypatch):
    root = pc.appdata / "Blender Foundation" / "Blender" / "4.2"
    root.mkdir(parents=True)
    calls = _fake_run(monkeypatch, lambda cmd: _done(cmd))

    lines = installers.install("blender")

    assert (root / "scripts" / "addons" / "omnibridge" / "__init__.py").is_file()
    assert calls == []
    assert "Preferences > Add-ons" in "\n".join(lines)


def test_blender_missing_entirely_is_a_clear_error(pc, monkeypatch):
    _fake_run(monkeypatch, lambda cmd: _done(cmd))
    with pytest.raises(installers.InstallError, match="Blender was not found"):
        installers.install("blender")


def test_blender_uninstall_disables_then_removes(pc, monkeypatch):
    _exe(pc.program_files / "Blender Foundation" / "Blender 5.2" / "blender.exe")
    addons = pc.appdata / "Blender Foundation" / "Blender" / "5.2" / "scripts" / "addons"
    enabled = []
    _fake_run(monkeypatch, _blender_handler(addons, enabled))
    installers.install("blender")

    lines = installers.uninstall("blender")

    assert enabled == []
    assert not (addons / "omnibridge").exists()
    assert "add-on disabled" in "\n".join(lines)


# ---------------------------------------------------------------------- QGIS
def test_qgis_enables_the_plugin_once_and_keeps_other_settings(pc):
    profile = pc.appdata / "QGIS" / "QGIS3" / "profiles" / "default"
    ini = profile / "QGIS" / "QGIS3.ini"
    ini.parent.mkdir(parents=True)
    ini.write_text("[General]\nlocale=fr\n\n[PythonPlugins]\nprocessing=true\n"
                   "omnibridge=false\n\n[Qgis]\nx=1\n", "utf-8")

    first = installers.install("qgis")
    after_first = ini.read_text("utf-8")
    second = installers.install("qgis")

    assert "omnibridge=true" in after_first and "omnibridge=false" not in after_first
    assert "locale=fr" in after_first and "processing=true" in after_first and "x=1" in after_first
    assert ini.read_text("utf-8") == after_first
    assert "plugin enabled" in "\n".join(first)
    assert "already enabled" in "\n".join(second)
    assert (profile / "python" / "plugins" / "omnibridge" / "__init__.py").is_file()

    installers.uninstall("qgis")
    text = ini.read_text("utf-8")
    assert "omnibridge" not in text and "processing=true" in text


def test_qgis_creates_the_settings_entry_for_a_fresh_profile(pc):
    profile = pc.appdata / "QGIS" / "QGIS3" / "profiles" / "default"
    profile.mkdir(parents=True)

    installers.install("qgis")

    assert (profile / "QGIS" / "QGIS3.ini").read_text("utf-8") == \
        "[PythonPlugins]\nomnibridge=true\n"
