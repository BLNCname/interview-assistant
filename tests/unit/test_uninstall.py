"""Exercise the actual Inno uninstaller on an isolated desktop and disposable profile."""

from contextlib import contextmanager, suppress
from pathlib import Path
import subprocess
import time
from uuid import uuid4

import pytest

from tests.unit.test_online_installer import ROOT, compiler  # noqa: F401


@contextmanager
def _windows_settings(service, purge):
    import pywintypes  # type: ignore[import-untyped]
    import win32cred  # type: ignore[import-untyped]
    import winerror  # type: ignore[import-untyped]
    import winreg

    root = rf"Software\{service}"
    settings = rf"{root}\{service}"
    targets = (service, f"openrouter_api_key@{service}")
    kind = win32cred.CRED_TYPE_GENERIC
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, settings) as key:
            winreg.SetValueEx(key, "fixture", 0, winreg.REG_SZ, "test-only")
        for target in targets:
            win32cred.CredWrite({
                "TargetName": target, "Type": kind, "UserName": "fixture",
                "CredentialBlob": "test-only", "Persist": win32cred.CRED_PERSIST_SESSION,
            }, 0)
        yield
        if purge:
            with pytest.raises(FileNotFoundError):
                winreg.OpenKey(winreg.HKEY_CURRENT_USER, root).Close()
        else:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, settings) as key:
                assert winreg.QueryValueEx(key, "fixture")[0] == "test-only"
        for target in targets:
            if purge:
                with pytest.raises(pywintypes.error) as error:
                    win32cred.CredRead(target, kind)
                assert error.value.winerror == winerror.ERROR_NOT_FOUND
            else:
                assert win32cred.CredRead(target, kind)["CredentialBlob"].decode("utf-16-le") == "test-only"
    finally:
        for name in (settings, root):
            with suppress(FileNotFoundError):
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, name)
        for target in targets:
            try:
                win32cred.CredDelete(target, kind)
            except pywintypes.error as error:
                if error.winerror != winerror.ERROR_NOT_FOUND:
                    raise


@pytest.mark.parametrize("mode", ["default", "purge", "keep"])
def test_uninstall_blocks_running_app_and_cleans_profile(tmp_path: Path, compiler, mode):  # noqa: F811
    import win32event  # type: ignore[import-untyped]

    fixture = f"UninstallFixture-{uuid4().hex}"
    mutex = f"{fixture}-Running"
    install = tmp_path / "installed"
    data = tmp_path / "temporary-profile"
    payload = tmp_path / "fixture.txt"
    payload.write_bytes(b"test application")
    source = tmp_path / "fixture.iss"
    source.write_text(f'''#define AssistantDataRoot "{data}"
#define AssistantService "{fixture}"
[Setup]
AppId={fixture}
AppName={fixture}
AppVersion=1
AppMutex={mutex}
DefaultDirName={install}
PrivilegesRequired=lowest
Uninstallable=yes
CreateUninstallRegKey=no
OutputDir={tmp_path}
OutputBaseFilename=setup
Compression=none
[Files]
Source: "{payload}"; DestDir: "{{app}}"
#include "{ROOT / "packaging/uninstall.iss"}"
''', encoding="utf-8-sig")
    result = subprocess.run([compiler, "/Q", source], capture_output=True, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr
    flags = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"]
    subprocess.run([tmp_path / "setup.exe", *flags, "/SP-"], check=True, timeout=45)

    app = install / payload.name
    profile = data / "InterviewAssistant"
    config = profile / "config.yaml"
    env = profile / ".env"
    hardware = profile / "config.stt-hardware.json"
    caches = [data / "Cache", data / "InstallerCache"]
    for path in (profile, *caches):
        path.mkdir(parents=True)
    for cache in caches:
        (cache / "payload.bin").write_bytes(b"fixture")
    config.write_bytes(b"settings")
    env.write_bytes(b"user-owned")
    hardware.write_bytes(b"{}")
    uninstall = [install / "unins000.exe", *flags]
    if mode == "purge":
        uninstall.append("/PURGEDATA=1")
    elif mode == "keep":
        uninstall.append("/KEEPDATA=1")

    running = win32event.CreateMutex(None, False, mutex)
    try:
        assert subprocess.run(uninstall, timeout=45).returncode != 0
        assert app.read_bytes() == payload.read_bytes()
        assert config.is_file() and hardware.is_file()
        assert all((cache / "payload.bin").is_file() for cache in caches)
    finally:
        running.Close()

    log = tmp_path / "uninstall.log"
    with _windows_settings(fixture, mode == "purge"):
        subprocess.run([*uninstall, f"/LOG={log}"], check=True, timeout=45)
        # Inno can return before its temporary copy finishes the cleanup callback.
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            with suppress(FileNotFoundError, PermissionError):
                content = log.read_bytes().replace(b"\0", b"")
                if not install.exists() and b"Interview Assistant cleanup finished" in content:
                    break
            time.sleep(0.1)
        else:
            pytest.fail(f"Uninstaller did not finish cleanup, see {log}")

    assert not app.exists()
    if mode == "keep":
        assert hardware.read_bytes() == b"{}"
        assert all((cache / "payload.bin").read_bytes() == b"fixture" for cache in caches)
    else:
        assert not hardware.exists()
        assert not any(cache.exists() for cache in caches)
    if mode == "purge":
        assert not config.exists()
    else:
        assert config.read_bytes() == b"settings"
    assert env.read_bytes() == b"user-owned"
