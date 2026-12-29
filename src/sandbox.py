"""Isolated Docker sandbox runner for executing generated POC scripts safely."""

from __future__ import annotations

import logging
import subprocess
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

LOGGER = logging.getLogger(__name__)

DEFAULT_SANDBOX_IMAGE = "job-hunter-sandbox"
DEFAULT_SANDBOX_TIMEOUT_SECONDS = 60
IGNORED_OUTPUT_FILENAMES: frozenset[str] = frozenset({"poc.py", "requirements.txt", "pitch.txt"})
ALLOWED_OUTPUT_EXTENSIONS: frozenset[str] = frozenset(
    {".csv", ".json", ".txt", ".xlsx", ".xml", ".md"}
)


@dataclass(frozen=True, slots=True)
class SandboxResult:
    """Result of executing a POC script inside the Docker sandbox."""

    success: bool
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    output_files: tuple[Path, ...]
    duration_seconds: float
    error: str | None = None


def build_sandbox_image(
    dockerfile_path: Path,
    image_name: str = DEFAULT_SANDBOX_IMAGE,
    context_dir: Path | None = None,
    timeout_seconds: int = 300,
) -> tuple[bool, str]:
    """Build the reusable Docker sandbox image from Dockerfile.sandbox."""
    resolved_dockerfile = dockerfile_path.resolve()
    if not resolved_dockerfile.is_file():
        return (False, f"Dockerfile not found: {resolved_dockerfile}")

    if context_dir is None:
        resolved_context = resolved_dockerfile.parent
    else:
        resolved_context = context_dir.resolve()

    cmd = [
        "docker",
        "build",
        "-f",
        str(resolved_dockerfile),
        "-t",
        image_name,
        str(resolved_context),
    ]
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return (False, f"Docker build timed out after {timeout_seconds}s")
    except FileNotFoundError as exc:
        return (False, f"Docker CLI not found: {exc}")

    output = f"{completed.stdout}\n{completed.stderr}".strip()
    if completed.returncode != 0:
        return (False, output or f"docker build failed with exit code {completed.returncode}")
    return (True, output or f"Built Docker image {image_name}")


def is_image_available(image_name: str = DEFAULT_SANDBOX_IMAGE) -> bool:
    """Check whether the Docker sandbox image exists locally."""
    try:
        completed = subprocess.run(
            ["docker", "image", "inspect", image_name],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False
    return completed.returncode == 0


def build_docker_run_command(
    workspace_dir: Path,
    image_name: str = DEFAULT_SANDBOX_IMAGE,
    container_name: str | None = None,
) -> list[str]:
    """Construct the locked-down docker run invocation for poc.py."""
    abs_workspace = str(workspace_dir.resolve())
    cmd = [
        "docker",
        "run",
        "--rm",
    ]
    if container_name:
        cmd.extend(["--name", container_name])
    cmd.extend(
        [
            "--network=bridge",
            "--memory=512m",
            "--cpus=1",
            "--pids-limit=128",
            "-v",
            f"{abs_workspace}:/workspace",
            "-w",
            "/workspace",
            image_name,
            "python",
            "poc.py",
        ]
    )
    return cmd


def _snapshot_workspace(workspace_dir: Path) -> dict[Path, float]:
    snapshot: dict[Path, float] = {}
    if not workspace_dir.is_dir():
        return snapshot
    for entry in workspace_dir.iterdir():
        if entry.is_file():
            try:
                snapshot[entry.resolve()] = entry.stat().st_mtime
            except OSError:
                continue
    return snapshot


def discover_output_files(
    workspace_dir: Path,
    before_mtimes: Mapping[Path, float],
) -> tuple[Path, ...]:
    """Return newly generated or modified sample output files in workspace_dir."""
    if not workspace_dir.is_dir():
        return ()

    discovered: list[Path] = []
    for entry in sorted(workspace_dir.iterdir()):
        if not entry.is_file():
            continue
        if entry.name.startswith(".") or entry.name in IGNORED_OUTPUT_FILENAMES:
            continue
        if entry.suffix.lower() not in ALLOWED_OUTPUT_EXTENSIONS:
            continue
        resolved = entry.resolve()
        try:
            current_mtime = entry.stat().st_mtime
        except OSError:
            continue
        previous_mtime = before_mtimes.get(resolved)
        if previous_mtime is None or current_mtime > previous_mtime:
            discovered.append(resolved)
    return tuple(discovered)


def _force_remove_container(container_name: str) -> None:
    try:
        subprocess.run(
            ["docker", "rm", "-f", container_name],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        LOGGER.warning("Failed to force-remove timed-out container %s", container_name)


def run_in_sandbox(
    workspace_dir: Path,
    image_name: str = DEFAULT_SANDBOX_IMAGE,
    timeout_seconds: int = DEFAULT_SANDBOX_TIMEOUT_SECONDS,
) -> SandboxResult:
    """Execute workspace_dir/poc.py inside an isolated Docker container."""
    resolved_dir = workspace_dir.resolve()
    poc_file = resolved_dir / "poc.py"
    if not poc_file.is_file():
        return SandboxResult(
            success=False,
            exit_code=-1,
            stdout="",
            stderr="",
            timed_out=False,
            output_files=(),
            duration_seconds=0.0,
            error=f"poc.py not found in {resolved_dir}",
        )

    before_mtimes = _snapshot_workspace(resolved_dir)
    container_name = f"job-hunter-poc-{uuid.uuid4().hex[:12]}"
    cmd = build_docker_run_command(
        workspace_dir=resolved_dir,
        image_name=image_name,
        container_name=container_name,
    )

    started = time.monotonic()
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        elapsed = time.monotonic() - started
        _force_remove_container(container_name)
        stdout_text = exc.stdout if isinstance(exc.stdout, str) else ""
        stderr_text = exc.stderr if isinstance(exc.stderr, str) else ""
        output_files = discover_output_files(resolved_dir, before_mtimes)
        return SandboxResult(
            success=False,
            exit_code=-1,
            stdout=stdout_text,
            stderr=stderr_text,
            timed_out=True,
            output_files=output_files,
            duration_seconds=elapsed,
            error=f"Sandbox execution timed out after {timeout_seconds}s",
        )
    except FileNotFoundError as exc:
        elapsed = time.monotonic() - started
        return SandboxResult(
            success=False,
            exit_code=-1,
            stdout="",
            stderr=str(exc),
            timed_out=False,
            output_files=(),
            duration_seconds=elapsed,
            error=f"Docker CLI not found: {exc}",
        )

    elapsed = time.monotonic() - started
    stdout = completed.stdout or ""
    stderr = completed.stderr or ""
    output_files = discover_output_files(resolved_dir, before_mtimes)
    success = completed.returncode == 0
    if success:
        error_msg: str | None = None
    else:
        error_msg = f"Container exited with status {completed.returncode}"

    return SandboxResult(
        success=success,
        exit_code=completed.returncode,
        stdout=stdout,
        stderr=stderr,
        timed_out=False,
        output_files=output_files,
        duration_seconds=elapsed,
        error=error_msg,
    )
