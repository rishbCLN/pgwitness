"""Throwaway Postgres servers in Docker.

Every container carries the label ``pgwitness=1``. Cleaning up only ever touches
containers with that label, so other databases on the computer are left alone.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import os
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import psycopg2

LABEL = "pgwitness=1"
PASSWORD = "pgwitness"
CACHE = Path(os.environ.get("PGWITNESS_CACHE") or Path.home() / ".cache" / "pgwitness")


class ServerError(RuntimeError):
    """Docker or Postgres could not be started."""


@dataclass(frozen=True)
class Release:
    """One add-on version: a zip that holds a Debian package, pinned by its hash.

    ``url`` has ``{arch}`` in it, and there is one hash for each kind of processor.
    """

    url: str
    sha256: dict[str, str]


@dataclass(frozen=True)
class Server:
    container: str
    port: int

    def connect(self):
        conn = psycopg2.connect(
            host="127.0.0.1",
            port=self.port,
            user="postgres",
            password=PASSWORD,
            dbname="postgres",
            connect_timeout=5,
        )
        conn.autocommit = True
        return conn

    def wait(self, seconds: float = 60) -> None:
        deadline = time.monotonic() + seconds
        while True:
            try:
                self.connect().close()
                return
            except psycopg2.OperationalError as error:
                if time.monotonic() > deadline:
                    raise ServerError(f"Postgres did not start: {error}\n{self.logs()}") from error
                time.sleep(0.3)

    def logs(self, lines: int = 40) -> str:
        done = subprocess.run(
            ["docker", "logs", "--tail", str(lines), self.container],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )  # fmt: skip
        return done.stdout + done.stderr

    def psql(self, script: str) -> str:
        """Run a script with the real psql, to prove it works outside this tool."""
        return docker(
            "exec", "-i", self.container,
            "psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1", "-U", "postgres",
            stdin=script,
        )  # fmt: skip


def docker(*args: str, stdin: str | None = None, timeout: float = 300) -> str:
    try:
        done = subprocess.run(
            ["docker", *args],
            input=stdin, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
        )  # fmt: skip
    except FileNotFoundError as error:
        raise ServerError("Docker is not installed") from error
    except subprocess.TimeoutExpired as error:
        raise ServerError(f"docker {args[0]} took longer than {timeout:.0f}s") from error
    if done.returncode:
        raise ServerError(f"docker {args[0]} failed: {done.stderr.strip()[-800:]}")
    return done.stdout.strip()


def release_of(target, version: str) -> Release:
    if version not in target.releases:
        raise ServerError(f"unknown version {version}; known: {', '.join(target.releases)}")
    return target.releases[version]


def pull(image: str) -> None:
    """Download an image if it is not here yet, and say so, because it can take minutes."""
    if not docker("images", "-q", image):
        print(f"Downloading {image} (first time only)...", file=sys.stderr)
        docker("pull", "-q", image, timeout=1800)


def fetch(release: Release, arch: str) -> Path:
    """Download a release once, and refuse it if the hash is not the expected one."""
    if arch not in release.sha256:
        raise ServerError(f"there is no package for {arch} computers")
    url = release.url.format(arch=arch)
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / url.rsplit("/", 1)[-1]
    if not path.exists():
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                data = response.read()
        except (OSError, http.client.HTTPException) as error:
            raise ServerError(f"could not download {url}: {error}") from error
        part = path.with_suffix(f".{secrets.token_hex(4)}.part")
        part.write_bytes(data)
        part.replace(path)
    found = hashlib.sha256(path.read_bytes()).hexdigest()
    if found != release.sha256[arch]:
        raise ServerError(f"{path} has the wrong hash: {found}. Delete it to download it again.")
    return path


def build_image(tag: str, base: str, release: Release, preload: str = "") -> str:
    """Make an image with the add-on installed. Reused if it already exists."""
    if docker("images", "-q", tag):
        return tag
    archive = fetch(release, docker("version", "--format", "{{.Server.Arch}}"))
    pull(base)
    with tempfile.TemporaryDirectory() as folder:
        with zipfile.ZipFile(archive) as bundle:
            package = next(
                name for name in bundle.namelist() if name.endswith(".deb") and "dbgsym" not in name
            )
            Path(folder, "addon.deb").write_bytes(bundle.read(package))
        Path(folder, "Dockerfile").write_text(
            f"FROM {base}\n"
            "COPY addon.deb /tmp/addon.deb\n"
            "RUN dpkg -i --force-depends /tmp/addon.deb && rm /tmp/addon.deb\n"
            + (
                f'CMD ["postgres", "-c", "shared_preload_libraries={preload}"]\n' if preload else ""
            ),
            encoding="utf-8",
        )
        docker("build", "-q", "--label", LABEL, "-t", tag, folder)
    return tag


@contextlib.contextmanager
def running(image: str, args: Sequence[str] = ()) -> Iterator[Server]:
    """Start a server on a free local port and always remove it afterwards."""
    name = f"pgwitness-{secrets.token_hex(4)}"
    pull(image)
    docker(
        "run", "-d", "--name", name, "--label", LABEL,
        "--memory", "512m", "--shm-size", "128m",
        "-e", f"POSTGRES_PASSWORD={PASSWORD}",
        "-p", "127.0.0.1::5432", image, *args,
    )  # fmt: skip
    try:
        port = int(docker("port", name, "5432/tcp").splitlines()[0].rsplit(":", 1)[1])
        server = Server(name, port)
        server.wait()
        yield server
    finally:
        with contextlib.suppress(ServerError):
            docker("rm", "-f", "-v", name)


def clean() -> list[str]:
    """Remove leftover pgwitness containers, and nothing else."""
    names = docker("ps", "-a", "--filter", f"label={LABEL}", "--format", "{{.Names}}").split()
    for name in names:
        docker("rm", "-f", "-v", name)
    return names
