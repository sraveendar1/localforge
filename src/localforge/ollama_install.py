"""Find, install and start Ollama from the desktop app, with no terminal and no Homebrew.

The download is Ollama's own release on GitHub (`github.com/ollama/ollama/releases/latest`), the
same files ollama.com links to, and it is checked against the SHA-256 the release itself publishes
(`sha256sum.txt`) before anything is unpacked. Nothing is installed unless the person clicked
"Install Ollama" and then confirmed.

- macOS: `Ollama-darwin.zip` -> `Ollama.app` in /Applications (or ~/Applications when that isn't
  writable), unpacked with `ditto` (keeps the bundle's symlinks and signature intact), then opened.
  Ollama's own app starts the server and offers to add the `ollama` command to the PATH.
- Windows: `OllamaSetup.exe`, Ollama's installer, run as is (it installs per user and starts Ollama).
- Linux: `ollama-linux-<arch>.tar.zst` unpacked into ~/.local/ollama (no sudo), then `ollama serve`
  started in the background. It isn't set up to start at login; the app starts it again when needed.

Every function here reports through `on_progress(dict)` and raises `InstallError` with a sentence a
person can act on.
"""
from __future__ import annotations

import hashlib
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable

RELEASE = "https://github.com/ollama/ollama/releases/latest/download/"
DOWNLOAD_PAGE = "https://ollama.com/download"
START_TIMEOUT_SECONDS = 90

Progress = Callable[[dict], None]


class InstallError(RuntimeError):
    pass


def _home() -> Path:
    return Path.home()


def linux_dir() -> Path:
    return _home() / ".local" / "ollama"


def candidates() -> list[Path]:
    """Where an `ollama` command is usually found. A packaged Mac app gets a short PATH
    (/usr/bin:/bin:...), so `shutil.which` alone misses Homebrew's and the app bundle's copy."""
    home = _home()
    if sys.platform == "darwin":
        return [Path("/usr/local/bin/ollama"), Path("/opt/homebrew/bin/ollama"),
                Path("/Applications/Ollama.app/Contents/Resources/ollama"),
                home / "Applications/Ollama.app/Contents/Resources/ollama"]
    if os.name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
        return [local / "Programs" / "Ollama" / "ollama.exe"]
    return [Path("/usr/local/bin/ollama"), Path("/usr/bin/ollama"), linux_dir() / "bin" / "ollama",
            home / ".local" / "bin" / "ollama"]


def mac_app() -> Path | None:
    for app in (Path("/Applications/Ollama.app"), _home() / "Applications" / "Ollama.app"):
        if app.is_dir():
            return app
    return None


def find() -> str | None:
    """The `ollama` command, or None. The Mac app counts even before it has put the command on
    the PATH (it asks to on first launch)."""
    found = shutil.which("ollama")
    if found:
        return found
    for path in candidates():
        if path.is_file():
            return str(path)
    return None


def installed() -> bool:
    return find() is not None or (sys.platform == "darwin" and mac_app() is not None)


def asset() -> tuple[str, int]:
    """The release file for this computer and roughly how big it is (for the confirmation)."""
    if sys.platform == "darwin":
        return "Ollama-darwin.zip", 235
    if os.name == "nt":
        return "OllamaSetup.exe", 2030
    machine = platform.machine().lower()
    arch = "arm64" if machine in ("arm64", "aarch64") else "amd64" if machine in ("x86_64", "amd64") else ""
    if not arch:
        raise InstallError(f"There's no Ollama download for this processor ({machine}). See {DOWNLOAD_PAGE}.")
    return f"ollama-linux-{arch}.tar.zst", 1700


def plan() -> dict:
    """What clicking Install would do, for the confirmation card."""
    try:
        name, mb = asset()
    except InstallError as exc:
        return {"supported": False, "message": str(exc)}
    where = {"darwin": "Applications", "win32": "your programs (Ollama's own installer)"}.get(sys.platform, str(linux_dir()))
    return {"supported": True, "file": name, "size_mb": mb, "where": where, "source": RELEASE.rstrip("/")}


def _client():
    import httpx

    from .connectors import tls_verify

    return httpx.Client(follow_redirects=True, timeout=httpx.Timeout(30, read=120), verify=tls_verify())


def _expected_sha(client, name: str) -> str:
    resp = client.get(RELEASE + "sha256sum.txt")
    if resp.status_code != 200:
        raise InstallError(f"Couldn't read Ollama's published checksums (GitHub answered {resp.status_code}). Try again, or install it from {DOWNLOAD_PAGE}.")
    for line in resp.text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*").removeprefix("./") == name:
            return parts[0].lower()
    raise InstallError(f"Ollama's release doesn't list a checksum for {name}, so it wasn't installed. Install it from {DOWNLOAD_PAGE}.")


def download(name: str, dest: Path, on_progress: Progress) -> None:
    with _client() as client:
        expected = _expected_sha(client, name)
        digest = hashlib.sha256()
        done, last = 0, 0.0
        with client.stream("GET", RELEASE + name) as resp:
            if resp.status_code != 200:
                raise InstallError(f"The download failed (GitHub answered {resp.status_code}). Try again, or install it from {DOWNLOAD_PAGE}.")
            total = int(resp.headers.get("content-length") or 0)
            with open(dest, "wb") as out:
                for chunk in resp.iter_bytes(1 << 20):
                    out.write(chunk)
                    digest.update(chunk)
                    done += len(chunk)
                    if time.monotonic() - last > 0.25:
                        last = time.monotonic()
                        on_progress({"state": "downloading", "completed": done, "total": total})
        on_progress({"state": "verifying", "completed": done, "total": total})
        if digest.hexdigest() != expected:
            raise InstallError("The download didn't match Ollama's published checksum, so it was thrown away and nothing was installed. Try again.")


def _run(cmd: list[str], what: str, timeout: int = 300) -> None:
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InstallError(f"Couldn't {what}: {exc}") from exc
    if result.returncode != 0:
        raise InstallError(f"Couldn't {what}: {(result.stderr or result.stdout).strip()[:300]}")


def _install_mac(archive: Path, work: Path) -> Path:
    unpacked = work / "unpacked"
    _run(["ditto", "-x", "-k", str(archive), str(unpacked)], "unpack Ollama")
    app = unpacked / "Ollama.app"
    if not app.is_dir():
        raise InstallError("The download didn't contain Ollama.app, so nothing was installed.")
    target_dir = Path("/Applications")
    if not os.access(target_dir, os.W_OK):
        target_dir = _home() / "Applications"
        target_dir.mkdir(exist_ok=True)
    target = target_dir / "Ollama.app"
    if target.exists():
        shutil.rmtree(target)
    _run(["ditto", str(app), str(target)], f"copy Ollama into {target_dir}")
    return target


def _install_linux(archive: Path) -> Path:
    if not shutil.which("tar") or not shutil.which("zstd"):
        raise InstallError("Unpacking Ollama needs the `zstd` tool, which isn't installed. Install it with your package manager (e.g. `sudo apt install zstd`), then click Install again.")
    dest = linux_dir()
    dest.mkdir(parents=True, exist_ok=True)
    _run(["tar", "--zstd", "-xf", str(archive), "-C", str(dest)], "unpack Ollama")
    binary = dest / "bin" / "ollama"
    if not binary.is_file():
        raise InstallError("The download didn't contain the ollama program, so it wasn't started.")
    return binary


def installed_models() -> list[str] | None:
    """Return the list of installed models, defaulting to calling
    backends.ollama.resident_models() but overridable via an environment
    variable or a patch for testing.
    """
    # Allow override for testing
    override = os.environ.get("LOCALFORGE_TEST_INSTALLED_MODELS")
    if override is not None:
        return [m.strip() for m in override.split(",") if m.strip()]
    
    # Default behavior: call backends.ollama.resident_models()
    try:
        from .backends.ollama import resident_models
        return resident_models()
    except ImportError:
        # If we can't import, fall back to None
        return None


def start(on_progress: Progress | None = None) -> None:
    """Start Ollama's server if it isn't running, and wait for it to answer."""
    from .backends.ollama import OllamaBackend

    backend = OllamaBackend()
    if backend.is_running():
        return
    if on_progress:
        on_progress({"state": "starting"})
    app = mac_app() if sys.platform == "darwin" else None
    try:
        if app:
            subprocess.Popen(["open", str(app)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            binary = find()
            if not binary:
                raise InstallError(f"Ollama isn't installed. Use Install Ollama, or get it from {DOWNLOAD_PAGE}.")
            kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            else:
                kwargs["start_new_session"] = True
            subprocess.Popen([binary, "serve"], **kwargs)
    except OSError as exc:
        raise InstallError(f"Couldn't start Ollama: {exc}") from exc
    deadline = time.monotonic() + START_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if backend.is_running():
            return
        time.sleep(1)
    raise InstallError("Ollama was started but isn't answering yet. If a window from Ollama is asking something, answer it; otherwise open the Ollama app yourself.")


def install(on_progress: Progress) -> str:
    """Download, verify, install and start Ollama. Returns a sentence saying what was done."""
    name, _ = asset()
    with tempfile.TemporaryDirectory(prefix="localforge-ollama-") as tmp:
        work = Path(tmp)
        archive = work / name
        download(name, archive, on_progress)
        on_progress({"state": "installing"})
        if sys.platform == "darwin":
            where = f"Installed Ollama in {_install_mac(archive, work).parent}"
        elif os.name == "nt":
            _run([str(archive)], "run Ollama's installer", timeout=1800)
            where = "Installed Ollama with its own installer"
        else:
            where = f"Installed Ollama in {_install_linux(archive).parent.parent}"
    start(on_progress)
    extra = " Ollama may ask once to add its `ollama` command for the terminal; that's optional." if sys.platform == "darwin" else ""
    return f"{where} and started it.{extra}"
