"""Heaven sandboxes (Cloud Hypervisor microVMs), through the ``heaven-sdk`` Python SDK.

Credentials come from the environment: ``HEAVEN_API_KEY``, a project key with full access.

Notes for readers of the results:

- **Size.** ``small`` is 2 vCPU / 4 GiB.
- **Start mode** is ``memory``: a new sandbox is a copy of a VM that has already booted, so its
  uptime at the first command is longer than its start took.
- **Pause** keeps memory, programs and files.
- **Snapshots and forks copy the disk, not memory.** A sandbox made from a snapshot boots from
  the copied files, so the two ``-keeps-memory`` probes for them aren't offered.
- **Snapshotting a running sandbox** takes three calls, because Heaven snapshots a paused or
  stopped one: pause, snapshot, resume. The sandbox's programs go on afterwards.
- **Fork** is a snapshot, then one new sandbox per copy. ``Sandbox.fork`` needs a stopped
  sandbox, which would end the parent's programs. The intermediate snapshot is deleted before
  the fork returns: sandboxes made from it keep their disks.
- Every sandbox gets an end time of ``TTL_S``. One leaked by a crashed run stops then, and a
  stopped sandbox costs nothing.
- **Ports.** A preview is private: requests carry the project key in a header, which Heaven
  removes before the app sees it.
- **No retries.** The SDK resends a request up to five times when Heaven is busy;
  ``max_retries=0`` turns that off.
"""

from __future__ import annotations

import math
import os
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import ClassVar, Final

from heaven import Heaven, HeavenError, Sandbox

from sandbox_bench.adapter import (
    RESOURCE_PREFIX,
    AccountError,
    Adapter,
    Endpoint,
    ExecResult,
    Spec,
)

SIZE: Final = "small"
TTL_S: Final = 60 * 60
"""End time of every sandbox: longer than any attempt."""
LABELS: Final = {"created-by": "sandbox-bench"}
DOCS: Final = "https://heaven.dev/docs"
SNAPSHOT_DOCS: Final = f"{DOCS}/sandboxes#snapshots"

_ACCOUNT_STATUS: Final = frozenset({401, 402, 403})


@contextmanager
def _account_errors() -> Iterator[None]:
    """Re-raise errors about our key, credit or limits as ``AccountError``."""
    try:
        yield
    except HeavenError as exc:
        if exc.status in _ACCOUNT_STATUS or exc.limit is not None:
            raise AccountError(f"{exc.code}: {exc.message}") from exc
        raise


@dataclass
class Box:
    """The SDK returns a new object for every change of state; this keeps the latest."""

    sandbox: Sandbox


class HeavenVm(Adapter[Box, str]):
    """Heaven sandboxes. A snapshot handle is its name."""

    name = "heaven"
    product = "microvm"
    owner = "@jw-ready"
    access = "sdk"
    plan = "pay as you go"
    region = "not selectable"
    start_mode = "memory"
    sdk = "heaven-sdk==0.12.2"

    offers: ClassVar[Mapping[str, str]] = {
        "create-exec": f"{DOCS}/sdks#python",
        "file-roundtrip": f"{DOCS}/files",
        "internet": f"{DOCS}/sandboxes#outbound",
        "egress-block": f"{DOCS}/sandboxes#outbound",
        "exposed-port": f"{DOCS}/previews#key",
        "pause-keeps-files": f"{DOCS}/saves#suspend",
        "pause-keeps-memory": f"{DOCS}/saves#suspend",
        "snapshot-keeps-files": SNAPSHOT_DOCS,
        "fork-isolation-x3": SNAPSHOT_DOCS,
    }
    mechanisms: ClassVar[Mapping[str, str]] = {
        "snapshot": "pause, snapshot the disk, resume",
        "fork": "pause, snapshot the disk, resume, then create one sandbox per copy",
    }

    def __init__(self, client: Heaven | None = None) -> None:
        if client is None:
            if not os.environ.get("HEAVEN_API_KEY"):
                msg = "HEAVEN_API_KEY is not set; create a key at https://heaven.dev/projects"
                raise AccountError(msg)
            client = Heaven(max_retries=0)
        self._client = client
        self._api = client.sandboxes

    def close(self) -> None:
        self._client.close()

    # ---- required ----------------------------------------------------------------------------
    def create(self, spec: Spec) -> Box:
        with _account_errors():
            return Box(
                self._api.create(
                    spec.name,
                    size=SIZE,
                    outbound=None if spec.egress else "off",
                    labels=LABELS,
                    stop_after_seconds=TTL_S,
                )
            )

    def exec(self, sb: Box, cmd: str, timeout_s: float) -> ExecResult:
        with _account_errors():
            job = sb.sandbox.exec_argv(
                ["/bin/sh", "-c", cmd],
                execution_timeout_seconds=math.ceil(timeout_s),
                timeout=timeout_s,
            )
        if job.state != "finished" or job.exit_code is None:
            msg = f"the command ended as {job.state!r}: {job.reason}"
            raise RuntimeError(msg)
        return ExecResult(job.exit_code, job.stdout, job.stderr)

    def destroy(self, sb: Box) -> None:
        with _account_errors():
            self._delete(sb.sandbox)

    # ---- pause / resume ----------------------------------------------------------------------
    def pause(self, sb: Box) -> None:
        with _account_errors():
            sb.sandbox = sb.sandbox.pause()

    def resume(self, sb: Box) -> None:
        with _account_errors():
            sb.sandbox = sb.sandbox.resume(stop_after_seconds=TTL_S)

    # ---- snapshots ---------------------------------------------------------------------------
    def snapshot(self, sb: Box, name: str) -> str:
        self.pause(sb)
        with _account_errors():
            sb.sandbox.snapshot(name)  # returns once sandboxes can be created from it
        self.resume(sb)
        return name

    def restore(self, snap: str, spec: Spec) -> Box:
        """The size and outbound setting come from the snapshot."""
        with _account_errors():
            return Box(
                self._api.create(spec.name, snapshot=snap, labels=LABELS, stop_after_seconds=TTL_S)
            )

    def delete_snapshot(self, snap: str) -> None:
        with _account_errors():
            try:
                self._api.delete_snapshot(snap)
            except HeavenError as exc:
                if exc.status != 404:
                    raise

    def fork(self, sb: Box, specs: Sequence[Spec]) -> list[Box]:
        if not specs:
            return []
        snap = self.snapshot(sb, f"{specs[0].name}-src")
        copies: list[Box] = []
        try:
            for spec in specs:
                copies.append(self.restore(snap, spec))  # noqa: PERF401 - kept for the cleanup
        except BaseException:
            for copy in copies:
                self.destroy(copy)
            raise
        finally:
            self.delete_snapshot(snap)
        return copies

    # ---- network -----------------------------------------------------------------------------
    def expose_port(self, sb: Box, port: int) -> Endpoint:
        with _account_errors():
            preview = sb.sandbox.preview(port)
        return Endpoint(url=f"{preview['origin']}/", headers=self._client.preview_headers())

    # ---- account -----------------------------------------------------------------------------
    def ping(self) -> None:
        with _account_errors():
            self._api.project()

    def reap(self, prefix: str) -> int:
        if not prefix.startswith(RESOURCE_PREFIX):
            msg = f"refusing to reap with prefix {prefix!r}: must start with {RESOURCE_PREFIX!r}"
            raise ValueError(msg)
        deleted = 0
        with _account_errors():
            for sandbox in self._api.list(labels=LABELS):
                if (sandbox.name or "").startswith(prefix):
                    self._delete(sandbox)
                    deleted += 1
            for snap in self._api.snapshots():
                if snap["snapshot"].startswith(prefix):
                    self._api.delete_snapshot(snap["snapshot"])
                    deleted += 1
        return deleted

    # ---- helpers -----------------------------------------------------------------------------
    @staticmethod
    def _delete(sandbox: Sandbox) -> None:
        try:
            sandbox.delete()
        except HeavenError as exc:
            if exc.status != 404:
                raise
