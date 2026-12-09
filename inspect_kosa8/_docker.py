"""Docker inside a kosa8 Cloud sandbox, shared by the kosa8 eval integrations.

This module is vendored, unchanged, into ``inspect-kosa8`` and
``harbor-kosa8`` next to ``_kosa8.py``. Keep the copies in sync.

A task that ships a Dockerfile or a compose file runs on kosa8 Cloud the way
it runs on a laptop: in a sandbox created with ``docker: true`` from kosa8's
universal image, which has dockerd, buildx and compose installed. The task's
files are uploaded, ``docker compose`` builds and starts its services inside
the sandbox's own microVM, and commands go through ``docker exec``. The
containers keep their whole filesystem between commands.

Booting that sandbox cold takes a minute or two (the VM boots and the image is
unpacked), so the first one is saved as an org snapshot with dockerd already
running ("docker base", named after its size and image), and later ones start
from it in a few seconds. Snapshots are billed as storage; pass
``reuse_base=False`` to boot cold every time instead.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import shlex
import tarfile
import time
import uuid
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from ._kosa8 import (
    AsyncKosa8Client,
    DownloadResult,
    ExecOutput,
    Kosa8Error,
    SandboxSession,
    adownload,
    adrive,
    afiles_put,
    aupload,
)

logger = logging.getLogger(__name__)

#: kosa8's universal image: Ubuntu 24.04 with dockerd, buildx and compose.
DOCKER_HOST_IMAGE = "kosa8-template/universal-24.04-20261115.2"
#: Sizes a sandbox with Docker can have (vCPU x GiB); the image needs 2x4 at least.
DOCKER_SIZES: tuple[str, ...] = ("2x4", "4x8", "8x16", "16x32")
#: Sizes for a sandbox booted straight from an image.
IMAGE_SIZES: tuple[str, ...] = ("1x2", "2x4", "4x8", "8x16", "16x32")
#: The network policy a Docker sandbox needs while it pulls and builds.
OPEN_EGRESS: dict[str, Any] = {"internet": True}
#: Bumped when what the base snapshot holds changes, so old ones are not reused.
BASE_VERSION = "1"
#: How long a cold Docker sandbox may take to boot (the image is large).
DOCKER_BOOT_WAIT_S = 900.0
#: The most a project upload may be, compressed.
MAX_UPLOAD_BYTES = 512 * 1024 * 1024
#: Names never uploaded with a build context.
SKIP_NAMES = frozenset({".git", "__pycache__", ".DS_Store", ".mypy_cache", ".pytest_cache", ".ruff_cache"})

_SIZE_RE = re.compile(r"^(\d+(?:\.\d+)?)x(\d+(?:\.\d+)?)$")

# Start dockerd unless it answers already, then wait for it (60 s).
DOCKERD_START = (
    "if ! docker info >/dev/null 2>&1; then "
    "(nohup dockerd > /var/log/dockerd.log 2>&1 &) ; fi; "
    "i=0; while ! docker info >/dev/null 2>&1; do i=$((i+1)); "
    'if [ "$i" -gt 240 ]; then echo "dockerd did not start:" >&2; tail -n 40 /var/log/dockerd.log >&2; exit 1; fi; '
    "sleep 0.25; done"
)

# In the container: $1 path. Writes stdin to it, making its parent; errors
# go to stderr as K8ERR:<code>.
_WRITE_IN_CONTAINER = (
    'p=$1; [ -d "$p" ] && { echo K8ERR:is_directory >&2; exit 21; }; '
    'd=$(dirname -- "$p"); '
    'if [ ! -d "$d" ]; then mkdir -p -- "$d" 2>/dev/null || { '
    'if [ -e "$d" ]; then echo K8ERR:invalid_path >&2; else echo K8ERR:permission_denied >&2; fi; exit 22; }; fi; '
    'cat > "$p" 2>/dev/null || { echo K8ERR:permission_denied >&2; exit 23; }'
)

# In the container: $1 path. Prints the file, or K8ERR:<code> on stderr.
_READ_IN_CONTAINER = (
    'p=$1; if [ -d "$p" ]; then echo K8ERR:is_directory >&2; exit 21; fi; '
    'if [ ! -e "$p" ]; then echo K8ERR:file_not_found >&2; exit 22; fi; '
    'if [ ! -r "$p" ]; then echo K8ERR:permission_denied >&2; exit 23; fi; '
    'exec cat -- "$p"'
)

_ERR_RE = re.compile(r"K8ERR:([a-z_]+)")


def size_for(cpus: float | None, mem_mb: int | None, sizes: Sequence[str] = DOCKER_SIZES) -> str:
    """The smallest size in ``sizes`` with at least ``cpus`` vCPUs and ``mem_mb`` MiB."""
    want_c = float(cpus or 0)
    want_m = float(mem_mb or 0)
    for s in sizes:
        m = _SIZE_RE.match(s)
        if m and float(m.group(1)) >= want_c and float(m.group(2)) * 1024 >= want_m:
            return s
    return sizes[-1]


def base_snapshot_name(size: str, image: str) -> str:
    """The name of the docker base snapshot for a size and image."""
    tag = re.sub(r"[^a-z0-9]+", "-", image.lower().rsplit("/", 1)[-1]).strip("-")[:40]
    return f"kosa8-docker-base-v{BASE_VERSION}-{size}-{tag}"


#: Create answers worth waiting out: no host has room right now, or the org is at its running limit.
RETRYABLE_CREATE = frozenset({"no_capacity", "quota_exceeded"})
CREATE_ATTEMPTS = 6


async def create_with_retry(client: AsyncKosa8Client, *, attempts: int = CREATE_ATTEMPTS, **fields: Any) -> dict[str, Any]:
    """``client.create_sandbox(**fields)``, waiting out ``no_capacity`` and
    ``quota_exceeded`` (2, 4, 8, 16, 30 s, or the answer's retry_after_s)."""
    delay = 2.0
    for attempt in range(1, attempts + 1):
        try:
            return await client.create_sandbox(**fields)
        except Kosa8Error as e:
            if e.code not in RETRYABLE_CREATE or attempt == attempts:
                raise
            after = e.body.get("retry_after_s") if isinstance(e.body, dict) else None
            wait = float(after) if isinstance(after, (int, float)) and 0 < after <= 120 else delay
            logger.info("kosa8: create answered %s; trying again in %.0f s", e.code, wait)
            await asyncio.sleep(wait)
            delay = min(delay * 2, 30.0)
    raise AssertionError("unreachable")


_base_locks: dict[str, asyncio.Lock] = {}


async def ensure_docker_base(
    client: AsyncKosa8Client,
    *,
    size: str,
    image: str = DOCKER_HOST_IMAGE,
    region: str | None = None,
    rebuild: bool = False,
    workspace: str = "/workspace",
) -> str:
    """The id of a ready docker base snapshot of this size and image, made if
    there is none: a sandbox with ``docker: true`` booted cold, dockerd
    started, saved, and deleted."""
    name = base_snapshot_name(size, image)
    lock = _base_locks.setdefault(name, asyncio.Lock())
    async with lock:
        if not rebuild:
            for snap in await client.list_snapshots():
                ready = snap.get("name") == name and snap.get("state") == "ready" and not snap.get("deleted_at")
                if ready and (region is None or snap.get("region") in (None, region)):
                    return str(snap["id"])
        logger.info("kosa8: building the docker base snapshot %s (once per org, size and image)", name)
        box = await create_with_retry(
            client,
            region=region,
            size=size,
            image=image,
            docker=True,
            egress=OPEN_EGRESS,
            ttl_s=3600,
            name=f"docker-base-{size}"[:64],
            wait_s=DOCKER_BOOT_WAIT_S,
        )
        sid = box["id"]
        try:
            vm = DockerVM(client, sid, workspace)
            out = await vm.run(DOCKERD_START, timeout=120)
            if out.exit_code != 0:
                raise Kosa8Error(f"dockerd did not start in the docker base sandbox: {(out.stderr or out.stdout)[-2000:]}")
            snap = await client.create_snapshot(sid, name)
            return str(snap["id"])
        finally:
            try:
                await client.delete_sandbox(sid)
            except Kosa8Error as e:  # pragma: no cover - best effort
                logger.warning("kosa8: could not delete the docker base builder %s: %s", sid, e)


async def create_docker_sandbox(
    client: AsyncKosa8Client,
    *,
    size: str,
    image: str = DOCKER_HOST_IMAGE,
    region: str | None = None,
    ttl_s: int | None = None,
    sleep_after_s: int | None = None,
    name: str | None = None,
    reuse_base: bool = True,
    disk_gb: int | None = None,
    workspace: str = "/workspace",
) -> tuple[dict[str, Any], DockerVM]:
    """A running sandbox with dockerd up, open to the internet (set a narrower
    policy with ``set_egress`` once the build is done)."""
    box: dict[str, Any] | None = None
    if reuse_base and disk_gb is None:
        for attempt in (0, 1):
            snap = await ensure_docker_base(client, size=size, image=image, region=region, rebuild=attempt == 1, workspace=workspace)
            try:
                box = await create_with_retry(
                    client,
                    snapshot=snap,
                    egress=OPEN_EGRESS,
                    ttl_s=ttl_s,
                    sleep_after_s=sleep_after_s,
                    name=name,
                    wait_s=DOCKER_BOOT_WAIT_S,
                )
                break
            except Kosa8Error as e:
                # The snapshot was deleted between the list and the create: make a new one.
                if attempt == 0 and (e.status in (404, 410) or "snapshot" in (e.code or "")):
                    continue
                raise
    if box is None:
        box = await create_with_retry(
            client,
            region=region,
            size=size,
            image=image,
            docker=True,
            egress=OPEN_EGRESS,
            ttl_s=ttl_s,
            sleep_after_s=sleep_after_s,
            name=name,
            disk_gb=disk_gb,
            wait_s=DOCKER_BOOT_WAIT_S,
        )
    vm = DockerVM(client, box["id"], workspace)
    try:
        out = await vm.run(DOCKERD_START, timeout=120)
        if out.exit_code != 0:
            raise Kosa8Error(f"dockerd did not start in kosa8 sandbox {box['id']}: {(out.stderr or out.stdout)[-2000:]}")
    except BaseException:
        try:
            await client.delete_sandbox(box["id"])
        except Kosa8Error:
            pass
        raise
    return box, vm


def _tar_paths(root: Path, skip: Iterable[str] = SKIP_NAMES) -> bytes:
    skip = set(skip)
    buf = io.BytesIO()

    def keep(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        if set(Path(info.name).parts) & skip:
            return None
        return info

    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for child in sorted(root.iterdir()):
            if child.name in skip:
                continue
            tar.add(str(child), arcname=child.name, filter=keep)
    return buf.getvalue()


def _error_code(text: str) -> str | None:
    m = _ERR_RE.search(text or "")
    return m.group(1) if m else None


class DockerVM:
    """Commands and files on a kosa8 sandbox running dockerd, and in its containers."""

    def __init__(self, client: AsyncKosa8Client, sandbox_id: str, workspace: str = "/workspace") -> None:
        self.client = client
        self.sandbox_id = sandbox_id
        self.workspace = workspace.rstrip("/") or "/"
        # A persistent sandbox: nothing to keep on the workspace disk.
        self.session = SandboxSession(workspace=self.workspace, persist_dirs=(), start_in_workspace=False, shell="/bin/sh")

    def tmp_path(self, kind: str) -> str:
        return f"{self.workspace}/.kosa8-run/{kind}-{uuid.uuid4().hex[:16]}"

    async def _drive(self, op: Any) -> Any:
        return await adrive(op, lambda req: self.client.exec(self.sandbox_id, req), afiles_put(self.client, self.session, self.sandbox_id))

    async def run(
        self,
        command: str,
        *,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        stdin: bytes | None = None,
        cwd: str | None = None,
    ) -> ExecOutput:
        """Run a shell command on the sandbox itself (not in a container)."""
        return await self._drive(self.session.command_op(command, cwd=cwd or "/", env=env, timeout=timeout, stdin=stdin))

    async def put(self, path: str, data: bytes) -> None:
        err = await aupload(self.client, self.session, self.sandbox_id, path, data)
        if err is not None:
            raise Kosa8Error(f"could not write {path} in kosa8 sandbox {self.sandbox_id}: {err}")

    async def get(self, path: str, max_bytes: int | None = None) -> DownloadResult:
        return await adownload(self.client, self.session, self.sandbox_id, path, max_bytes=max_bytes)

    async def upload_tree(self, local_dir: str | os.PathLike[str], remote_dir: str, *, skip: Iterable[str] = SKIP_NAMES) -> None:
        """Copy a local directory's contents into remote_dir on the sandbox."""
        data = await asyncio.to_thread(_tar_paths, Path(local_dir), skip)
        if len(data) > MAX_UPLOAD_BYTES:
            raise ValueError(
                f"{local_dir} is {len(data) // (1024 * 1024)} MiB compressed; "
                f"the most kosa8 uploads is {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB"
            )
        archive = self.tmp_path("tree") + ".tar.gz"
        await self.put(archive, data)
        q = shlex.quote
        out = await self.run(
            f"mkdir -p {q(remote_dir)} && tar -xzf {q(archive)} -C {q(remote_dir)}; r=$?; rm -f {q(archive)}; exit $r", timeout=600
        )
        if out.exit_code != 0:
            raise Kosa8Error(f"could not unpack {local_dir} into {remote_dir}: {(out.stderr or out.stdout)[-1000:]}")

    async def download_tree(self, remote_dir: str, local_dir: str | os.PathLike[str]) -> None:
        """Copy remote_dir's contents on the sandbox into a local directory."""
        archive = self.tmp_path("tree") + ".tar.gz"
        q = shlex.quote
        out = await self.run(f"mkdir -p {q(os.path.dirname(archive))} && tar -czf {q(archive)} -C {q(remote_dir)} .", timeout=600)
        try:
            if out.exit_code != 0:
                raise Kosa8Error(f"could not pack {remote_dir}: {(out.stderr or out.stdout)[-1000:]}")
            got = await self.get(archive)
            if got.error is not None:
                raise Kosa8Error(f"could not download {remote_dir}: {got.error}")
            await asyncio.to_thread(_extract, got.content or b"", Path(local_dir))
        finally:
            await self.run(f"rm -f {q(archive)}", timeout=30)

    # Containers --------------------------------------------------------------

    @staticmethod
    def exec_command(
        container: str,
        argv: Sequence[str],
        *,
        user: str | None = None,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout: int | None = None,
        interactive: bool = True,
    ) -> str:
        """The ``docker exec`` command line for argv in a container."""
        parts = ["docker", "exec"]
        if interactive:
            parts.append("-i")
        if user is not None:
            parts += ["-u", str(user)]
        if cwd:
            parts += ["-w", cwd]
        for k, v in (env or {}).items():
            parts += ["-e", f"{k}={v}"]
        parts.append(container)
        if timeout:
            # Stop the command inside the container too, not only the docker client.
            parts += [
                "sh",
                "-c",
                'if command -v timeout >/dev/null 2>&1; then exec timeout -s KILL "$0" "$@"; fi; exec "$@"',
                str(int(timeout)),
            ]
        parts += list(argv)
        return shlex.join(parts)

    async def container_exec(
        self,
        container: str,
        argv: Sequence[str],
        *,
        user: str | None = None,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        stdin: bytes | None = None,
        timeout: float | None = None,
    ) -> ExecOutput:
        secs = int(-(-timeout // 1)) if timeout else None
        cmd = self.exec_command(container, argv, user=user, cwd=cwd, env=env, timeout=secs, interactive=stdin is not None)
        # The outer timeout (a few seconds later) is a backstop for the docker client.
        started = time.monotonic()
        out = await self.run(cmd, timeout=(secs + 5) if secs else None, stdin=stdin)
        if secs and out.exit_code in (124, 137) and time.monotonic() - started >= secs - 0.5:
            out.timed_out = True
        return out

    async def write_container_file(self, container: str, path: str, data: bytes, *, user: str | None = None) -> str | None:
        """Write a file in a container as user. Returns None or an error code
        (is_directory, permission_denied, invalid_path, or a description)."""
        tmp = self.tmp_path("put")
        await self.put(tmp, data)
        q = shlex.quote
        cmd = self.exec_command(container, ["sh", "-c", _WRITE_IN_CONTAINER, "sh", path], user=user)
        out = await self.run(f"{cmd} < {q(tmp)}; r=$?; rm -f {q(tmp)}; exit $r", timeout=600)
        if out.exit_code == 0:
            return None
        return _error_code(out.stderr) or f"write failed: {(out.stderr or out.stdout).strip()[-500:]}"

    async def read_container_file(
        self, container: str, path: str, *, user: str | None = None, max_bytes: int | None = None
    ) -> DownloadResult:
        """Read a file in a container as user."""
        tmp = self.tmp_path("get")
        q = shlex.quote
        cmd = self.exec_command(container, ["sh", "-c", _READ_IN_CONTAINER, "sh", path], user=user, interactive=False)
        out = await self.run(f"mkdir -p {q(os.path.dirname(tmp))} && {cmd} > {q(tmp)}", timeout=600)
        try:
            if out.exit_code != 0:
                return DownloadResult(None, _error_code(out.stderr) or f"read failed: {(out.stderr or out.stdout).strip()[-500:]}")
            return await self.get(tmp, max_bytes=max_bytes)
        finally:
            await self.run(f"rm -f {q(tmp)}", timeout=30)


def _extract(data: bytes, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        try:
            tar.extractall(target, filter="data")
        except TypeError:  # pragma: no cover - Python without extraction filters
            tar.extractall(target)
