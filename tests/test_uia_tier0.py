"""Tier 0 contract tests. No desktop, Windows libraries or COM installation needed."""
from __future__ import annotations

import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, dataclass, replace
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from freefall.capture import uia_tier0 as uia
from freefall.capture.uia_tier0 import (
    ControlCandidate, Rect, RevalidateResult, SnapshotResult, Tier0Provider,
)

PID = os.getpid() + 1
HWND = 123
SAVE = ControlCandidate((8, 2), "save", "Save", "Button", Rect(-10, 5, 30, 25), True, False)


@dataclass(frozen=True)
class Node:
    data: ControlCandidate = SAVE
    children: tuple[Node, ...] = ()
    hwnd: int = 0
    pid: int = PID


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


class FakeBackend:
    def __init__(self, *nodes):
        self.tree = Node(children=nodes)
        self.calls = []
        self.threads = set()
        self.pid = PID
        self.blocked = set()
        self.on_root = None
        self.on_read = None
        self.yielded = 0

    def record(self, method, *args):
        self.calls.append((method, *args))
        self.threads.add(threading.current_thread())

    def co_initialize_ex(self, flags):
        self.record("init", flags)

    def co_uninitialize(self):
        self.record("uninit")

    def window_info(self, hwnd):
        self.record("window", hwnd)
        return hwnd or HWND, self.pid

    def is_blocked(self, pid):
        self.record("integrity", pid)
        return pid in self.blocked

    def root(self, hwnd, remaining_ms):
        self.record("root", hwnd, remaining_ms())
        if self.on_root:
            return self.on_root(hwnd)
        return self.tree

    def children(self, parent, remaining_ms):
        self.record("children", remaining_ms())
        for child in parent.children:
            self.yielded += 1
            yield child

    def identity(self, element):
        self.record("identity")
        return element.hwnd, element.pid

    def candidate(self, element):
        self.record("read")
        if self.on_read:
            return self.on_read(element)
        return element.data


def shifted(dx, dy=0, original=SAVE, **changes):
    r = original.rect
    return replace(original, rect=Rect(r.left + dx, r.top + dy, r.right + dx, r.bottom + dy), **changes)


def test_frozen_public_records_and_rect_geometry():
    rect = Rect(-21, -3, 6, 20)
    assert (rect.width, rect.height, rect.center) == (27, 23, (-8, 8))
    assert rect.is_valid()
    for obj, attr in (
        (rect, "left"), (SAVE, "name"),
        (SnapshotResult("ok", HWND, (SAVE,), 1, False, 0.0), "status"),
        (RevalidateResult("ok"), "candidate"),
    ):
        with pytest.raises(FrozenInstanceError):
            setattr(obj, attr, None)


def test_one_daemon_mta_owns_all_backend_calls_and_shutdown():
    backend = FakeBackend(Node())
    with Tier0Provider(backend=backend) as provider:
        assert provider.snapshot(HWND).candidates == (SAVE,)
        assert provider.revalidate(SAVE).status == "ok"
        assert ("uninit",) not in backend.calls
    provider.close()
    assert backend.calls[0] == ("init", 0)  # COINIT_MULTITHREADED
    assert backend.calls[-1] == ("uninit",)
    assert backend.calls.count(("uninit",)) == 1
    assert len(backend.threads) == 1
    worker = next(iter(backend.threads))
    assert worker.daemon and worker is not threading.current_thread() and not worker.is_alive()
    assert provider.snapshot(HWND).status == "unavailable"


def test_startup_failure_is_unavailable_and_does_not_uninitialize():
    backend = FakeBackend()

    def fail(flags):
        raise ImportError("COM not installed")

    backend.co_initialize_ex = fail
    with Tier0Provider(backend=backend) as provider:
        assert provider.snapshot(HWND).status == "unavailable"
        assert provider.revalidate(SAVE).status == "unavailable"
    assert backend.calls == []


def test_depth_stops_entire_walk_without_visiting_other_siblings():
    branch = Node()
    for _ in range(50):
        branch = Node(children=(branch,))
    backend = FakeBackend(branch, Node())
    with Tier0Provider(backend=backend, max_depth=999) as provider:
        result = provider.snapshot(HWND, max_depth=999)
    assert result.truncated and result.status == "ok"
    assert result.visited_nodes == len(result.candidates) == backend.yielded == 30
    assert sum(call[0] == "children" for call in backend.calls) == 30


@pytest.mark.parametrize(("node", "visited", "count"), [
    (Node(), 400, 400),
    (Node(replace(SAVE, is_offscreen=True)), 3000, 0),
])
def test_count_caps_stop_before_next_element(node, visited, count):
    backend = FakeBackend(*([node] * 4000))
    with Tier0Provider(backend=backend, max_candidates=9999, max_visited=9999) as provider:
        result = provider.snapshot(HWND, max_candidates=9999, max_visited=9999)
    assert result.truncated and len(result.candidates) == count
    assert result.visited_nodes == backend.yielded == visited


def test_per_request_and_constructor_caps_can_tighten_limits():
    backend = FakeBackend(Node(), Node(), Node())
    with Tier0Provider(backend=backend, max_candidates=2) as provider:
        first = provider.snapshot(HWND, max_candidates=10)
        second = provider.snapshot(HWND, max_visited=1)
        zero = provider.snapshot(HWND, max_depth=0)
    assert first.truncated and len(first.candidates) == 2
    assert second.truncated and second.visited_nodes == 1
    assert zero.truncated and zero.visited_nodes == 0
    assert backend.yielded == 3


@pytest.mark.parametrize(("default", "requested", "limit"), [(999, 999, 400), (135, 400, 135), (400, 80, 80)])
def test_budget_covers_collection_and_discards_partial_results(default, requested, limit):
    clock = Clock()
    backend = FakeBackend(Node(), Node())

    def consume_budget(node):
        clock.now = limit / 1000
        return node.data

    backend.on_read = consume_budget
    with Tier0Provider(backend=backend, default_budget_ms=default, clock=clock) as provider:
        result = provider.snapshot(HWND, requested)
    assert result.status == "timeout" and result.truncated and result.candidates == ()
    assert result.elapsed_ms == pytest.approx(limit)
    assert backend.yielded == 1
    assert all(0 < call[-1] <= limit for call in backend.calls if call[0] in ("root", "children"))


def test_budget_exhausted_by_backend_setup_prevents_first_window_lookup():
    clock = Clock()
    backend = FakeBackend(Node())

    class SlowConnect(uia._RealUiaComBackend):
        _client = None

        def _connect(self):
            clock.now += 0.401

    backend.root = SlowConnect().root
    with Tier0Provider(backend=backend, clock=clock) as provider:
        result = provider.snapshot(HWND)
    assert result.status == "timeout" and result.truncated
    assert backend.yielded == 0


def test_cache_is_limited_to_metadata_and_direct_children(monkeypatch):
    properties = {
        "RuntimeId", "AutomationId", "Name", "ControlType", "BoundingRectangle",
        "IsEnabled", "IsOffscreen", "IsPassword", "ProcessId", "NativeWindowHandle",
    }
    library = SimpleNamespace(
        CUIAutomation=object(), CUIAutomation8=object(),
        IUIAutomation=object(), IUIAutomation2=object(),
        TreeScope_Element=1, TreeScope_Children=2,
        **{f"UIA_{prop}PropertyId": prop for prop in properties},
    )
    client = Mock()
    factory = Mock()
    factory.return_value.QueryInterface.return_value = client
    module = SimpleNamespace(GetModule=lambda dll: library, CreateObject=factory)
    monkeypatch.setitem(sys.modules, "comtypes", SimpleNamespace(client=module))
    monkeypatch.setitem(sys.modules, "comtypes.client", module)
    root = client.ElementFromHandle.return_value
    root.FindAllBuildCache.return_value = None
    adapter = uia._RealUiaComBackend()
    adapter._client = None
    backend = FakeBackend()
    backend.root = adapter.root
    backend.children = adapter.children
    with Tier0Provider(backend=backend) as provider:
        assert provider.snapshot(HWND).status == "empty_tree"
    cache = client.CreateCacheRequest.return_value
    assert cache.TreeScope == 1
    assert len(cache.method_calls) == len(properties)
    cache.AddProperty.assert_has_calls([call(prop) for prop in properties], any_order=True)
    root.FindAllBuildCache.assert_called_once_with(2, client.CreateTrueCondition.return_value, cache)
    assert 0 < client.ConnectionTimeout <= client.TransactionTimeout <= 400


def test_filters_invalid_rects_and_offscreen_but_keeps_visible_descendants_and_disabled():
    bad = (Rect(0, 0, 0, 0), Rect(2, 2, 2, 9), Rect(0, 4, 1, 4),
           Rect(5, 0, 1, 8), Rect(0, 9, 3, 8))
    assert all(not rect.is_valid() for rect in bad)
    disabled = replace(SAVE, is_enabled=False)
    backend = FakeBackend(
        *(Node(replace(SAVE, rect=r)) for r in bad),
        Node(replace(SAVE, is_offscreen=True), (Node(disabled),)),
    )
    with Tier0Provider(backend=backend) as provider:
        result = provider.snapshot(HWND)
    assert result.status == "ok" and result.candidates == (disabled,)
    assert result.visited_nodes == 7 and not result.truncated


def test_password_uses_cached_metadata_only_and_never_fetches_name_or_values():
    reads = []

    class PasswordElement:
        CachedIsPassword = True
        CachedBoundingRectangle = SAVE.rect
        CachedControlType = 50004
        CachedAutomationId = "pin"
        CachedIsEnabled = True
        CachedIsOffscreen = False

        def GetCachedPropertyValue(self, prop):
            reads.append(prop)
            assert prop == 30000  # UIA_RuntimeIdPropertyId only
            return (5, 7)

        def __getattr__(self, name):
            raise AssertionError(f"Unexpected property or pattern read: {name}")

    # Exercise the production decoder with a Python stand-in for a cached element.
    decoder = uia._RealUiaComBackend()
    decoder._runtime_id = 30000
    decoder._type_names = {50004: "Edit"}
    backend = FakeBackend(Node())
    backend.on_read = lambda node: decoder.candidate(PasswordElement())
    with Tier0Provider(backend=backend) as provider:
        result = provider.snapshot(HWND)
    assert reads == [30000]
    assert result.candidates == (ControlCandidate((5, 7), "pin", "[PASSWORD]", "Edit", SAVE.rect,
                                                  True, False, True),)
    assert result.candidates[0].name == "[PASSWORD]"
    assert replace(SAVE, name="secret", is_password=True).name == "[PASSWORD]"


def test_self_windows_and_processes_are_excluded_with_their_subtrees():
    backend = FakeBackend(
        Node(children=(Node(),), pid=os.getpid()), Node(children=(Node(),), hwnd=55), Node(),
    )
    with Tier0Provider(backend=backend, self_hwnds=(55, 66)) as provider:
        assert provider.snapshot(66).status == "empty_tree"
        backend.pid = os.getpid()
        assert provider.snapshot(HWND).status == "empty_tree"
        assert not any(call[0] == "root" for call in backend.calls)
        backend.pid = PID
        result = provider.snapshot(HWND)
    assert result.candidates == (SAVE,) and result.visited_nodes == 3
    assert backend.calls.count(("read",)) == 1


def test_blocked_integrity_precedes_collection_and_propagates_to_revalidate():
    backend = FakeBackend(Node())
    backend.blocked.add(PID)
    with Tier0Provider(backend=backend) as provider:
        assert provider.snapshot(HWND).status == "blocked_integrity"
        assert provider.revalidate(SAVE).status == "blocked_integrity"
    assert not any(call[0] == "root" for call in backend.calls)


def test_nested_integrity_block_discards_already_read_candidates():
    backend = FakeBackend(Node(), Node(pid=PID + 1))
    backend.blocked.add(PID + 1)
    with Tier0Provider(backend=backend) as provider:
        result = provider.snapshot(HWND)
    assert result.status == "blocked_integrity" and result.candidates == ()


def test_empty_tree():
    with Tier0Provider(backend=FakeBackend()) as provider:
        result = provider.snapshot(HWND)
        assert provider.revalidate(SAVE).status == "missing"
    assert result.status == "empty_tree" and not result.truncated
    assert result.visited_nodes == 0 and result.candidates == ()


def test_late_result_and_timed_out_queued_request_cannot_pollute_next_call():
    backend = FakeBackend()
    entered = threading.Event()
    release = threading.Event()

    def wait_for_release(hwnd):
        if hwnd == 1:
            entered.set()
            assert release.wait(2)
        return Node(children=(Node(replace(SAVE, name=str(hwnd))),))

    backend.on_root = wait_for_release
    with Tier0Provider(backend=backend) as provider:
        try:
            first = provider.snapshot(1, budget_ms=60)
            assert entered.is_set() and first.status == "timeout" and first.truncated
            queued = provider.snapshot(2, budget_ms=10)
            assert queued.status == "timeout"
        finally:
            release.set()
        last = provider.snapshot(3)
    assert first.request_id < queued.request_id < last.request_id
    assert last.status == "ok" and [item.name for item in last.candidates] == ["3"]
    assert [call[1] for call in backend.calls if call[0] == "root"] == [1, 3]


def test_three_timeouts_cooldown_exclusive_probe_and_recovery():
    clock = Clock()
    backend = FakeBackend(Node())
    entered, release = threading.Event(), threading.Event()

    def timed_root(hwnd):
        if hwnd == 1:
            raise TimeoutError
        if hwnd == 2:
            entered.set()
            assert release.wait(2)
        return backend.tree

    backend.on_root = timed_root
    with Tier0Provider(backend=backend, clock=clock) as provider:
        assert provider.revalidate(SAVE, 1).status == "timeout"
        assert provider.snapshot(3).status == "ok"  # breaks the timeout streak
        for _ in range(3):
            assert provider.snapshot(1).status == "timeout"
        count = len(backend.calls)
        assert provider.revalidate(SAVE, 3).status == "circuit_open"
        clock.now = 14.999
        assert provider.snapshot(3).status == "circuit_open" and len(backend.calls) == count
        clock.now = 15.0
        with ThreadPoolExecutor(max_workers=1) as pool:
            probe = pool.submit(provider.snapshot, 2)
            try:
                assert entered.wait(1)
                concurrent = provider.snapshot(3)
                assert concurrent.status == "circuit_open"
            finally:
                release.set()
            success = probe.result(timeout=1)
        assert success.status == "ok" and success.request_id < concurrent.request_id
        assert provider.snapshot(3).status == "ok"


def test_failed_probe_reopens_for_a_full_cooldown():
    clock = Clock()
    backend = FakeBackend(Node())
    with Tier0Provider(backend=backend, clock=clock, failure_threshold=1) as provider:
        assert provider.snapshot(HWND, 0).status == "timeout"
        clock.now = 15
        assert provider.snapshot(HWND, 0).status == "timeout"
        clock.now = 29
        assert provider.snapshot(HWND).status == "circuit_open"
        clock.now = 30
        assert provider.snapshot(HWND).status == "ok"


def test_revalidation_strict_precedence_normalization_and_nearest_name():
    by_name = shifted(5, runtime_id=(), automation_id="", name="  ＳＡＶＥ  ")
    by_auto = shifted(12, runtime_id=(77,))
    by_id = shifted(18, automation_id="other")
    backend = FakeBackend(Node(by_name), Node(by_auto), Node(by_id))
    with Tier0Provider(backend=backend) as provider:
        first = provider.revalidate(SAVE)
        second = provider.revalidate(replace(SAVE, runtime_id=()))
        third = provider.revalidate(replace(SAVE, runtime_id=(), automation_id=""))
    assert (first.status, first.match_kind, first.candidate) == ("ok", "runtime_id", by_id)
    assert (second.status, second.match_kind, second.candidate) == ("ok", "automation_id", by_auto)
    assert (third.status, third.match_kind, third.candidate) == ("ok", "name+nearby", by_name)
    assert first.request_id < second.request_id < third.request_id


@pytest.mark.parametrize(("rect", "dx", "dy", "distance", "status"), [
    (SAVE.rect, 24, 32, 40, "ok"),
    (SAVE.rect, 25, 32, 40.607881, "drifted"),
    (Rect(0, 0, 200, 20), 0, 100, 100, "ok"),
    (Rect(0, 0, 200, 20), 101, 0, 101, "drifted"),
    (Rect(0, 0, 20, 160), 80, 0, 80, "ok"),
    (Rect(0, 0, 20, 160), 0, 81, 81, "drifted"),
])
def test_euclidean_drift_boundary(rect, dx, dy, distance, status):
    original = replace(SAVE, rect=rect)
    with Tier0Provider(backend=FakeBackend(Node(shifted(dx, dy, original)))) as provider:
        result = provider.revalidate(original, HWND)
    assert result.status == status and result.drift_px == pytest.approx(distance)


@pytest.mark.parametrize(("live", "status"), [
    (replace(SAVE, name="Delete"), "renamed"),
    (replace(SAVE, runtime_id=(3,), name="Delete"), "renamed"),
    (replace(SAVE, name=" SAVE\n"), "ok"),
    (replace(SAVE, is_enabled=False), "disabled"),
    (replace(SAVE, runtime_id=(), automation_id="", name="Other"), "missing"),
    (shifted(41, runtime_id=(), automation_id=""), "missing"),
    (replace(SAVE, is_password=True, name="secret"), "ok"),
])
def test_revalidation_states(live, status):
    with Tier0Provider(backend=FakeBackend(Node(live))) as provider:
        result = provider.revalidate(SAVE)
    assert result.status == status
    if status == "missing":
        assert result.candidate is result.match_kind is None


def test_mask_and_empty_ids_cannot_identify_an_unrelated_password():
    original = replace(SAVE, runtime_id=(), automation_id="", is_password=True)
    with Tier0Provider(backend=FakeBackend(Node(original))) as provider:
        assert provider.revalidate(original).status == "missing"


class COMError(Exception):
    def __init__(self, hresult):
        self.hresult = hresult


@pytest.mark.parametrize(("exc", "status"), [
    (COMError(-2147467259), "error"), (RuntimeError("provider failed"), "error"),
    (COMError(-2147024891), "blocked_integrity"), (COMError(0x80131505), "timeout"),
])
def test_backend_errors_do_not_escape_or_kill_worker(exc, status):
    backend = FakeBackend(Node())

    def fail(node):
        raise exc

    backend.on_read = fail
    with Tier0Provider(backend=backend) as provider:
        failed = provider.snapshot(HWND)
        assert failed.status == status and isinstance(failed.error, str)
        assert provider.revalidate(SAVE).status == status
        backend.on_read = None
        recovered = provider.snapshot(HWND)
    assert recovered.status == "ok" and recovered.candidates == (SAVE,)
    assert len(backend.threads) == 1
