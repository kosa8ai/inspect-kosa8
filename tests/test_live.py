"""Against kosa8 Cloud itself. Skipped unless KOSA8_API_KEY is set.

Runs a one-sample eval with Inspect's mock model in a `kosa8` sandbox
(template `python`), which is created and deleted by the eval.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("KOSA8_API_KEY"), reason="KOSA8_API_KEY is not set")


def test_live_eval(tmp_path: Path) -> None:
    from inspect_ai import Task, eval
    from inspect_ai.dataset import Sample
    from inspect_ai.scorer import CORRECT, INCORRECT, Score, Target, accuracy, scorer
    from inspect_ai.solver import Generate, TaskState, solver
    from inspect_ai.util import sandbox

    from inspect_kosa8 import Kosa8SandboxEnvironmentConfig

    @solver
    def run_in_sandbox():
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            await sandbox().write_file("answer.txt", "42")
            r = await sandbox().exec(["python3", "-c", "print(open('answer.txt').read())"])
            state.output.completion = r.stdout
            return state

        return solve

    @scorer(metrics=[accuracy()])
    def matches():
        async def score(state: TaskState, target: Target) -> Score:
            return Score(value=CORRECT if state.output.completion.strip() == target.text else INCORRECT)

        return score

    cfg = Kosa8SandboxEnvironmentConfig(template=os.environ.get("KOSA8_TEMPLATE", "python"), ttl_s=1800)
    task = Task(dataset=[Sample(input="x", target="42")], solver=run_in_sandbox(), scorer=matches(), sandbox=("kosa8", cfg))
    [log] = eval(task, model="mockllm/model", log_dir=str(tmp_path / "logs"), display="none")
    assert log.status == "success", log.error
    assert log.results is not None
    assert log.results.scores[0].metrics["accuracy"].value == 1.0


async def test_live_compose_services_users_and_timings(tmp_path: Path) -> None:
    """A two-service compose project (one built from a Dockerfile) with Docker
    in the sandbox: build once in task_init, a sample from the snapshot."""
    import time

    from inspect_kosa8 import Kosa8SandboxEnvironment, Kosa8SandboxEnvironmentConfig

    (tmp_path / "web").mkdir()
    (tmp_path / "Dockerfile").write_text("FROM python:3.12-slim\nRUN useradd -m player\nWORKDIR /home/player\n")
    (tmp_path / "web" / "Dockerfile").write_text("FROM nginx:1.27-alpine\nRUN echo flag-live > /usr/share/nginx/html/index.html\n")
    (tmp_path / "compose.yaml").write_text(
        "services:\n  default:\n    build: .\n    command: tail -f /dev/null\n    init: true\n  web:\n    build: ./web\n"
    )
    cfg = Kosa8SandboxEnvironmentConfig(compose=str(tmp_path / "compose.yaml"), ttl_s=1800)
    t0 = time.monotonic()
    await Kosa8SandboxEnvironment.task_init("startup", cfg)
    t1 = time.monotonic()
    envs = await Kosa8SandboxEnvironment.sample_init("live_compose", cfg, {})
    t2 = time.monotonic()
    print(f"\ntask_init (build + up + snapshot) {t1 - t0:.1f} s, sample_init (from snapshot) {t2 - t1:.1f} s")
    try:
        assert list(envs) == ["default", "web"]
        d = envs["default"].as_type(Kosa8SandboxEnvironment)
        r = await d.exec(
            ["python", "-c", "import urllib.request; print(urllib.request.urlopen('http://web/').read().decode())"], timeout=60
        )
        assert r.stdout.strip() == "flag-live", r.stderr
        r = await d.exec(["id", "-un"], user="player")
        assert r.stdout.strip() == "player"
        await d.write_file("mine.txt", "x", user="player")
        r = await d.exec(["stat", "-c", "%U %n", "mine.txt"])
        assert r.stdout.strip() == "player mine.txt"
        r = await d.exec(["sh", "-c", "apt-get --version >/dev/null && touch /usr/local/kept"], user="root")
        r = await d.exec(["ls", "/usr/local/kept"])
        assert r.success  # the container keeps its filesystem between commands
        with pytest.raises(TimeoutError):
            await d.exec(["sleep", "30"], timeout=3)
    finally:
        await Kosa8SandboxEnvironment.sample_cleanup("live_compose", cfg, envs, interrupted=False)
        await Kosa8SandboxEnvironment.task_cleanup("shutdown", cfg, cleanup=True)
