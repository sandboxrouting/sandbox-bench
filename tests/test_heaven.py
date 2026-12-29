"""Heaven adapter: offline tests against a stubbed client, plus one live smoke test."""

from __future__ import annotations

import builtins
import os
import uuid
from dataclasses import dataclass, field
from typing import Any, cast

import pytest
from heaven import Heaven, HeavenError

from sandbox_bench import providers
from sandbox_bench.adapter import AccountError, Spec
from sandbox_bench.providers.heaven import LABELS, TTL_S, HeavenVm


# ---- stubs: only the SDK surface the adapter uses ---------------------------------------------
def error(status: int, code: str, **fields: Any) -> HeavenError:
    exc = HeavenError(f"{code}: refused", code=code, status=status)
    for name, value in fields.items():
        setattr(exc, name, value)
    return exc


@dataclass
class Job:
    exit_code: int | None = 0
    stdout: str = "ok\n"
    stderr: str = ""
    state: str = "finished"
    reason: Any = None


@dataclass
class StubSandbox:
    """Like the SDK's: a change of state returns a new object."""

    api: StubApi
    name: str
    state: str = "running"

    def _next(self, state: str) -> StubSandbox:
        return StubSandbox(self.api, self.name, state)

    def exec_argv(self, argv: list[str], **kw: Any) -> Job:
        self.api.log.append(("exec", self.name, argv, kw))
        return self.api.job

    def pause(self) -> StubSandbox:
        self.api.log.append(("pause", self.name))
        return self._next("paused")

    def resume(self, **kw: Any) -> StubSandbox:
        self.api.log.append(("resume", self.name, kw))
        return self._next("running")

    def snapshot(self, name: str) -> dict[str, Any]:
        self.api.log.append(("snapshot", self.name, self.state, name))
        return {"snapshot": name, "state": "ready"}

    def preview(self, port: int) -> dict[str, Any]:
        return {"origin": f"https://{port}-{self.name}.example.test"}

    def delete(self) -> None:
        if self.name in self.api.gone:
            raise error(404, "not_found")
        self.api.deleted.append(self.name)


@dataclass
class StubApi:
    log: list[tuple[Any, ...]] = field(default_factory=list)
    created: list[dict[str, Any]] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    deleted_snapshots: list[str] = field(default_factory=list)
    gone: set[str] = field(default_factory=set)
    listed: list[str] = field(default_factory=list)
    saved: list[str] = field(default_factory=list)
    job: Job = field(default_factory=Job)
    fail_create: dict[str, HeavenError] = field(default_factory=dict)

    def create(self, name: str, **kw: Any) -> StubSandbox:
        if name in self.fail_create:
            raise self.fail_create[name]
        self.created.append({"name": name, **kw})
        return StubSandbox(self, name)

    def list(self, **kw: Any) -> list[StubSandbox]:
        self.log.append(("list", kw))
        return [StubSandbox(self, name) for name in self.listed]

    def snapshots(self) -> builtins.list[dict[str, Any]]:
        return [{"snapshot": name, "state": "ready"} for name in self.saved]

    def delete_snapshot(self, name: str) -> None:
        if name in self.gone:
            raise error(404, "not_found")
        self.deleted_snapshots.append(name)

    def project(self) -> dict[str, Any]:
        self.log.append(("project",))
        return {}


@dataclass
class StubClient:
    sandboxes: StubApi = field(default_factory=StubApi)

    def preview_headers(self) -> dict[str, str]:
        return {"Heaven-Api-Key": "k"}


@pytest.fixture
def api() -> StubApi:
    return StubApi()


def adapter(api: StubApi) -> HeavenVm:
    return HeavenVm(cast("Heaven", StubClient(api)))


# ---- declarations -----------------------------------------------------------------------------
def test_declarations_are_valid() -> None:
    cls = providers.adapter_class("heaven")
    assert cls is HeavenVm
    assert providers.validate(cls) == []
    assert (cls.size.vcpu, cls.size.memory_gib) == (2, 4)


def test_memory_probes_that_heaven_does_not_claim_are_not_offered() -> None:
    assert not {"snapshot-keeps-memory", "fork-keeps-memory"} & set(HeavenVm.offers)


def test_missing_key_is_an_account_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEAVEN_API_KEY", raising=False)
    with pytest.raises(AccountError, match="HEAVEN_API_KEY"):
        HeavenVm()


# ---- create / exec / destroy ------------------------------------------------------------------
def test_create_sets_size_end_time_and_egress(api: StubApi) -> None:
    a = adapter(api)
    a.create(Spec(name="sbx-t-1"))
    a.create(Spec(name="sbx-t-2", egress=False))
    first, second = api.created
    assert first == {
        "name": "sbx-t-1",
        "size": "small",
        "outbound": None,
        "labels": LABELS,
        "stop_after_seconds": TTL_S,
    }
    assert second["outbound"] == "off"


def test_exec_runs_under_sh_and_returns_a_failed_exit(api: StubApi) -> None:
    a = adapter(api)
    box = a.create(Spec(name="sbx-t-1"))
    api.job = Job(3, "o", "e")
    result = a.exec(box, "exit 3", 4.5)
    assert (result.exit_code, result.stdout, result.stderr) == (3, "o", "e")
    _, _, argv, options = api.log[-1]
    assert argv == ["/bin/sh", "-c", "exit 3"]
    assert options == {"execution_timeout_seconds": 5, "timeout": 4.5}


def test_a_command_that_never_finished_raises(api: StubApi) -> None:
    a = adapter(api)
    box = a.create(Spec(name="sbx-t-1"))
    api.job = Job(None, state="timed_out")
    with pytest.raises(RuntimeError, match="timed_out"):
        a.exec(box, "sleep 9", 1)


def test_destroy_deletes_and_accepts_one_already_gone(api: StubApi) -> None:
    a = adapter(api)
    box = a.create(Spec(name="sbx-t-1"))
    a.destroy(box)
    api.gone.add("sbx-t-1")
    a.destroy(box)
    assert api.deleted == ["sbx-t-1"]


# ---- account errors ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "exc",
    [
        error(401, "unauthorized"),
        error(402, "insufficient_credit"),
        error(403, "forbidden"),
        error(409, "too_many_sandboxes", limit=100),
    ],
)
def test_account_failures_raise_account_error(api: StubApi, exc: HeavenError) -> None:
    api.fail_create["sbx-t-1"] = exc
    with pytest.raises(AccountError):
        adapter(api).create(Spec(name="sbx-t-1"))


@pytest.mark.parametrize("exc", [error(429, "busy"), error(500, "internal"), error(404, "gone")])
def test_provider_failures_stay_provider_failures(api: StubApi, exc: HeavenError) -> None:
    api.fail_create["sbx-t-1"] = exc
    with pytest.raises(HeavenError):
        adapter(api).create(Spec(name="sbx-t-1"))


# ---- pause / snapshots / fork -----------------------------------------------------------------
def test_pause_and_resume_keep_the_latest_state(api: StubApi) -> None:
    a = adapter(api)
    box = a.create(Spec(name="sbx-t-1"))
    a.pause(box)
    assert box.sandbox.state == "paused"
    a.resume(box)
    assert box.sandbox.state == "running"
    assert api.log[-1] == ("resume", "sbx-t-1", {"stop_after_seconds": TTL_S})


def test_snapshot_pauses_first_and_leaves_the_sandbox_running(api: StubApi) -> None:
    a = adapter(api)
    box = a.create(Spec(name="sbx-t-1"))
    snap = a.snapshot(box, "sbx-t-snap")
    assert [entry[0] for entry in api.log] == ["pause", "snapshot", "resume"]
    assert api.log[1] == ("snapshot", "sbx-t-1", "paused", "sbx-t-snap")
    a.restore(snap, Spec(name="sbx-t-2"))
    assert api.created[-1]["snapshot"] == "sbx-t-snap"
    a.delete_snapshot(snap)
    api.gone.add(snap)
    a.delete_snapshot(snap)
    assert api.deleted_snapshots == ["sbx-t-snap"]


def test_fork_makes_one_copy_per_spec_and_deletes_its_snapshot(api: StubApi) -> None:
    a = adapter(api)
    parent = a.create(Spec(name="sbx-t-1"))
    copies = a.fork(parent, [Spec(name=f"sbx-t-{i}") for i in range(2, 5)])
    assert [c.sandbox.name for c in copies] == ["sbx-t-2", "sbx-t-3", "sbx-t-4"]
    assert {c["snapshot"] for c in api.created[1:]} == {"sbx-t-2-src"}
    assert api.deleted_snapshots == ["sbx-t-2-src"]
    assert parent.sandbox.state == "running"
    assert a.fork(parent, []) == []


def test_a_failed_fork_deletes_its_copies_and_snapshot(api: StubApi) -> None:
    a = adapter(api)
    parent = a.create(Spec(name="sbx-t-1"))
    api.fail_create["sbx-t-3"] = error(500, "internal")
    with pytest.raises(HeavenError):
        a.fork(parent, [Spec(name="sbx-t-2"), Spec(name="sbx-t-3")])
    assert api.deleted == ["sbx-t-2"]
    assert api.deleted_snapshots == ["sbx-t-2-src"]


# ---- ports / account --------------------------------------------------------------------------
def test_expose_port_sends_the_key_to_a_private_preview(api: StubApi) -> None:
    a = adapter(api)
    endpoint = a.expose_port(a.create(Spec(name="sbx-t-1")), 8080)
    assert endpoint.url == "https://8080-sbx-t-1.example.test/"
    assert endpoint.headers == {"Heaven-Api-Key": "k"}


def test_ping_reads_the_project(api: StubApi) -> None:
    adapter(api).ping()
    assert api.log == [("project",)]


@pytest.mark.parametrize("prefix", ["", "s", "sbx", "cc-", "sandbox-bench"])
def test_reap_refuses_foreign_prefixes(api: StubApi, prefix: str) -> None:
    with pytest.raises(ValueError, match="refusing"):
        adapter(api).reap(prefix)
    assert api.log == []


def test_reap_deletes_only_matching_resources(api: StubApi) -> None:
    api.listed = ["sbx-r1-1", "sbx-r2-1", "mine"]
    api.saved = ["sbx-r1-snap", "sbx-r2-snap", "base"]
    assert adapter(api).reap("sbx-r1-") == 2
    assert api.deleted == ["sbx-r1-1"]
    assert api.deleted_snapshots == ["sbx-r1-snap"]
    assert api.log[0] == ("list", {"labels": LABELS})  # only this harness's sandboxes


# ---- live -------------------------------------------------------------------------------------
@pytest.mark.live
@pytest.mark.skipif(not os.environ.get("HEAVEN_API_KEY"), reason="needs HEAVEN_API_KEY")
def test_live_create_exec_destroy() -> None:
    a = HeavenVm()
    a.ping()
    box = a.create(Spec(name=f"sbx-test-{uuid.uuid4().hex[:8]}"))
    try:
        assert a.exec(box, "echo hi", 60).stdout == "hi\n"
        assert a.exec(box, "echo err >&2; exit 3", 60).exit_code == 3
        assert a.exec(box, "nproc", 60).stdout.split() == ["2"]
    finally:
        a.destroy(box)
        a.close()
