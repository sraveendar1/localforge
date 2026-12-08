"""Install a provider's command-line tool from the desktop app, so "Use my login" (a subscription
instead of an API key) works without a terminal. The desktop apps (Claude, ChatGPT, Gemini) give
localforge nothing it can run; these tools are what sign in and answer on a subscription.

- **Claude Code** (`claude`): Anthropic's own documented installer, `https://claude.ai/install.sh`
  (bash) or `install.ps1` (PowerShell). It installs into the home folder; no admin password, Node or
  Homebrew. Fetched over https only from Anthropic's hosts.
- **Codex** (`codex`, OpenAI): the prebuilt binary from OpenAI's GitHub release
  (`github.com/openai/codex/releases/latest`), checked against the SHA-256 GitHub publishes for the
  asset when GitHub's API can be asked, unpacked to `~/.local/bin/codex`. No Node needed.
- **Gemini CLI** (`gemini`, Google): only published on npm, so it needs Node.js 20+; it's installed
  with `npm install -g --prefix ~/.local @google/gemini-cli` (no admin password). Without Node the
  person is told to install Node first.

Nothing runs unless the person clicked "Install …" and confirmed. Not verified on a real machine from
the sandbox this was written in: its proxy refuses downloads.claude.ai and api.github.com, and running
downloaded programs there isn't allowed; the Codex asset names were checked against the live release.
"""
from __future__ import annotations

import hashlib
import io
import os
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

TIMEOUT_SECONDS = 600
CLAUDE_SH, CLAUDE_PS1 = "https://claude.ai/install.sh", "https://claude.ai/install.ps1"
CLAUDE_HOSTS = {"claude.ai", "downloads.claude.ai", "storage.googleapis.com"}
CODEX_RELEASE = "https://github.com/openai/codex/releases/latest/download/"
CODEX_API = "https://api.github.com/repos/openai/codex/releases/latest"
GEMINI_PACKAGE = "@google/gemini-cli"
NODE_PAGE = "https://nodejs.org/en/download"

TOOLS = {
    "anthropic": {"command": "claude", "name": "Claude Code", "docs": "https://docs.claude.com/en/docs/claude-code/setup"},
    "openai": {"command": "codex", "name": "Codex", "docs": "https://developers.openai.com/codex/cli"},
    "gemini": {"command": "gemini", "name": "the Gemini CLI", "docs": "https://github.com/google-gemini/gemini-cli"},
}

Line = Callable[[str], None]


class InstallError(RuntimeError):
    pass


def _home() -> Path:
    return Path.home()


def bin_dir() -> Path:
    return _home() / ".local" / "bin"


def _exe(command: str) -> str:
    return command + (".exe" if os.name == "nt" else "")


def find(provider: str) -> str | None:
    command = TOOLS[provider]["command"]
    if found := shutil.which(command):
        return found
    for path in (bin_dir() / _exe(command), _home() / ".claude" / "local" / _exe(command)):
        if path.is_file():
            return str(path)
    return None


def _use_path(path: str) -> None:
    folder = str(Path(path).parent)
    parts = os.environ.get("PATH", "").split(os.pathsep)
    if folder not in parts:
        os.environ["PATH"] = os.pathsep.join([folder, *parts])


def _client():
    import httpx

    from .connectors import tls_verify

    return httpx.Client(follow_redirects=True, timeout=httpx.Timeout(30, read=120), verify=tls_verify())


def _run(cmd: list[str], on_line: Line, what: str) -> None:
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    except OSError as exc:
        raise InstallError(f"Couldn't run {what}: {exc}") from exc
    tail: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        if line := line.rstrip():
            tail = (tail + [line])[-5:]
            on_line(line)
    try:
        proc.wait(timeout=TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise InstallError(f"{what} took more than 10 minutes and was stopped.")
    if proc.returncode != 0:
        raise InstallError(f"{what} didn't finish: {(tail[-1] if tail else f'exit code {proc.returncode}')[:200]}")


# ---- Claude Code ------------------------------------------------------------------------------

def _install_claude(on_line: Line) -> None:
    windows = platform.system() == "Windows"
    url = CLAUDE_PS1 if windows else CLAUDE_SH
    on_line("Downloading Anthropic's installer…")
    try:
        with _client() as client:
            resp = client.get(url)
    except Exception as exc:  # noqa: BLE001
        raise InstallError(f"Couldn't download Anthropic's installer ({type(exc).__name__}). Check your connection.") from exc
    host = urlparse(str(resp.url)).hostname or ""
    if resp.url.scheme != "https" or host not in CLAUDE_HOSTS:
        raise InstallError(f"The installer came from an unexpected place ({host}), so it wasn't run.")
    if resp.status_code != 200 or not resp.text.strip():
        raise InstallError(f"Anthropic's installer couldn't be downloaded (HTTP {resp.status_code}).")
    with tempfile.TemporaryDirectory(prefix="localforge-claude-") as tmp:
        path = Path(tmp) / ("install.ps1" if windows else "install.sh")
        path.write_text(resp.text, encoding="utf-8")
        cmd = (["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(path)] if windows
               else [shutil.which("bash") or "/bin/bash", str(path)])
        _run(cmd, on_line, "Anthropic's installer")


# ---- Codex --------------------------------------------------------------------------------------

def codex_asset() -> str:
    system, machine = platform.system(), platform.machine().lower()
    arm = machine in ("arm64", "aarch64")
    if system == "Darwin":
        return f"codex-{'aarch64' if arm else 'x86_64'}-apple-darwin.tar.gz"
    if system == "Linux":
        return f"codex-{'aarch64' if arm else 'x86_64'}-unknown-linux-musl.tar.gz"
    if system == "Windows":
        return "codex-x86_64-pc-windows-msvc.exe.zip"
    raise InstallError(f"There's no Codex download for {system}.")


def _published_digest(client, asset: str) -> str | None:
    """The SHA-256 GitHub publishes for the release asset, or None if GitHub's API couldn't be asked."""
    try:
        resp = client.get(CODEX_API, headers={"Accept": "application/vnd.github+json"})
        if resp.status_code != 200:
            return None
        for item in resp.json().get("assets") or []:
            if item.get("name") == asset and str(item.get("digest") or "").startswith("sha256:"):
                return str(item["digest"]).split(":", 1)[1].lower()
    except Exception:  # noqa: BLE001
        return None
    return None


def _install_codex(on_line: Line) -> None:
    asset = codex_asset()
    on_line(f"Downloading {asset} from OpenAI's release on GitHub…")
    with _client() as client:
        expected = _published_digest(client, asset)
        try:
            resp = client.get(CODEX_RELEASE + asset)
        except Exception as exc:  # noqa: BLE001
            raise InstallError(f"Couldn't download Codex ({type(exc).__name__}). Check your connection.") from exc
    if resp.status_code != 200:
        raise InstallError(f"Codex couldn't be downloaded (GitHub answered {resp.status_code}).")
    data = resp.content
    if expected is not None:
        if hashlib.sha256(data).hexdigest() != expected:
            raise InstallError("The download didn't match the checksum GitHub publishes for it, so it was thrown away and nothing was installed.")
        on_line("Checked against GitHub's published checksum.")
    binary = _member(data, asset)
    target = bin_dir() / _exe("codex")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".download")
    tmp.write_bytes(binary)
    tmp.chmod(0o755)
    os.replace(tmp, target)


def _member(data: bytes, asset: str) -> bytes:
    """The one program inside the archive, read without unpacking paths from it."""
    try:
        if asset.endswith(".zip"):
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                names = [n for n in z.namelist() if re.match(r"^codex[^/\\]*\.exe$", n)]
                if names:
                    return z.read(names[0])
        else:
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as t:
                for m in t.getmembers():
                    if m.isfile() and re.match(r"^codex[^/]*$", m.name):
                        return t.extractfile(m).read()  # type: ignore[union-attr]
    except (tarfile.TarError, zipfile.BadZipFile) as exc:
        raise InstallError(f"The Codex download couldn't be unpacked: {exc}") from exc
    raise InstallError("The Codex download didn't contain the codex program, so nothing was installed.")


# ---- Gemini CLI -----------------------------------------------------------------------------------

def node_problem() -> str | None:
    node, npm = shutil.which("node"), shutil.which("npm")
    if not node or not npm:
        return f"The Gemini CLI needs Node.js 20 or newer, which isn't installed. Install Node (the LTS version) from {NODE_PAGE}, then click Install again."
    try:
        version = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=10).stdout.strip()
        major = int(version.lstrip("v").split(".")[0])
    except Exception:  # noqa: BLE001
        return None  # can't tell: let npm say
    if major < 20:
        return f"The Gemini CLI needs Node.js 20 or newer; this computer has {version}. Update Node from {NODE_PAGE}, then click Install again."
    return None


def _install_gemini(on_line: Line) -> None:
    if problem := node_problem():
        raise InstallError(problem)
    prefix = _home() / ".local"
    on_line(f"Installing {GEMINI_PACKAGE} with npm into {prefix}…")
    _run([shutil.which("npm") or "npm", "install", "-g", "--prefix", str(prefix), GEMINI_PACKAGE], on_line, "npm")


def install(provider: str, on_line: Line) -> str:
    """Install the provider's tool, streaming progress lines. Returns where the command now is."""
    if provider not in TOOLS:
        raise InstallError(f"Nothing to install for {provider!r}.")
    {"anthropic": _install_claude, "openai": _install_codex, "gemini": _install_gemini}[provider](on_line)
    found = find(provider)
    if not found:
        tool = TOOLS[provider]
        raise InstallError(f"{tool['name'][0].upper() + tool['name'][1:]} didn't end up installed. You can follow {tool['docs']} instead.")
    _use_path(found)
    return found
