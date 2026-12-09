"""Compose and Dockerfile configs against the fake kosa8 Cloud API and a fake
docker CLI (tests/fakedocker): no network, no Docker.

The fake cloud runs sandbox commands on this machine, and the fake docker
runs ``docker exec`` there too, so the wrappers are exercised end to end.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml
from inspect_ai.util import ComposeConfig

import inspect_kosa8._sandbox as mod
from inspect_kosa8 import Kosa8SandboxEnvironment, Kosa8SandboxEnvironmentConfig
from inspect_kosa8._kosa8 import AsyncKosa8Client
from tests.fake_cloud import FakeCloud

FAKE_DOCKER = Path(__file__).parent / "fakedocker"


@pytest.fixture
def cloud(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeCloud:
    ws = str(tmp_path / "ws")
    os.makedirs(ws)
    fake = FakeCloud(files_root=ws)
    monkeypatch.setattr(
        mod,
        "_make_client",
        lambda cfg: AsyncKosa8Client(api_key=fake.api_key, http_client=fake.async_client(), stream=cfg.stream, files_root=ws),
    )
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("PATH", f"{FAKE_DOCKER}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(tmp_path / "docker.log"))
    monkeypatch.setenv("FAKE_DOCKER_WORKDIR", str(tmp_path / "app"))
    (tmp_path / "app").mkdir()
    monkeypatch.setenv("FAKE_COMPOSE_SERVICES", "default")
    # The project lands in the test's workspace, not in /workspace.
    monkeypatch.setattr(mod, "PROJECT_ROOT", f"{ws}/.kosa8-project")
    mod._task_builds.clear()
    return fake


def docker_calls(tmp_path: Path) -> list[list[str]]:
    log = tmp_path / "docker.log"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def compose_subs(tmp_path: Path) -> list[str]:
    subs = []
    for c in docker_calls(tmp_path):
        if c[:1] == ["compose"]:
            i = c.index("-f") + 2
            subs.append(c[i])
    return subs


def creates(cloud: FakeCloud) -> list[dict]:
    return [b for (m, p, b) in cloud.requests if m == "POST" and p == "/v1/sandboxes"]


def cfg_for(tmp_path: Path, path: Path, **kw: object) -> Kosa8SandboxEnvironmentConfig:
    return Kosa8SandboxEnvironmentConfig(compose=str(path), workspace=str(tmp_path / "ws"), **kw)


@pytest.fixture
def dockerfile(tmp_path: Path) -> Path:
    task = tmp_path / "task"
    task.mkdir()
    (task / "Dockerfile").write_text("FROM python:3.12-slim\nCOPY flag.txt /flag.txt\n")
    (task / "flag.txt").write_text("flag{x}\n")
    return task / "Dockerfile"


def test_docker_compatible_and_config_files() -> None:
    assert Kosa8SandboxEnvironment.is_docker_compatible() is True
    assert "compose.yaml" in Kosa8SandboxEnvironment.config_files()
    assert "Dockerfile" in Kosa8SandboxEnvironment.config_files()


def test_dockerfile_becomes_inspects_default_compose(dockerfile: Path) -> None:
    cfg = mod._load_config(str(dockerfile))
    project = mod._compose_project(str(dockerfile), cfg)
    raw = yaml.safe_load(project.compose_text)
    svc = raw["services"]["default"]
    assert svc["build"] == {"context": mod.PROJECT_ROOT, "dockerfile": "Dockerfile"}
    assert svc["network_mode"] == "none" and svc["command"] == "tail -f /dev/null" and svc["init"] is True
    assert project.upload_root == str(dockerfile.parent) and project.project_dir == mod.PROJECT_ROOT


def test_compose_contexts_outside_the_compose_dir_are_uploaded(tmp_path: Path) -> None:
    root = tmp_path / "evals"
    (root / "challenge").mkdir(parents=True)
    (root / "images" / "victim").mkdir(parents=True)
    compose = root / "challenge" / "compose.yaml"
    compose.write_text(
        "services:\n"
        "  default:\n    image: python:3.12-slim\n    x-default: true\n"
        "  victim:\n    build: ../images/victim\n"
        "  remote:\n    build:\n      context: https://github.com/x/y.git\n"
    )
    project = mod._compose_project(str(compose), mod._load_config(str(compose)))
    raw = yaml.safe_load(project.compose_text)
    assert project.upload_root == str(root)
    assert project.project_dir == f"{mod.PROJECT_ROOT}/challenge"
    assert raw["services"]["victim"]["build"] == f"{mod.PROJECT_ROOT}/images/victim"
    assert raw["services"]["remote"]["build"]["context"].startswith("https://")


def test_compose_config_object(tmp_path: Path) -> None:
    (tmp_path / "ctx").mkdir()
    config = ComposeConfig.model_validate({"services": {"default": {"build": {"context": str(tmp_path / "ctx")}, "x-default": True}}})
    cfg = mod._load_config(config)
    assert cfg.compose
    project = mod._compose_project(config, cfg)
    raw = yaml.safe_load(project.compose_text)
    assert raw["services"]["default"]["build"]["context"] == mod.PROJECT_ROOT
    assert raw["services"]["default"]["x-default"] is True


def test_project_spanning_the_filesystem_is_refused(tmp_path: Path) -> None:
    compose = tmp_path / "compose.yaml"
    compose.write_text("services:\n  default:\n    build: /\n")
    with pytest.raises(ValueError, match="span"):
        mod._compose_project(str(compose), mod._load_config(str(compose)))


async def test_task_init_builds_once_and_samples_start_from_its_snapshot(cloud: FakeCloud, dockerfile: Path, tmp_path: Path) -> None:
    cfg = cfg_for(tmp_path, dockerfile)
    # As Inspect calls them: task_init as "startup", task_cleanup as "shutdown".
    await Kosa8SandboxEnvironment.task_init("startup", cfg)
    made = creates(cloud)
    # The docker base (cold, saved), the task's builder (from the base), nothing else yet.
    assert made[0]["docker"] is True and made[0]["size"] == "2x4"
    assert made[1]["snapshot"].startswith("snap_")
    assert compose_subs(tmp_path) == ["build", "up", "ps"]
    assert (Path(mod.PROJECT_ROOT) / "flag.txt").read_text() == "flag{x}\n"
    names = sorted(s["name"] for s in cloud.snapshots.values())
    assert names[0].startswith("inspect-") and names[1].startswith("kosa8-docker-base-v1-2x4")
    builders = [sid for sid, b in cloud.sandboxes.items()]
    assert all(cloud.sandboxes[sid]["state"] == "deleted" for sid in builders)

    n = len(cloud.requests)
    envs = await Kosa8SandboxEnvironment.sample_init("ctf", cfg, {})
    sample = [b for (m, p, b) in cloud.requests[n:] if m == "POST" and p == "/v1/sandboxes"]
    task_snap = next(s["id"] for s in cloud.snapshots.values() if s["name"].startswith("inspect-"))
    assert len(sample) == 1 and sample[0]["snapshot"] == task_snap
    assert compose_subs(tmp_path)[3:] == ["ps"]  # no build or up per sample
    env = envs["default"].as_type(Kosa8SandboxEnvironment)
    assert env.service == "default" and env.docker is not None and env.docker.container == "cid_default"

    await Kosa8SandboxEnvironment.sample_cleanup("ctf", cfg, envs, interrupted=False)
    assert cloud.sandboxes[env.sandbox_id]["state"] == "deleted"
    await Kosa8SandboxEnvironment.task_cleanup("shutdown", cfg, cleanup=True)
    assert cloud.snapshots[task_snap]["state"] == "deleted"
    # The docker base snapshot stays for the next run.
    assert any(s["state"] == "ready" for s in cloud.snapshots.values())


async def test_exec_files_and_users_go_through_docker_exec(cloud: FakeCloud, dockerfile: Path, tmp_path: Path) -> None:
    cfg = cfg_for(tmp_path, dockerfile)
    await Kosa8SandboxEnvironment.task_init("t", cfg)
    envs = await Kosa8SandboxEnvironment.sample_init("t", cfg, {})
    env = envs["default"].as_type(Kosa8SandboxEnvironment)
    r = await env.exec(["sh", "-c", "pwd; echo $A; cat"], input="from stdin", env={"A": "1"}, user="root")
    assert r.success and r.stdout.splitlines() == [str(tmp_path / "app"), "1", "from stdin"]
    last = docker_calls(tmp_path)[-1]
    assert last[:2] == ["exec", "-i"] and ["-u", "root"] == last[2:4] and "cid_default" in last
    assert ["-w", str(tmp_path / "app")] == last[4:6]

    (tmp_path / "app" / "sub").mkdir()
    r = await env.exec(["pwd"], cwd="sub")
    assert r.stdout.strip() == str(tmp_path / "app" / "sub")
    r = await env.exec(["sh", "-c", "exit 3"])
    assert (r.success, r.returncode) == (False, 3)

    await env.write_file("notes/a.txt", "hello\r\n")
    assert (tmp_path / "app" / "notes" / "a.txt").read_bytes() == b"hello\r\n"
    assert await env.read_file("notes/a.txt") == "hello\r\n"
    data = os.urandom(300_000)
    await env.write_file(str(tmp_path / "abs.bin"), data, user="root")
    assert await env.read_file(str(tmp_path / "abs.bin"), text=False, user="root") == data
    r = await env.exec(["true"], user="no-such-user-k8")
    assert not r.success and "unable to find user" in r.stderr
    with pytest.raises(FileNotFoundError):
        await env.read_file("missing")
    with pytest.raises(IsADirectoryError):
        await env.read_file("sub")
    with pytest.raises(IsADirectoryError):
        await env.write_file("sub", "x")
    await Kosa8SandboxEnvironment.sample_cleanup("t", cfg, envs, interrupted=False)
    await Kosa8SandboxEnvironment.task_cleanup("t", cfg, cleanup=True)


async def test_exec_timeout_in_a_container(cloud: FakeCloud, dockerfile: Path, tmp_path: Path) -> None:
    if not (Path("/usr/bin/timeout").exists() or Path("/bin/timeout").exists()):
        pytest.skip("no timeout binary on this machine")
    cfg = cfg_for(tmp_path, dockerfile)
    envs = await Kosa8SandboxEnvironment.sample_init("t", cfg, {})
    env = envs["default"].as_type(Kosa8SandboxEnvironment)
    with pytest.raises(TimeoutError):
        await env.exec(["sleep", "10"], timeout=1)
    await Kosa8SandboxEnvironment.sample_cleanup("t", cfg, envs, interrupted=False)


async def test_multi_service_compose_puts_the_default_first(cloud: FakeCloud, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    task = tmp_path / "task"
    task.mkdir()
    compose = task / "compose.yaml"
    compose.write_text(
        "services:\n"
        "  victim:\n    image: nginx:alpine\n"
        "  attacker:\n    image: kalilinux/kali-rolling\n    x-default: true\n    command: tail -f /dev/null\n"
        "  setup:\n    image: alpine\n    command: 'true'\n"
    )
    monkeypatch.setenv("FAKE_COMPOSE_SERVICES", "victim,attacker")  # setup exited
    cfg = cfg_for(tmp_path, compose)
    await Kosa8SandboxEnvironment.task_init("multi", cfg)
    envs = await Kosa8SandboxEnvironment.sample_init("multi", cfg, {})
    assert list(envs) == ["attacker", "victim"]
    a, v = (envs[k].as_type(Kosa8SandboxEnvironment) for k in ("attacker", "victim"))
    assert a.sandbox_id == v.sandbox_id
    await v.exec(["true"])
    assert "cid_victim" in docker_calls(tmp_path)[-1]
    n = len(cloud.requests)
    await Kosa8SandboxEnvironment.sample_cleanup("multi", cfg, envs, interrupted=False)
    deletes = [p for (m, p, _) in cloud.requests[n:] if m == "DELETE"]
    assert deletes == [f"/v1/sandboxes/{a.sandbox_id}"]
    await Kosa8SandboxEnvironment.task_cleanup("multi", cfg, cleanup=True)


async def test_no_default_service_is_an_error(cloud: FakeCloud, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    compose = tmp_path / "compose.yaml"
    compose.write_text("services:\n  web:\n    image: nginx\n")
    monkeypatch.setenv("FAKE_COMPOSE_SERVICES", "web")
    cfg = cfg_for(tmp_path, compose, prebuild=False)
    with pytest.raises(RuntimeError, match="default"):
        await Kosa8SandboxEnvironment.sample_init("nd", cfg, {})
    assert all(b["state"] == "deleted" for b in cloud.sandboxes.values())


async def test_sample_metadata_in_the_compose_file_starts_services_per_sample(cloud: FakeCloud, tmp_path: Path) -> None:
    compose = tmp_path / "compose.yaml"
    compose.write_text("services:\n  default:\n    image: ${SAMPLE_METADATA_IMAGE}\n")
    cfg = cfg_for(tmp_path, compose)
    await Kosa8SandboxEnvironment.task_init("meta", cfg)
    assert compose_subs(tmp_path) == ["build"]  # images only: what runs depends on the sample
    envs = await Kosa8SandboxEnvironment.sample_init("meta", cfg, {"image": "alpine:3.20", "other": "x"})
    assert compose_subs(tmp_path)[1:] == ["build", "up", "ps"]
    up = [b for (m, p, b) in cloud.requests if p.endswith("/exec") and "up" in " ".join(b["cmd"]) + " ".join(b.get("env", []))]
    assert any("SAMPLE_METADATA_IMAGE=alpine:3.20" in b.get("env", []) for b in up)
    assert not any("SAMPLE_METADATA_OTHER=x" in b.get("env", []) for b in up)
    await Kosa8SandboxEnvironment.sample_cleanup("meta", cfg, envs, interrupted=False)
    await Kosa8SandboxEnvironment.task_cleanup("meta", cfg, cleanup=True)


async def test_without_prebuild_each_sample_builds(cloud: FakeCloud, dockerfile: Path, tmp_path: Path) -> None:
    cfg = cfg_for(tmp_path, dockerfile, prebuild=False, reuse_docker_base=False, internet=False)
    await Kosa8SandboxEnvironment.task_init("np", cfg)
    assert creates(cloud) == []
    envs = await Kosa8SandboxEnvironment.sample_init("np", cfg, {})
    made = creates(cloud)
    assert len(made) == 1 and made[0]["docker"] is True and made[0]["egress"] == {"internet": True}
    assert compose_subs(tmp_path) == ["build", "up", "ps"]
    sid = envs["default"].as_type(Kosa8SandboxEnvironment).sandbox_id
    # internet: false shuts the network once the services are up.
    assert ("PUT", f"/v1/sandboxes/{sid}/egress", {"internet": False}) in cloud.requests
    await Kosa8SandboxEnvironment.sample_cleanup("np", cfg, envs, interrupted=False)
    assert not cloud.snapshots


async def test_a_failed_build_fails_task_init_and_deletes_the_builder(
    cloud: FakeCloud, dockerfile: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_COMPOSE_BUILD_EXIT", "1")
    cfg = cfg_for(tmp_path, dockerfile, reuse_docker_base=False)
    with pytest.raises(RuntimeError, match="docker compose build failed"):
        await Kosa8SandboxEnvironment.task_init("bad", cfg)
    assert all(b["state"] == "deleted" for b in cloud.sandboxes.values())


async def test_cli_cleanup_deletes_remembered_snapshots(
    cloud: FakeCloud, dockerfile: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = cfg_for(tmp_path, dockerfile)
    await Kosa8SandboxEnvironment.task_init("left", cfg)
    task_snap = next(s["id"] for s in cloud.snapshots.values() if s["name"].startswith("inspect-"))
    await Kosa8SandboxEnvironment.cli_cleanup(None)
    assert cloud.snapshots[task_snap]["state"] == "deleted"
    assert task_snap in capsys.readouterr().out


async def test_image_config_boots_the_image(cloud: FakeCloud, tmp_path: Path) -> None:
    cfg = Kosa8SandboxEnvironmentConfig(image="python:3.12-slim", workspace=str(tmp_path / "ws"))
    envs = await Kosa8SandboxEnvironment.sample_init("img", cfg, {})
    made = creates(cloud)
    assert made == [{"size": "1x2", "image": "python:3.12-slim", "persistent": True, "egress": {"internet": True}, "ttl_s": 14400}]
    env = envs["default"].as_type(Kosa8SandboxEnvironment)
    assert env.session.persist_dirs == ()
    await Kosa8SandboxEnvironment.sample_cleanup("img", cfg, envs, interrupted=False)


def test_full_eval_with_a_dockerfile_sandbox(cloud: FakeCloud, dockerfile: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """inspect eval with a Dockerfile config: built once, two samples from its snapshot, nothing left."""
    load = mod._load_config
    monkeypatch.setattr(mod, "_load_config", lambda c: load(c).model_copy(update={"workspace": str(tmp_path / "ws")}))
    from inspect_ai import Task, eval
    from inspect_ai.dataset import Sample
    from inspect_ai.scorer import includes
    from inspect_ai.solver import Generate, TaskState, solver
    from inspect_ai.util import sandbox

    @solver
    def read_flag():
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            await sandbox().write_file("answer.txt", "flag{x}")
            state.output.completion = (await sandbox().exec(["cat", "answer.txt"])).stdout
            return state

        return solve

    task = Task(
        dataset=[Sample(input="x", target="flag{x}", id=i) for i in (1, 2)],
        solver=read_flag(),
        scorer=includes(),
        sandbox=("kosa8", str(dockerfile)),
    )
    [log] = eval(task, model="mockllm/model", log_dir=str(tmp_path / "logs"), display="none")
    assert log.status == "success", log.error
    assert log.results is not None and log.results.scores[0].metrics["accuracy"].value == 1.0
    assert compose_subs(tmp_path).count("build") == 1  # once for the task, not per sample
    task_snaps = [s for s in cloud.snapshots.values() if s["name"].startswith("inspect-")]
    assert len(task_snaps) == 1 and task_snaps[0]["state"] == "deleted"
    assert all(b["state"] == "deleted" for b in cloud.sandboxes.values())
