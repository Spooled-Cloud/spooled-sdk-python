"""What ``import spooled`` offers, at run time and to a type checker."""

from __future__ import annotations

import subprocess
import sys
from importlib.util import find_spec
from pathlib import Path

import pytest

import spooled

USER_CODE = """
import asyncio
from spooled import AsyncSpooledClient, AsyncSpooledWorker, SpooledClient, SpooledWorker
from spooled import create_client, verify_webhook_signature
from spooled.worker import AsyncJobContext, JobContext

client = SpooledClient(api_key="sp_live_0123456789")
reveal_type(client)
reveal_type(client.jobs.create({"queue_name": "q", "payload": {}}).id)
reveal_type(create_client("sp_live_0123456789"))
reveal_type(verify_webhook_signature(b"", {}, "s"))
worker = SpooledWorker(client, "q")

@worker.process
def handle(ctx: JobContext) -> dict[str, object]:
    return {"id": ctx.job_id}

async def main() -> None:
    async with AsyncSpooledClient(api_key="sp_live_0123456789") as other:
        reveal_type(await other.jobs.get("j"))
        AsyncSpooledWorker(other, "q")
"""
MISTAKES = """
import spooled
from spooled import SpooledClient
SpooledClient(api_key=123)
SpooledClient(api_key="sp_live_0123456789").jobs.no_such_method()
spooled.SpooledCleint
"""


@pytest.mark.parametrize("name", sorted(spooled.__all__))
def test_every_promised_name_exists(name: str) -> None:
    if name == "SpooledGrpcClient" and find_spec("grpc") is None:
        with pytest.raises(ImportError, match=r"spooled\[grpc\]"):
            getattr(spooled, name)
        return
    assert getattr(spooled, name) is not None


def test_a_name_that_does_not_exist_is_an_attribute_error() -> None:
    with pytest.raises(AttributeError, match="no_such_name"):
        _ = spooled.no_such_name


def test_importing_the_package_does_not_load_the_optional_extras() -> None:
    code = "import sys, spooled; print([m for m in ('grpc', 'websockets') if m in sys.modules])"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


def test_a_type_checker_sees_the_real_classes(tmp_path: Path) -> None:
    api = pytest.importorskip("mypy.api")
    good, bad = tmp_path / "good.py", tmp_path / "bad.py"
    good.write_text(USER_CODE)
    bad.write_text(MISTAKES)
    cache = ["--cache-dir", str(tmp_path / "cache"), "--strict", "--config-file", ""]
    output, _, status = api.run([*cache, str(good)])
    revealed = [line.split('"')[1] for line in output.splitlines() if "Revealed" in line]
    assert (status, revealed) == (
        0,
        [
            "spooled.client.SpooledClient",
            "str",
            "spooled.client.SpooledClient",
            "bool",
            "spooled.types.jobs.Job",
        ],
    ), output
    output, _, _ = api.run([*cache, str(bad)])
    errors = [line for line in output.splitlines() if ": error:" in line]
    assert len(errors) == 3, output


def test_nothing_that_came_with_an_extra_is_gone() -> None:
    text = (Path(__file__).parents[2] / "pyproject.toml").read_text(encoding="utf-8")
    extras = text.split("[project.optional-dependencies]")[1].split("\n[")[0]
    grpc = extras.split("\ngrpc = [")[1].split("\n]")[0]
    realtime = extras.split("\nrealtime = [")[1].split("\n]")[0]
    # Programs import these without naming them in their own requirements.
    assert '"grpcio-tools>=' in grpc
    assert '"sseclient-py>=' in realtime


def test_the_flags_of_the_realtime_modules_stay() -> None:
    from spooled.realtime import sse, unified

    assert sse.HAS_SSE
    assert unified.HAS_SSE
    assert unified.HAS_HTTPX
