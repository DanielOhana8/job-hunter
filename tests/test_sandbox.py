"""Unit tests for the Docker sandbox runner."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

from src.sandbox import build_docker_run_command, run_in_sandbox


def test_build_docker_run_command_includes_security_limits(tmp_path: Path) -> None:
    cmd = build_docker_run_command(
        workspace_dir=tmp_path,
        image_name="job-hunter-sandbox",
        container_name="job-hunter-poc-test",
    )
    assert cmd[:4] == ["docker", "run", "--rm", "--name"]
    assert "--network=bridge" in cmd
    assert "--memory=512m" in cmd
    assert "--cpus=1" in cmd
    assert f"{tmp_path.resolve()}:/workspace" in cmd
    assert cmd[-3:] == ["job-hunter-sandbox", "python", "poc.py"]


def test_run_in_sandbox_requires_poc_file(tmp_path: Path) -> None:
    result = run_in_sandbox(tmp_path)
    assert result.success is False
    assert result.error is not None
    assert "poc.py" in result.error


def test_run_in_sandbox_captures_output_and_generated_files(tmp_path: Path) -> None:
    (tmp_path / "poc.py").write_text("print('ok')\n", encoding="utf-8")
    (tmp_path / "pitch.txt").write_text("Pitch", encoding="utf-8")

    def fake_docker_run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        (tmp_path / "sample_output.csv").write_text("a,b\n1,2\n", encoding="utf-8")
        return subprocess.CompletedProcess(
            args=["docker"],
            returncode=0,
            stdout="Scraped 5 rows\n",
            stderr="",
        )

    with patch("src.sandbox.subprocess.run", side_effect=fake_docker_run):
        result = run_in_sandbox(tmp_path, timeout_seconds=60)

    assert result.success is True
    assert result.exit_code == 0
    assert result.timed_out is False
    assert "Scraped 5 rows" in result.stdout
    assert [path.name for path in result.output_files] == ["sample_output.csv"]


def test_run_in_sandbox_handles_timeout_and_cleans_up_container(tmp_path: Path) -> None:
    (tmp_path / "poc.py").write_text("while True: pass\n", encoding="utf-8")

    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[:2] == ["docker", "run"]:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=60)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    with patch("src.sandbox.subprocess.run", side_effect=fake_run):
        result = run_in_sandbox(tmp_path, timeout_seconds=60)

    assert result.success is False
    assert result.timed_out is True
    assert len(calls) == 2
    assert calls[1][:3] == ["docker", "rm", "-f"]
