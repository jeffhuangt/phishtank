"""DockerBackend, with a small script standing in for the docker command."""
import asyncio

import pytest

from sandbox import CaptureError
from sandbox_backend import DockerBackend


def make_backend(tmp_path, run_command, timeout_s=5):
    script = tmp_path / "docker"
    script.write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/calls\n[ "$1" = rm ] && exit 0\n{run_command}\n')
    script.chmod(0o755)
    return DockerBackend(image="img", use_runsc=True, timeout_s=timeout_s, docker_path=str(script))


def test_reads_result_and_uses_strict_settings(tmp_path):
    backend = make_backend(tmp_path, """echo '{"url": "u"}'""")
    assert asyncio.run(backend("https://a.com/")) == {"url": "u"}
    call = (tmp_path / "calls").read_text()
    for flag in ("--read-only", "--cap-drop=ALL", "--runtime=runsc"):
        assert flag in call


def test_timeout_removes_the_container(tmp_path):
    backend = make_backend(tmp_path, "exec sleep 30", timeout_s=0.5)
    with pytest.raises(CaptureError):
        asyncio.run(backend("https://a.com/"))
    run, remove = (tmp_path / "calls").read_text().splitlines()
    name = remove.split()[-1]
    assert remove.startswith("rm --force") and f"--name={name}" in run


@pytest.mark.parametrize("command", ["echo secret-path >&2; exit 1", "echo not-json"])
def test_failures_are_capture_errors(tmp_path, command):
    with pytest.raises(CaptureError) as error:
        asyncio.run(make_backend(tmp_path, command)("https://a.com/"))
    assert "secret-path" not in str(error.value)
