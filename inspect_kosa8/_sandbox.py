"""kosa8 Cloud sandbox environment for Inspect AI."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import posixpath
import re
import shlex
from collections.abc import Awaitable
from contextvars import ContextVar
from dataclasses import dataclass, field
from logging import getLogger
from pathlib import Path
from typing import Any, Literal, TypeVar, overload

from inspect_ai.util import (
    ExecResult,
    OutputLimitExceededError,
    SandboxEnvironment,
    SandboxEnvironmentConfigType,
    SandboxEnvironmentLimits,
    sandboxenv,
    trace_message,
)
from inspect_ai.util._sandbox.compose import ComposeConfig, is_compose_yaml, is_dockerfile
from pydantic import BaseModel, ConfigDict

from inspect_kosa8._docker import (
    DOCKER_HOST_IMAGE,
    DOCKER_SIZES,
    IMAGE_SIZES,
    DockerVM,
    create_docker_sandbox,
)
from inspect_kosa8._kosa8 import (
    DEFAULT_WORKSPACE,
    AsyncKosa8Client,
    Kosa8Error,
    Kosa8TimeoutError,
    Op,
    SandboxSession,
    adownload,
    adrive,
    afiles_put,
    aupload,
)

try:  # inspect_ai >= 0.3.2xx
    from inspect_ai.util import SandboxUserUnsupportedError
except ImportError:  # pragma: no cover - older inspect_ai

    class SandboxUserUnsupportedError(RuntimeError):  # type: ignore[no-redef]
        pass


try:  # newer inspect_ai
    from inspect_ai.util import SandboxUnavailableError
except ImportError:  # pragma: no cover - older inspect_ai

    class SandboxUnavailableError(RuntimeError):  # type: ignore[no-redef]
        pass


logger = getLogger(__name__)

T = TypeVar("T")
TRACE = "kosa8"
_BASH_NAMES = ("bash", "/bin/bash", "/usr/bin/bash")
CREATE_ATTEMPTS = 5
_RETRYABLE_CREATE = {"no_capacity", "quota_exceeded"}
# Users a command may ask for when the image's default user is root.
_ROOT_NAMES = ("root", "0")
# Answers that mean the sandbox is gone or not running, not that the command failed.
_UNAVAILABLE = {"not_found", "not_running", "expired", "deleted"}


class Kosa8SandboxEnvironmentConfig(BaseModel):
    """Settings for the ``kosa8`` sandbox.

    Pass an instance as the sandbox config, for example
    ``sandbox=("kosa8", Kosa8SandboxEnvironmentConfig(template="python"))``,
    or the path to a YAML or JSON file with these fields.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    template: str = "python"
    """kosa8 Cloud template key (``GET /v1/templates``)."""
    region: str | None = None
    """Region id such as ``eu-hel1``; the org default when unset."""
    sleep_after_s: int | None = None
    """Idle seconds before the sandbox sleeps (0 = never)."""
    ttl_s: int | None = 4 * 3600
    """Seconds until kosa8 Cloud deletes the sandbox even if cleanup never runs."""
    workspace: str = DEFAULT_WORKSPACE
    """Per-sample working directory; relative paths resolve against it."""
    persist_dirs: tuple[str, ...] = ("/tmp", "/var/tmp")
    """Directories outside the workspace kept on the workspace disk between commands."""
    bash_fallback: bool = True
    """Run ``bash ...`` commands with /bin/sh when the image has no bash (Inspect's
    bash() and python() tools call ``bash --login -c``; Alpine images lack bash)."""
    shell: str = "auto"
    """Shell that runs each command: bash if the image has it, else /bin/sh."""
    stream: bool | None = None
    """None: streamed exec when the host offers it; False: buffered only; True: require streaming."""
    base_url: str | None = None
    """API address; defaults to KOSA8_CLOUD_URL or https://api.kosa8.com."""
    files_api: bool = True
    """Move files under /workspace through the files API (8 MiB per file); False sends every file through exec."""
    image: str | None = None
    """Boot each sample's sandbox from this image (its root filesystem), instead of a template.
    Every command runs in that one long-lived container."""
    compose: str | None = None
    """A compose file or Dockerfile: each sample runs its services with Docker inside its sandbox.
    Passing the path itself as the sandbox config does the same."""
    size: str | None = None
    """Sandbox size such as ``2x4`` for ``image`` and ``compose`` (default: 1x2 for an image, 2x4 for Docker)."""
    disk_gb: int | None = None
    """Data disk in GB for ``image`` and ``compose`` (default 32)."""
    internet: bool = True
    """``image`` and ``compose``: let the sandbox reach the internet. False shuts it off once
    the services are up (images are built and pulled first)."""
    prebuild: bool = True
    """``compose``: build the images and start the services once per task, save that sandbox as a
    snapshot, and start each sample from it (seconds instead of a build per sample)."""
    reuse_docker_base: bool = True
    """``compose``: start the build sandbox from a saved snapshot with dockerd running."""
    docker_host_image: str = DOCKER_HOST_IMAGE
    """``compose``: image of the sandbox that runs Docker (it needs dockerd and compose)."""
    build_timeout_s: int = 1800
    """``compose``: seconds ``docker compose build`` may take."""


def _load_config(config: SandboxEnvironmentConfigType | None) -> Kosa8SandboxEnvironmentConfig:
    if config is None:
        return Kosa8SandboxEnvironmentConfig()
    if isinstance(config, Kosa8SandboxEnvironmentConfig):
        return config
    if isinstance(config, ComposeConfig):
        return Kosa8SandboxEnvironmentConfig(compose="<ComposeConfig>")
    if isinstance(config, BaseModel):
        return Kosa8SandboxEnvironmentConfig.model_validate(config.model_dump())
    if isinstance(config, str):
        if is_dockerfile(config) or is_compose_yaml(config):
            if not Path(config).is_file():
                raise ValueError(f"compose file or Dockerfile not found: {config}")
            return Kosa8SandboxEnvironmentConfig(compose=config)
        path = Path(config)
        if not path.is_file():
            raise ValueError(f"kosa8 sandbox config file not found: {config}")
        text = path.read_text()
        if path.suffix.lower() == ".json":
            return Kosa8SandboxEnvironmentConfig.model_validate_json(text)
        import yaml  # inspect_ai depends on pyyaml

        return Kosa8SandboxEnvironmentConfig.model_validate(yaml.safe_load(text) or {})
    raise ValueError(f"Unsupported kosa8 sandbox config: {config!r}")


def _state_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return Path(base) / "inspect-kosa8" / "sandboxes"


def _remember(sandbox_id: str) -> None:
    try:
        d = _state_dir()
        d.mkdir(parents=True, exist_ok=True)
        (d / sandbox_id).touch()
    except OSError:
        pass


def _forget(sandbox_id: str) -> None:
    try:
        (_state_dir() / sandbox_id).unlink(missing_ok=True)
    except OSError:
        pass


def _remembered() -> list[str]:
    d = _state_dir()
    return sorted(p.name for p in d.iterdir()) if d.is_dir() else []


_running: ContextVar[list[str]] = ContextVar("kosa8_running_sandboxes")


def _running_list() -> list[str]:
    try:
        return _running.get()
    except LookupError:
        lst: list[str] = []
        _running.set(lst)
        return lst


# Docker (compose) mode ---------------------------------------------------------

#: Where a task's compose project is unpacked in the sandbox.
PROJECT_ROOT = "/workspace/.kosa8-project"
_COMPOSE_NAME = ".kosa8-compose.yaml"
#: Seconds `docker compose up --wait` may take when no service has a healthcheck.
COMPOSE_WAIT_S = 600
_METADATA_RE = re.compile(r"SAMPLE_METADATA_[A-Z0-9_]+")

# Inspect's compose for a lone Dockerfile (inspect_ai docker/config.py).
_DOCKERFILE_SERVICE: dict[str, Any] = {
    "command": "tail -f /dev/null",
    "init": True,
    "network_mode": "none",
    "stop_grace_period": "1s",
}


@dataclass(frozen=True)
class _Project:
    """A task's compose project, ready to upload: compose text with local build
    contexts rewritten to where they are in the sandbox."""

    compose_text: str
    upload_root: str | None
    project_dir: str
    #: Keys of sample metadata the compose file reads (SAMPLE_METADATA_*).
    metadata_keys: tuple[str, ...] = ()

    @property
    def key(self) -> str:
        return hashlib.sha256((self.compose_text + "\0" + (self.upload_root or "")).encode()).hexdigest()[:16]


def _is_remote_context(ctx: str) -> bool:
    return "://" in ctx or ctx.startswith("git@") or ctx.startswith("github.com/")


def _compose_project(config: SandboxEnvironmentConfigType | None, cfg: Kosa8SandboxEnvironmentConfig) -> _Project:
    """The compose project for a Dockerfile, a compose file or a ComposeConfig."""
    import yaml

    if isinstance(config, ComposeConfig):
        raw: dict[str, Any] = config.model_dump(by_alias=True, exclude_none=True)
        base = os.getcwd()
        text = json.dumps(raw)
    else:
        path = cfg.compose if cfg.compose and cfg.compose != "<ComposeConfig>" else config
        if not isinstance(path, str):
            raise ValueError(f"no compose file or Dockerfile in sandbox config {config!r}")
        path = os.path.abspath(path)
        base = os.path.dirname(path)
        text = Path(path).read_text()
        if is_dockerfile(path):
            raw = {"services": {"default": {"build": {"context": ".", "dockerfile": os.path.basename(path)}, **_DOCKERFILE_SERVICE}}}
        else:
            raw = yaml.safe_load(text) or {}
            if not isinstance(raw, dict) or not isinstance(raw.get("services"), dict) or not raw["services"]:
                raise ValueError(f"{path} has no services")
    # Every local build context, made absolute, decides what is uploaded.
    contexts: dict[str, str] = {}
    for name, svc in raw.get("services", {}).items():
        build = svc.get("build") if isinstance(svc, dict) else None
        if build is None:
            continue
        ctx = build if isinstance(build, str) else (build.get("context") or ".")
        if _is_remote_context(ctx):
            continue
        contexts[name] = os.path.normpath(os.path.join(base, ctx))
    # A ComposeConfig has no file: only its build contexts are uploaded.
    roots = list(contexts.values()) if isinstance(config, ComposeConfig) else [base, *contexts.values()]
    root = os.path.commonpath(roots) if roots else None
    if root is not None and (root == os.path.dirname(root) or root == os.path.expanduser("~")):
        raise ValueError(f"the compose project's files span {root}; keep the build contexts under one task directory")

    def remote(local: str) -> str:
        assert root is not None
        rel = os.path.relpath(local, root)
        return PROJECT_ROOT if rel == "." else posixpath.join(PROJECT_ROOT, *Path(rel).parts)

    for name, local in contexts.items():
        svc = raw["services"][name]
        if isinstance(svc["build"], str):
            svc["build"] = remote(local)
        else:
            svc["build"] = {**svc["build"], "context": remote(local)}
    project_dir = remote(base) if root is not None and not isinstance(config, ComposeConfig) else PROJECT_ROOT
    keys = tuple(sorted(set(_METADATA_RE.findall(text))))
    return _Project(compose_text=yaml.safe_dump(raw, sort_keys=False), upload_root=root, project_dir=project_dir, metadata_keys=keys)


def _metadata_env(project: _Project, metadata: dict[str, str]) -> dict[str, str]:
    env: dict[str, str] = {}
    for key, value in metadata.items():
        name = f"SAMPLE_METADATA_{str(key).replace(' ', '_').upper()}"
        if name in project.metadata_keys:
            env[name] = str(value)
    return env


def _compose_cmd(project: _Project, sub: list[str]) -> str:
    return shlex.join(
        ["docker", "compose", "-p", "k8", "--project-directory", project.project_dir, "-f", f"{PROJECT_ROOT}/{_COMPOSE_NAME}", *sub]
    )


def _up_command(project: _Project) -> list[str]:
    return ["up", "--detach", "--wait", "--wait-timeout", str(COMPOSE_WAIT_S)]


async def _upload_project(vm: DockerVM, project: _Project) -> None:
    if project.upload_root is not None:
        await vm.upload_tree(project.upload_root, PROJECT_ROOT)
    await vm.put(f"{PROJECT_ROOT}/{_COMPOSE_NAME}", project.compose_text.encode("utf-8"))


async def _compose(
    vm: DockerVM, project: _Project, sub: list[str], *, env: dict[str, str] | None = None, timeout: float | None = None
) -> Any:
    return await vm.run(_compose_cmd(project, sub), env=env, timeout=timeout)


async def _build_and_up(vm: DockerVM, project: _Project, cfg: Kosa8SandboxEnvironmentConfig, env: dict[str, str] | None = None) -> None:
    out = await _compose(vm, project, ["build"], env=env, timeout=cfg.build_timeout_s)
    if out.exit_code != 0:
        raise RuntimeError(f"docker compose build failed in kosa8 sandbox {vm.sandbox_id}:\n{(out.stdout + out.stderr)[-4000:]}")
    # As Inspect's docker sandbox: the result of `up --wait` is not checked (a
    # service that exits on purpose fails it); what runs is checked next.
    out = await _compose(vm, project, _up_command(project), env=env, timeout=COMPOSE_WAIT_S + 60)
    if out.exit_code != 0:
        logger.info(f"kosa8: docker compose up answered {out.exit_code}: {(out.stdout + out.stderr)[-2000:]}")


@dataclass
class _Service:
    name: str
    container: str
    default: bool


async def _running_services(vm: DockerVM, project: _Project) -> list[_Service]:
    out = await _compose(vm, project, ["ps", "--all", "--format", "json"], timeout=120)
    if out.exit_code != 0:
        raise RuntimeError(f"docker compose ps failed: {(out.stdout + out.stderr)[-2000:]}")
    import yaml

    raw = yaml.safe_load(project.compose_text) or {}
    defined = raw.get("services", {})
    rows: list[dict[str, Any]] = []
    text = out.stdout.strip()
    if text.startswith("["):
        rows = json.loads(text)
    else:
        rows = [json.loads(line) for line in text.splitlines() if line.strip().startswith("{")]
    found: list[_Service] = []
    for row in rows:
        name = row.get("Service")
        if row.get("State") != "running" or name not in defined:
            continue
        svc = defined.get(name) or {}
        found.append(_Service(name=name, container=str(row.get("ID") or row.get("Name")), default=bool(svc.get("x-default"))))
    order = list(defined)
    found.sort(key=lambda x: order.index(x.name))
    return found


def _pick_default(services: list[_Service]) -> str:
    for s in services:
        if s.default:
            return s.name
    for s in services:
        if s.name == "default":
            return s.name
    raise RuntimeError("No 'default' service found in the compose file. Name a service 'default' or add 'x-default: true' to one of them.")


@dataclass
class _TaskBuild:
    """A task's prebuilt compose project: a snapshot its samples start from."""

    project: _Project
    snapshot_id: str | None = None
    up: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_task_builds: dict[str, _TaskBuild] = {}


def _task_key(config: SandboxEnvironmentConfigType | None) -> str:
    """The key of a config's prebuilt project. Not the task name: Inspect
    calls task_init with "startup" and task_cleanup with "shutdown"."""
    if isinstance(config, BaseModel):
        return config.model_dump_json()
    if isinstance(config, str):
        return os.path.abspath(config) if os.path.exists(config) else config
    return repr(config)


def _egress(cfg: Kosa8SandboxEnvironmentConfig) -> dict[str, Any]:
    return {"internet": bool(cfg.internet)}


def _sandbox_name(task_name: str) -> str:
    name = "".join(c if c.isalnum() or c in "._-" else "-" for c in f"inspect-{task_name}")[:64].strip("-.")
    return name or "inspect"


@dataclass
class _DockerTarget:
    vm: DockerVM
    service: str
    container: str
    working_dir: str


@sandboxenv(name="kosa8")
class Kosa8SandboxEnvironment(SandboxEnvironment):
    """A kosa8 Cloud sandbox for each Inspect sample.

    Each sample gets its own kosa8 Cloud sandbox, created from a template and
    deleted when the sample ends. ``exec``, ``read_file`` and ``write_file``
    go through the kosa8 Cloud exec API; see the package README for how files
    and long commands are handled.
    """

    def __init__(
        self, sandbox_id: str, client: AsyncKosa8Client, config: Kosa8SandboxEnvironmentConfig, docker: _DockerTarget | None = None
    ) -> None:
        super().__init__()
        self.sandbox_id = sandbox_id
        self.client = client
        self.config = config
        # An image sandbox is one long-lived container: nothing to keep on the workspace disk.
        persist = () if config.image else config.persist_dirs
        self.session = SandboxSession(workspace=config.workspace, persist_dirs=persist, shell=config.shell)
        # The default user's uid, read on the first request for another user.
        self._default_uid: int | None = None
        #: Docker (compose) mode: the service's container in the sandbox.
        self.docker = docker

    @property
    def service(self) -> str | None:
        """The compose service this environment runs commands in (compose mode)."""
        return self.docker.service if self.docker else None

    # Lifecycle ---------------------------------------------------------------

    @classmethod
    def config_files(cls) -> list[str]:
        return ["compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml", "Dockerfile"]

    @classmethod
    def is_docker_compatible(cls) -> bool:
        return True

    @classmethod
    def default_concurrency(cls) -> int | None:
        # kosa8 Cloud limits how many sandboxes an org runs at once; set
        # --max-sandboxes (or KOSA8_MAX_SANDBOXES) to your org's limit.
        try:
            return int(os.environ.get("KOSA8_MAX_SANDBOXES", "10"))
        except ValueError:
            return 10

    @classmethod
    def config_deserialize(cls, config: dict) -> BaseModel:  # type: ignore[type-arg]
        return Kosa8SandboxEnvironmentConfig(**config)

    @classmethod
    async def task_init(cls, task_name: str, config: SandboxEnvironmentConfigType | None) -> None:
        cfg = _load_config(config)  # fail fast on a bad config
        _running.set([])
        if not cfg.compose:
            return
        project = _compose_project(config, cfg)
        key = _task_key(config)
        build = _task_builds.setdefault(key, _TaskBuild(project=project))
        if not cfg.prebuild:
            return
        async with build.lock:
            if build.snapshot_id is not None:
                return
            await _prebuild(task_name, cfg, build)

    @classmethod
    async def sample_init(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        metadata: dict[str, str],
    ) -> dict[str, SandboxEnvironment]:
        cfg = _load_config(config)
        if cfg.compose:
            return await cls._sample_init_compose(task_name, config, cfg, metadata)
        client = _make_client(cfg)
        box = await _create_with_retry(client, cfg)
        sandbox_id = box["id"]
        _remember(sandbox_id)
        _running_list().append(sandbox_id)
        trace_message(logger, TRACE, f"created kosa8 sandbox {sandbox_id} for task {task_name}")
        env = cls(sandbox_id, client, cfg)
        try:
            if cfg.workspace != DEFAULT_WORKSPACE:
                r = await env.exec(["mkdir", "-p", cfg.workspace], cwd="/")
                if not r.success:
                    raise RuntimeError(f"could not create the workspace {cfg.workspace}: {r.stderr}")
        except BaseException:
            await _delete_quietly(client, sandbox_id)
            raise
        return {"default": env}

    @classmethod
    async def _sample_init_compose(
        cls, task_name: str, config: SandboxEnvironmentConfigType | None, cfg: Kosa8SandboxEnvironmentConfig, metadata: dict[str, str]
    ) -> dict[str, SandboxEnvironment]:
        key = _task_key(config)
        build = _task_builds.get(key) or _task_builds.setdefault(key, _TaskBuild(project=_compose_project(config, cfg)))
        project = build.project
        env = _metadata_env(project, metadata)
        client = _make_client(cfg)
        try:
            if build.snapshot_id is not None:
                box = await _create_with_retry(
                    client, cfg, snapshot=build.snapshot_id, egress={"internet": True}, name=_sandbox_name(task_name), wait_s=900.0
                )
                vm = DockerVM(client, box["id"], cfg.workspace)
            else:
                box, vm = await create_docker_sandbox(
                    client,
                    size=cfg.size or DOCKER_SIZES[0],
                    image=cfg.docker_host_image,
                    region=cfg.region,
                    ttl_s=cfg.ttl_s,
                    sleep_after_s=cfg.sleep_after_s,
                    name=_sandbox_name(task_name),
                    reuse_base=cfg.reuse_docker_base,
                    disk_gb=cfg.disk_gb,
                    workspace=cfg.workspace,
                )
        except BaseException:
            await client.aclose()
            raise
        sandbox_id = box["id"]
        _remember(sandbox_id)
        _running_list().append(sandbox_id)
        trace_message(logger, TRACE, f"created kosa8 sandbox {sandbox_id} (compose) for task {task_name}")
        try:
            if build.snapshot_id is None:
                await _upload_project(vm, project)
            if not build.up:
                await _build_and_up(vm, project, cfg, env)
            services = await _running_services(vm, project)
            if not services:
                raise RuntimeError(f"No compose services are running in kosa8 sandbox {sandbox_id}.")
            default = _pick_default(services)
            if not cfg.internet:
                await client.set_egress(sandbox_id, {"internet": False})
            envs: dict[str, SandboxEnvironment] = {}
            for svc in services:
                wd = await vm.run(shlex.join(["docker", "inspect", "-f", "{{.Config.WorkingDir}}", svc.container]), timeout=60)
                working_dir = (wd.stdout.strip() if wd.exit_code == 0 else "") or "/"
                envs[svc.name] = cls(sandbox_id, client, cfg, _DockerTarget(vm, svc.name, svc.container, working_dir))
            return {default: envs.pop(default), **envs}
        except BaseException:
            await _delete_quietly(client, sandbox_id)
            await client.aclose()
            raise

    @classmethod
    async def sample_cleanup(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        environments: dict[str, SandboxEnvironment],
        interrupted: bool,
    ) -> None:
        if interrupted:
            return  # task_cleanup deletes them
        seen: set[str] = set()
        for env in environments.values():
            k = env.as_type(Kosa8SandboxEnvironment)
            if k.sandbox_id in seen:
                continue  # compose services share one sandbox
            seen.add(k.sandbox_id)
            await _delete_quietly(k.client, k.sandbox_id)
            running = _running_list()
            if k.sandbox_id in running:
                running.remove(k.sandbox_id)
            await k.client.aclose()

    @classmethod
    async def task_cleanup(cls, task_name: str, config: SandboxEnvironmentConfigType | None, cleanup: bool) -> None:
        cfg = _load_config(config)
        build = _task_builds.pop(_task_key(config), None)
        if build is not None and build.snapshot_id is not None:
            if cleanup:
                async with _make_client(cfg) as client:
                    await _delete_snapshot_quietly(client, build.snapshot_id)
            else:
                print(f"kosa8 snapshot of the task's built services kept: {build.snapshot_id}")
        running = list(_running_list())
        if not running:
            return
        if not cleanup:
            print("kosa8 sandboxes left running (--no-sandbox-cleanup):")
            for sid in running:
                print(f"  {sid}")
            print("Delete them with: inspect sandbox cleanup kosa8 <id>   (or without an id for all of them)")
            return
        async with _make_client(cfg) as client:
            for sid in running:
                await _delete_quietly(client, sid)
        _running.set([])

    @classmethod
    async def cli_cleanup(cls, id: str | None) -> None:
        ids = [id] if id else _remembered()
        if not ids:
            print("No kosa8 sandboxes recorded by inspect-kosa8 on this machine.")
            return
        async with _make_client(Kosa8SandboxEnvironmentConfig()) as client:
            for sid in ids:
                if sid.startswith("snap_"):
                    await _delete_snapshot_quietly(client, sid)
                else:
                    await _delete_quietly(client, sid)
                print(f"deleted {sid}")

    # Instance methods --------------------------------------------------------

    async def _default_is_root(self) -> bool:
        if self._default_uid is None:
            out = await self._send(self.session.command_op("id -u", cwd="/"))
            try:
                self._default_uid = int(out.stdout.strip())
            except ValueError:
                self._default_uid = -1
        return self._default_uid == 0

    async def _check_user(self, user: str | None, *, switch: bool = False) -> None:
        """Template and image sandboxes run commands as the image's default
        user. ``root`` (or ``0``) is accepted when that user is root; with
        ``switch`` (exec) so is any user, when the default is root (the
        command runs through runuser/su). Compose services take any user."""
        if user is None or self.docker is not None:
            return
        if (user in _ROOT_NAMES or switch) and await self._default_is_root():
            return
        raise SandboxUserUnsupportedError(f"the kosa8 sandbox runs commands as the image's default user and cannot run as {user!r}")

    async def _send(self, op: Op[T]) -> T:
        """Drive an exec operation, turning a gone or stopped sandbox into SandboxUnavailableError."""
        try:
            return await adrive(
                op, lambda req: self.client.exec(self.sandbox_id, req), afiles_put(self.client, self.session, self.sandbox_id)
            )
        except Kosa8TimeoutError:
            raise
        except Kosa8Error as e:
            if e.code in _UNAVAILABLE or e.status in (404, 410):
                raise SandboxUnavailableError(f"kosa8 sandbox {self.sandbox_id} is not available: {e}") from e
            raise

    def _abs(self, file: str) -> str:
        if self.docker is not None:
            return file if file.startswith("/") else posixpath.join(self.docker.working_dir, file)
        return file if file.startswith("/") else f"{self.config.workspace.rstrip('/')}/{file}"

    async def exec(
        self,
        cmd: list[str],
        input: str | bytes | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        user: str | None = None,
        timeout: int | None = None,
        timeout_retry: bool = True,
        concurrency: bool = True,
    ) -> ExecResult[str]:
        await self._check_user(user, switch=True)
        if not cmd:
            raise ValueError("cmd must not be empty")
        stdin = input.encode("utf-8") if isinstance(input, str) else input
        try:
            if self.docker is not None:
                d = self.docker
                workdir = d.working_dir if cwd is None else self._abs(cwd)
                out = await self._files(
                    d.vm.container_exec(d.container, cmd, user=user, cwd=workdir, env=env, stdin=stdin, timeout=timeout)
                )
            else:
                command = "exec " + shlex.join(cmd)
                if self.config.bash_fallback and cmd[0] in _BASH_NAMES:
                    command = f"if command -v bash >/dev/null 2>&1; then {command}; else exec {shlex.join(['/bin/sh', *cmd[1:]])}; fi"
                if user is not None and user not in _ROOT_NAMES:
                    command = _as_user(command, user)
                out = await self._send(self.session.command_op(command, cwd=cwd, env=env, timeout=timeout, stdin=stdin))
        except Kosa8TimeoutError as e:
            raise TimeoutError(f"kosa8 sandbox command timed out: {e}") from e
        if out.timed_out:
            raise TimeoutError(f"Command timed out after {timeout} seconds")
        limit = SandboxEnvironmentLimits.MAX_EXEC_OUTPUT_SIZE
        for stream in (out.stdout, out.stderr):
            if len(stream.encode("utf-8")) > limit:
                raise OutputLimitExceededError(
                    limit_str=SandboxEnvironmentLimits.MAX_EXEC_OUTPUT_SIZE_STR,
                    truncated_output=stream[-limit:],
                )
        rc = out.exit_code if out.exit_code is not None else 1
        if rc == 126 and "permission denied" in out.stderr.lower():
            raise PermissionError(f"Permission denied running {cmd[0]}: {out.stderr.strip()}")
        return ExecResult(success=rc == 0, returncode=rc, stdout=out.stdout, stderr=out.stderr)

    async def write_file(self, file: str, contents: str | bytes, *, user: str | None = None) -> None:
        await self._check_user(user)
        path = self._abs(file)
        data = contents.encode("utf-8") if isinstance(contents, str) else contents
        if self.docker is not None:
            err = await self._files(self.docker.vm.write_container_file(self.docker.container, path, data, user=user))
        else:
            err = await self._files(aupload(self.client, self.session, self.sandbox_id, path, data))
        if err is None:
            return
        if err == "is_directory":
            raise IsADirectoryError(f"Is a directory: {file}")
        if err == "permission_denied":
            raise PermissionError(f"Permission denied: {file}")
        if err == "invalid_path":
            raise NotADirectoryError(f"A parent of {file} is not a directory")
        raise RuntimeError(f"kosa8 sandbox could not write {file}: {err}")

    @overload
    async def read_file(self, file: str, text: Literal[True] = True, *, user: str | None = None) -> str: ...

    @overload
    async def read_file(self, file: str, text: Literal[False], *, user: str | None = None) -> bytes: ...

    async def read_file(self, file: str, text: bool = True, *, user: str | None = None) -> str | bytes:
        await self._check_user(user)
        path = self._abs(file)
        limit = SandboxEnvironmentLimits.MAX_READ_FILE_SIZE
        if self.docker is not None:
            got = await self._files(self.docker.vm.read_container_file(self.docker.container, path, user=user, max_bytes=limit))
        else:
            got = await self._files(adownload(self.client, self.session, self.sandbox_id, path, max_bytes=limit))
        if got.error is not None:
            if got.error == "file_not_found":
                raise FileNotFoundError(f"No such file: {file}")
            if got.error == "is_directory":
                raise IsADirectoryError(f"Is a directory: {file}")
            if got.error == "permission_denied":
                raise PermissionError(f"Permission denied: {file}")
            if got.error == "too_large":
                raise OutputLimitExceededError(limit_str=SandboxEnvironmentLimits.MAX_READ_FILE_SIZE_STR, truncated_output=None)
            raise RuntimeError(f"kosa8 sandbox could not read {file}: {got.error}")
        data = got.content or b""
        # Text keeps newlines as they are (like open(newline="")).
        return data.decode("utf-8") if text else data

    async def _files(self, coro: Awaitable[T]) -> T:
        try:
            return await coro
        except Kosa8TimeoutError as e:
            raise TimeoutError(f"kosa8 sandbox file transfer timed out: {e}") from e
        except Kosa8Error as e:
            if e.code in _UNAVAILABLE or e.status in (404, 410):
                raise SandboxUnavailableError(f"kosa8 sandbox {self.sandbox_id} is not available: {e}") from e
            raise


def _make_client(cfg: Kosa8SandboxEnvironmentConfig) -> AsyncKosa8Client:
    """The API client for a config (tests replace this)."""
    return AsyncKosa8Client(base_url=cfg.base_url, stream=cfg.stream, files_api=None if cfg.files_api else False)


def _create_fields(cfg: Kosa8SandboxEnvironmentConfig) -> dict[str, Any]:
    """Create fields for a template or image sample."""
    if cfg.image:
        return {
            "image": cfg.image,
            "size": cfg.size or IMAGE_SIZES[0],
            "persistent": True,
            "disk_gb": cfg.disk_gb,
            "egress": _egress(cfg),
            "region": cfg.region,
            "wait_s": 900.0,
        }
    return {"template": cfg.template, "region": cfg.region}


async def _create_with_retry(client: AsyncKosa8Client, cfg: Kosa8SandboxEnvironmentConfig, **fields: Any) -> dict:  # type: ignore[type-arg]
    delay = 2.0
    fields = fields or _create_fields(cfg)
    for attempt in range(1, CREATE_ATTEMPTS + 1):
        try:
            return await client.create_sandbox(sleep_after_s=cfg.sleep_after_s, ttl_s=cfg.ttl_s, **fields)
        except Kosa8Error as e:
            if e.code not in _RETRYABLE_CREATE or attempt == CREATE_ATTEMPTS:
                raise
            trace_message(logger, TRACE, f"kosa8 create answered {e.code}; retrying in {delay:.0f} s")
            await asyncio.sleep(delay)
            delay *= 2
    raise AssertionError("unreachable")


async def _delete_quietly(client: AsyncKosa8Client, sandbox_id: str) -> None:
    try:
        await client.delete_sandbox(sandbox_id)
    except Kosa8Error as e:
        logger.warning(f"could not delete kosa8 sandbox {sandbox_id}: {e}")
        return
    _forget(sandbox_id)


async def _delete_snapshot_quietly(client: AsyncKosa8Client, snapshot_id: str) -> None:
    try:
        await client.delete_snapshot(snapshot_id)
    except Kosa8Error as e:
        logger.warning(f"could not delete kosa8 snapshot {snapshot_id}: {e}")
        return
    _forget(snapshot_id)


async def _prebuild(task_name: str, cfg: Kosa8SandboxEnvironmentConfig, build: _TaskBuild) -> None:
    """Build the task's images (and start its services, unless the compose
    file reads sample metadata) in one sandbox, and save it as a snapshot."""
    project = build.project
    async with _make_client(cfg) as client:
        box, vm = await create_docker_sandbox(
            client,
            size=cfg.size or DOCKER_SIZES[0],
            image=cfg.docker_host_image,
            region=cfg.region,
            ttl_s=7200,
            name=_sandbox_name(f"{task_name}-build"),
            reuse_base=cfg.reuse_docker_base,
            disk_gb=cfg.disk_gb,
            workspace=cfg.workspace,
        )
        sid = box["id"]
        _remember(sid)
        try:
            await _upload_project(vm, project)
            up = not project.metadata_keys
            if up:
                await _build_and_up(vm, project, cfg)
                if not await _running_services(vm, project):
                    raise RuntimeError("No compose services are running after docker compose up.")
            else:
                out = await _compose(vm, project, ["build"], timeout=cfg.build_timeout_s)
                if out.exit_code != 0:
                    raise RuntimeError(f"docker compose build failed:\n{(out.stdout + out.stderr)[-4000:]}")
            try:
                snap = await client.create_snapshot(sid, f"inspect-{project.key}")
            except Kosa8Error as e:
                # No snapshots here (plan or host): each sample builds its own.
                logger.warning(f"kosa8: could not save the built services ({e}); each sample will build them")
                return
            build.snapshot_id = str(snap["id"])
            build.up = up
            _remember(build.snapshot_id)
            trace_message(logger, TRACE, f"kosa8 snapshot {build.snapshot_id} holds task {task_name}'s built services")
        finally:
            await _delete_quietly(client, sid)


def _as_user(command: str, user: str) -> str:
    """Run a shell command as another user from a root shell."""
    u = shlex.quote(user)
    c = shlex.quote(command)
    if user.isdigit():
        return f"exec setpriv --reuid={u} --regid=$(id -g {u} 2>/dev/null || echo {u}) --init-groups sh -c {c}"
    return f"if command -v runuser >/dev/null 2>&1; then exec runuser -u {u} -- sh -c {c}; else exec su -s /bin/sh {u} -c {c}; fi"
