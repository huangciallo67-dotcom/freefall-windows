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
ROOT = replace(SAVE, runtime_id=(99,), automation_id="main", control_type="Window")


def bound(cand=SAVE, parent=ROOT):
    return replace(cand, hwnd=HWND, parent_runtime_id=parent.runtime_id,
                   parent_key=f"{parent.control_type}:{parent.automation_id}")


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
        self.tree = Node(ROOT, nodes, HWND)
        self.calls = []
        self.threads = set()
        self.pid = PID
        self.blocked = set()
        self.unknown = set()
        self.path = ()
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

    def integrity_status(self, pid):
        self.record("integrity", pid)
        if pid in self.unknown:
            return "unknown"
        return "blocked_integrity" if pid in self.blocked else "allowed"

    def container(self, element):
        return element.data.runtime_id, f"{element.data.control_type}:{element.data.automation_id}"

    def element_from_point(self, x, y, remaining_ms):
        self.record("point", x, y, remaining_ms())
        return self.path[0] if self.path else None

    def parent(self, element, remaining_ms):
        self.record("parent", remaining_ms())
        return next((p for child, p in zip(self.path, self.path[1:]) if child is element), None)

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
        assert provider.snapshot(HWND).candidates == (bound(),)
        assert provider.revalidate(SAVE).status == "ok"
        backend.path = (Node(),)
        assert provider.verify_point(bound(), *SAVE.rect.center).status == "ok"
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


def test_cache_is_limited_to_metadata_and_direct_children(monkeypatch, tmp_path):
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
    gen = SimpleNamespace(__path__=["original"])
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setitem(sys.modules, "comtypes", SimpleNamespace(client=module, gen=gen))
    monkeypatch.setitem(sys.modules, "comtypes.client", module)
    root = client.ElementFromHandleBuildCache.return_value = Node(ROOT)
    child = Node()
    walker = client.ControlViewWalker
    walker.GetFirstChildElementBuildCache.side_effect = [child, None, child]
    walker.GetNextSiblingElementBuildCache.return_value = None
    adapter = uia._RealUiaComBackend()
    adapter._client = None
    backend = FakeBackend()
    backend.root = adapter.root
    backend.children = adapter.children
    with Tier0Provider(backend=backend) as provider:
        assert provider.snapshot(HWND).candidates == (bound(),)
        capped = provider.snapshot(HWND, max_candidates=1)
        assert capped.truncated and capped.candidates == (bound(),)
    cache = client.CreateCacheRequest.return_value
    assert cache.TreeScope == 1
    assert len(cache.method_calls) == len(properties)
    cache.AddProperty.assert_has_calls([call(prop) for prop in properties], any_order=True)
    assert gen.__path__ == [str(tmp_path / "freefall-windows" / "comtypes_gen"), "original"]
    assert module.gen_dir == gen.__path__[0]
    assert walker.method_calls == [
        call.GetFirstChildElementBuildCache(root, cache),
        call.GetFirstChildElementBuildCache(child, cache),
        call.GetNextSiblingElementBuildCache(child, cache),
        call.GetFirstChildElementBuildCache(root, cache),
    ]
    adapter.element_from_point(-15, 4, lambda: 80)
    point, used_cache = client.ElementFromPointBuildCache.call_args.args
    assert (point.x, point.y, used_cache) == (-15, 4, cache)
    adapter.parent(child, lambda: 60)
    walker.GetParentElementBuildCache.assert_called_once_with(child, cache)
    assert 0 < client.ConnectionTimeout <= client.TransactionTimeout <= 400


def test_filters_invalid_rects_and_offscreen_but_keeps_visible_descendants_and_disabled():
    bad = ((0, 0, 0, 0), (2, 2, 2, 9), (0, 4, 1, 4), (5, 0, 1, 8), (0, 9, 3, 8))
    for bounds in bad:
        with pytest.raises(ValueError):
            Rect(*bounds)
    disabled = replace(SAVE, is_enabled=False)
    backend = FakeBackend(
        *(Node(replace(SAVE, automation_id=str(i))) for i in range(len(bad))),
        Node(replace(SAVE, is_offscreen=True), (Node(disabled),)),
    )
    def read(node):
        if node.data.automation_id.isdigit():
            raw = SimpleNamespace(**dict(zip(("left", "top", "right", "bottom"), bad[int(node.data.automation_id)])))
            return uia._RealUiaComBackend().candidate(SimpleNamespace(CachedIsPassword=False, CachedBoundingRectangle=raw))
        return node.data

    backend.on_read = read
    with Tier0Provider(backend=backend) as provider:
        result = provider.snapshot(HWND)
    assert result.status == "ok" and result.candidates == (bound(disabled, SAVE),)
    assert result.drop_stats == uia.DropStats(dropped_zero_rect=5, dropped_offscreen=1)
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
    assert result.candidates == (bound(ControlCandidate((5, 7), "pin", "[PASSWORD]", "Edit", SAVE.rect,
                                                       True, False, True)),)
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
    assert result.candidates == (bound(),) and result.visited_nodes == 3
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


def test_late_result_and_busy_request_cannot_pollute_next_call():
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
            assert queued.status == "busy"
        finally:
            release.set()
        with provider._slot:
            assert provider._slot.wait_for(lambda: provider._active is None, timeout=1)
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


def test_revalidation_strict_precedence_normalization_and_unique_name():
    by_name = shifted(5, runtime_id=(), automation_id="", name="  ＳＡＶＥ  ")
    by_auto = shifted(12, runtime_id=(77,))
    by_id = shifted(18, automation_id="other")
    backend = FakeBackend(Node(by_name), Node(by_auto), Node(by_id))
    with Tier0Provider(backend=backend) as provider:
        first = provider.revalidate(SAVE)
        second = provider.revalidate(bound(replace(SAVE, runtime_id=())))
        weak = bound(replace(SAVE, runtime_id=(), automation_id=""))
        assert provider.revalidate(weak).status == "ambiguous"
        backend.tree = Node(ROOT, (Node(by_name),))
        third = provider.revalidate(weak)
    assert (first.status, first.match_kind, first.candidate) == ("ok", "runtime_id", bound(by_id))
    assert (second.status, second.match_kind, second.candidate) == ("ok", "automation_id", bound(by_auto))
    assert (third.status, third.match_kind, third.candidate) == ("ok", "name+nearby", bound(by_name))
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
    (replace(SAVE, runtime_id=(3,), name="Delete"), "missing"),
    (replace(SAVE, name=" SAVE\n"), "ok"),
    (replace(SAVE, is_enabled=False), "disabled"),
    (replace(SAVE, runtime_id=(), automation_id="", name="Other"), "missing"),
    (shifted(41, runtime_id=(), automation_id=""), "missing"),
    (replace(SAVE, is_password=True, name="secret"), "identity_mismatch"),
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
    assert recovered.status == "ok" and recovered.candidates == (bound(),)
    assert len(backend.threads) == 1


@pytest.mark.parametrize("value", [True, False, 3.5, float("nan"), float("inf"), "5", None])
def test_rect_rejects_non_integer_bounds_and_decoder_drops_them(value):
    with pytest.raises(TypeError):
        Rect(-10, value, 5, 20)
    raw = SimpleNamespace(left=-10, top=value, right=5, bottom=20)
    element = SimpleNamespace(CachedIsPassword=False, CachedBoundingRectangle=raw)
    assert uia._RealUiaComBackend().candidate(element) is None
    assert Rect(-1920, -200, -1800, -160).center == (-1860, -180)


def test_foreground_binding_and_truncated_revalidation():
    backend = FakeBackend(Node(), Node(shifted(5, runtime_id=(9,))))
    with Tier0Provider(backend=backend) as provider:
        snap = provider.snapshot(0)
        assert snap.hwnd == HWND and all(c.hwnd == HWND for c in snap.candidates)
        assert provider.revalidate(snap.candidates[0], HWND + 1).status == "missing"
        assert provider.verify_point(snap.candidates[0], *SAVE.rect.center, hwnd=HWND + 1).status == "identity_mismatch"
        assert not any(c[0] == "point" for c in backend.calls)
    with Tier0Provider(backend=backend, max_visited=1) as provider:
        result = provider.revalidate(bound())
        assert result.status == "incomplete" and result.candidate is None
    with Tier0Provider(backend=backend, max_depth=0) as provider:
        assert provider.revalidate(bound()).status == "incomplete"


def test_strong_id_never_downgrades_or_selects_nearest_duplicate():
    assert uia._match(SAVE, (replace(SAVE, runtime_id=(1,)),)).status == "missing"
    assert uia._match(SAVE, (replace(SAVE, runtime_id=(), automation_id=""),)).status == "missing"
    assert uia._match(SAVE, (SAVE, shifted(120))).status == "ambiguous"


@pytest.mark.parametrize("automation_id", ["", "save"])
def test_weak_id_requires_unique_sibling_of_same_type_and_matching_parent(automation_id):
    weak = bound(replace(SAVE, runtime_id=(), automation_id=automation_id))
    others = (replace(weak, parent_runtime_id=(3,)), replace(weak, parent_key="Window:other"),
              replace(weak, control_type="Hyperlink"))
    assert uia._match(weak, others).status == "missing"
    assert uia._match(weak, (*others, weak)).status == "ok"
    assert uia._match(weak, (*others, weak, shifted(1, original=weak))).status == "ambiguous"
    backend = FakeBackend()
    with Tier0Provider(backend=backend) as provider:
        for parent, status in [(ROOT, "ok"), (replace(ROOT, runtime_id=(2,)), "missing"),
                               (replace(ROOT, automation_id="other"), "missing")]:
            backend.path = (Node(weak), Node(parent, hwnd=HWND))
            assert provider.verify_point(weak, *weak.rect.center).status == status
        backend.path = (Node(weak),)
        assert provider.verify_point(weak, *weak.rect.center).status != "ok"
        backend.path = (Node(weak), Node(ROOT))
        assert provider.verify_point(weak, *weak.rect.center).status == "missing"
        backend.path += (Node(ROOT, hwnd=HWND),)
        assert provider.verify_point(weak, *weak.rect.center).status == "ok"
        assert provider.verify_point(replace(weak, hwnd=0), *weak.rect.center).status != "ok"


@pytest.mark.parametrize("stage", ["first", "next"])
def test_tree_walker_deadline_brackets_every_pull(stage):
    adapter = uia._RealUiaComBackend()
    adapter._cache, adapter._client = object(), SimpleNamespace()
    adapter._walker = Mock()
    events = []

    def remaining():
        events.append("check")
        if len(events) > 1 and events[-2] == stage:
            raise TimeoutError
        return 75

    def native(name):
        def step(*args):
            assert events[-1] == "check"
            events.append(name)
            return Node()
        return step

    adapter._walker.GetFirstChildElementBuildCache.side_effect = native("first")
    adapter._walker.GetNextSiblingElementBuildCache.side_effect = native("next")
    iterator = adapter.children(Node(ROOT), remaining)
    if stage == "next":
        assert next(iterator) == Node()
        assert events[-2:] == ["first", "check"]
    with pytest.raises(TimeoutError):
        next(iterator)
    assert events[-2:] == [stage, "check"]
    assert adapter._client.TransactionTimeout == 75


@pytest.mark.parametrize("budget,connection,transaction", [(80, 50, 80), (20, 50, 50), (400, 100, 400)])
def test_automation2_timeout_properties_respect_windows_minimum(budget, connection, transaction):
    adapter = uia._RealUiaComBackend()
    adapter._client = SimpleNamespace()
    adapter._timeouts(budget)
    assert adapter._client.ConnectionTimeout == connection
    assert adapter._client.TransactionTimeout == transaction


@pytest.mark.parametrize("pid", [0, -1, PID + 7])
def test_unresolved_integrity_prunes_root_child_and_hit_ancestry(pid):
    backend = FakeBackend(Node(children=(Node(),), pid=pid), Node())
    backend.unknown.add(pid)
    backend.pid = pid
    with Tier0Provider(backend=backend, self_hwnds=[888]) as provider:
        root = provider.snapshot(0)
        assert root.status == "empty_tree" and root.drop_stats.dropped_pid_unknown == 1
        assert not any(c[0] == "root" for c in backend.calls)
        backend.pid = PID
        snap = provider.snapshot(0)
        assert snap.candidates == (bound(),) and snap.drop_stats.dropped_pid_unknown == 1
        assert snap.visited_nodes == 2 and backend.yielded == 2
        decorative = Node(replace(SAVE, runtime_id=(42,), control_type="Text"))
        for unsafe in (Node(pid=pid), Node(pid=os.getpid()), Node(hwnd=888)):
            for path in [(unsafe,), (decorative, unsafe)]:
                backend.path = path
                assert provider.verify_point(bound(), *SAVE.rect.center).status != "ok"
        backend.blocked.add(PID + 9)
        backend.path = (decorative, Node(pid=PID + 9))
        assert provider.verify_point(bound(), *SAVE.rect.center).status == "blocked_integrity"


def test_production_integrity_is_tri_state(monkeypatch):
    from freefall import _win32

    helper = Mock(return_value=False)
    monkeypatch.setattr(_win32, "_check_pid_uipi_blocked", helper)
    assert uia._integrity_status(0) == "unknown"
    helper.assert_not_called()
    assert uia._integrity_status(PID) == "allowed"
    helper.return_value = True
    assert uia._integrity_status(PID) == "blocked_integrity"
    for error in (RuntimeError(), AttributeError(), ImportError(), OSError()):
        helper.side_effect = error
        assert uia._integrity_status(PID) == "unknown"
    helper.side_effect = COMError(0x80070005)
    assert uia._integrity_status(PID) == "blocked_integrity"
    monkeypatch.delattr(_win32, "_check_pid_uipi_blocked")
    assert uia._integrity_status(PID) == "unknown"


@pytest.mark.parametrize("stage", ["cache", "module", "factory", "query", "request", "walker"])
def test_initialization_access_denied_is_unsupported_not_uipi(monkeypatch, tmp_path, stage):
    from unittest.mock import PropertyMock

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    module = Mock()
    gen = SimpleNamespace(__path__=[])
    monkeypatch.setitem(sys.modules, "comtypes", SimpleNamespace(client=module, gen=gen))
    factory = module.CreateObject
    client = factory.return_value.QueryInterface.return_value
    if stage == "cache":
        monkeypatch.setattr(uia.tempfile, "NamedTemporaryFile", Mock(side_effect=PermissionError()))
    elif stage == "walker":
        monkeypatch.setattr(type(client), "ControlViewWalker", PropertyMock(side_effect=PermissionError()),
                            raising=False)
    else:
        {"module": module.GetModule, "factory": factory, "query": factory.return_value.QueryInterface,
         "request": client.CreateCacheRequest}[stage].side_effect = PermissionError()
    backend = FakeBackend()
    adapter = uia._RealUiaComBackend()
    adapter._client = None
    backend.root = adapter.root
    backend.element_from_point = adapter.element_from_point
    with Tier0Provider(backend=backend) as provider:
        assert provider.snapshot(HWND).status == "unsupported"
        assert provider.verify_point(bound(), *SAVE.rect.center).status == "unsupported"
    if stage == "cache":
        module.GetModule.assert_not_called()
    else:
        assert module.gen_dir == str(tmp_path / "freefall-windows" / "comtypes_gen")


@pytest.mark.parametrize("stage", ["snapshot", "verify_point"])
def test_single_flight_cancel_wakes_waiter_preserves_breaker_and_daemon(stage):
    entered, release = threading.Event(), threading.Event()
    backend = FakeBackend(Node())

    def slow(*args):
        entered.set()
        assert release.wait(2)
        return Node() if stage == "verify_point" else backend.tree

    with Tier0Provider(backend=backend, failure_threshold=2) as provider, ThreadPoolExecutor(1) as pool:
        worker = provider._thread
        backend.on_root = Mock(side_effect=TimeoutError)
        assert provider.snapshot(HWND).status == "timeout"
        backend.on_root = None
        if stage == "snapshot":
            backend.on_root = slow
            pending = pool.submit(provider.snapshot, HWND, generation=0)
        else:
            backend.element_from_point = slow
            pending = pool.submit(provider.verify_point, bound(), *SAVE.rect.center, budget_ms=400, generation=0)
        try:
            assert entered.wait(1)
            assert provider.snapshot(HWND).status == "busy"
            assert provider.revalidate(bound()).status == "busy"
            assert provider.verify_point(bound(), *SAVE.rect.center).status == "busy"
            assert provider.cancel() == 1
            assert pending.result(timeout=0.2).status == "cancelled"
            assert provider.snapshot(HWND).status == "busy"
            assert provider.verify_point(bound(), *SAVE.rect.center, generation=0).status == "cancelled"
            assert provider._timeouts == 1
        finally:
            release.set()
        with provider._slot:
            assert provider._slot.wait_for(lambda: provider._active is None, timeout=1)
        assert provider._thread is worker and worker.is_alive()
        backend.on_root = Mock(side_effect=TimeoutError)
        assert provider.snapshot(HWND, generation=1).status == "timeout"
        assert provider.cancel() == 2
        assert provider.snapshot(HWND).status == "circuit_open"
        assert len(backend.threads) == 1
    assert not worker.is_alive()


def test_deadline_includes_wait_and_rejects_late_completed_future(monkeypatch):
    clock = Clock()
    backend = FakeBackend(Node())
    backend.path = (Node(),)
    with Tier0Provider(backend=backend, clock=clock, failure_threshold=10) as provider:
        assert provider.snapshot(HWND, deadline=0).status == "timeout"
        assert provider.revalidate(bound(), deadline=-1).status == "timeout"
        assert provider.verify_point(bound(), *SAVE.rect.center, deadline=0).status == "timeout"
        assert not any(c[0] == "window" for c in backend.calls)
        original = uia.Future.result

        def late(*args, **kwargs):
            value = original(*args, **kwargs)
            clock.now += 0.025
            return value

        monkeypatch.setattr(uia.Future, "result", late)
        snap = provider.snapshot(HWND, deadline=clock.now + 0.02)
        assert snap.status == "timeout" and snap.truncated and snap.drop_stats.budget_hit
        assert snap.candidates == ()
        assert provider.revalidate(bound(), deadline=clock.now + 0.02).status == "timeout"
        assert provider.verify_point(bound(), *SAVE.rect.center, deadline=clock.now + 0.02).status == "timeout"
        assert all(c[-1] <= 21 for c in backend.calls if c[0] in {"root", "point", "children"})


ROW = replace(SAVE, control_type="ListItem", automation_id="row", rect=Rect(300, 100, 1200, 140))
LABEL = replace(ROW, control_type="Edit", runtime_id=(7,), automation_id="System.ItemNameDisplay",
                rect=Rect(320, 105, 440, 135))


@pytest.mark.parametrize("kind", ["ListItem", "DataItem", "TreeItem"])
def test_wide_row_adopts_primary_label_and_preserves_identity(kind):
    row = replace(ROW, control_type=kind)
    fallback = replace(LABEL, control_type="Text", name=" ＳＡＶＥ ", automation_id="caption",
                       runtime_id=(6,), rect=Rect(325, 108, 400, 135))
    button = replace(LABEL, control_type="Button", automation_id="more", runtime_id=(8,), name="More")
    backend = FakeBackend(Node(row, (Node(fallback), Node(LABEL), Node(button))))
    with Tier0Provider(backend=backend) as provider:
        snap = provider.snapshot(0)
        target = replace(bound(row), rect=LABEL.rect, primary_label_runtime_id=(7,),
                         primary_label_automation_id="System.ItemNameDisplay")
        assert snap.candidates == (target, bound(button, row))
        assert target.rect.center == (380, 120) and row.rect.center == (750, 120)
        assert provider.revalidate(target).candidate == target
        for path in [(Node(row),), (Node(LABEL), Node(row)), (Node(fallback), Node(row))]:
            backend.path = path
            assert provider.verify_point(target, *target.rect.center).status == "ok"
        backend.path = (Node(button), Node(row))
        assert provider.verify_point(target, *target.rect.center).status == "identity_mismatch"
        backend.path = (Node(LABEL), Node(replace(row, runtime_id=(9,))))
        assert provider.verify_point(target, *target.rect.center).status != "ok"
        backend.tree = Node(ROOT, (Node(row, (
            Node(replace(LABEL, is_offscreen=True)),
            Node(replace(LABEL, rect=Rect(250, 100, 320, 140), name="Outside")),
            Node(replace(fallback, control_type="Edit")), Node(fallback),
        )),))
        anchored = provider.snapshot(HWND).candidates[0]
        assert anchored.rect == fallback.rect and anchored.primary_label_runtime_id == (6,)
        backend.path = (Node(replace(fallback, control_type="Edit")), Node(row))
        assert provider.verify_point(anchored, *anchored.rect.center).status == "ok"


@pytest.mark.parametrize("kind", ["Button", "CheckBox", "ComboBox", "Edit", "Hyperlink", "MenuItem",
                                  "RadioButton", "Slider", "Spinner", "SplitButton", "TabItem", "Thumb",
                                  "ScrollBar", "ToolBar", "ListItem", "TreeItem", "DataItem", "Unknown"])
def test_interactive_hit_or_intermediate_control_never_clicks_through(kind):
    child = Node(replace(SAVE, runtime_id=(55,), control_type=kind))
    decorative = Node(replace(SAVE, runtime_id=(56,), control_type="Text"))
    backend = FakeBackend()
    with Tier0Provider(backend=backend) as provider:
        for path in [(child, Node()), (decorative, child, Node())]:
            backend.path = path
            assert provider.verify_point(bound(), *SAVE.rect.center).status == "identity_mismatch"
    assert sum(c[0] == "parent" for c in backend.calls) == 1


def test_unproven_hit_state_and_parent_step_bound():
    backend = FakeBackend()
    with Tier0Provider(backend=backend) as provider:
        for changed in (dict(name="Delete"), dict(is_enabled=False), dict(is_password=True),
                        dict(is_offscreen=True), dict(runtime_id=(5,)), dict(control_type="Hyperlink")):
            backend.path = (Node(replace(SAVE, **changed)),)
            assert provider.verify_point(bound(), *SAVE.rect.center).status != "ok"
        assert provider.verify_point(bound(), SAVE.rect.right, SAVE.rect.top).status == "drifted"
        decorations = tuple(Node(replace(SAVE, control_type=t, runtime_id=(i,)))
                            for i, t in enumerate(sorted(uia._DECORATIVE)))
        backend.path = (*decorations, Node())
        assert provider.verify_point(bound(), *SAVE.rect.center).status == "missing"
        assert sum(c[0] == "parent" for c in backend.calls) == 8
        backend.path = (*decorations[1:], Node())
        assert provider.verify_point(bound(), *SAVE.rect.center).status == "ok"


def test_electron_drop_stats_negative_ttl_window_title_pid_and_fresh_probe():
    clock = Clock()
    backend = FakeBackend(
        Node(replace(SAVE, control_type="Pane"), (Node(replace(SAVE, name=" \t ")),)),
        Node(replace(SAVE, is_offscreen=True)), Node(pid=0, children=(Node(),)),
        Node(replace(SAVE, automation_id="invalid")),
    )
    backend.on_read = lambda node: None if node.data.automation_id == "invalid" else node.data
    backend.window_info = Mock(return_value=(HWND, PID, "Electron"))
    with Tier0Provider(backend=backend, clock=clock, negative_cache_ttl_s=2) as provider:
        first = provider.snapshot(0)
        assert first.status == "empty_tree" and first.visited_nodes == 5 and not first.negative_cache_hit
        assert first.drop_stats == uia.DropStats(1, 1, 1, 1, 1, False)
        with pytest.raises(FrozenInstanceError):
            first.drop_stats.budget_hit = True
        clock.now = 1.999
        hit = provider.snapshot(HWND)
        assert hit.status == "empty_tree" and hit.negative_cache_hit and hit.hwnd == HWND
        assert hit.visited_nodes == 0 and not hit.truncated and hit.drop_stats == uia.DropStats()
        assert backend.yielded == 5
        clock.now = 2.0
        assert not provider.snapshot(HWND).negative_cache_hit
        backend.window_info.return_value = (HWND, PID, "New tab")
        assert not provider.snapshot(HWND).negative_cache_hit
        backend.window_info.return_value = (HWND, PID + 1, "New tab")
        assert not provider.snapshot(HWND).negative_cache_hit
        assert backend.yielded == 20
        backend.blocked.add(PID + 1)
        assert provider.snapshot(HWND).status == "blocked_integrity"
        backend.blocked.clear()
        backend.tree = Node(ROOT, (Node(),))
        assert provider.revalidate(bound()).status == "ok"
        assert provider.snapshot(HWND).candidates == (bound(),)


def test_no_negative_cache_when_disabled_or_nothing_visited():
    for nodes, ttl in [([], 20), ([Node(replace(SAVE, name=""))], 0)]:
        backend = FakeBackend(*nodes)
        with Tier0Provider(backend=backend, negative_cache_ttl_s=ttl) as provider:
            for _ in range(2):
                snap = provider.snapshot(0)
                assert snap.status == "empty_tree" and not snap.negative_cache_hit
        assert sum(c[0] == "root" for c in backend.calls) == 2


def test_benchmark_measures_real_fallback_path_and_reports_each_run(monkeypatch):
    from scripts import bench_uia_tier0 as bench
    from PIL import Image

    clock = Clock()
    monkeypatch.setattr(bench, "time", SimpleNamespace(perf_counter=clock))
    monkeypatch.setattr(bench, "ensure_dpi_aware", Mock())
    monkeypatch.setattr(bench, "_foreground_hwnd_and_rect", lambda: (HWND, None))
    monkeypatch.setattr(bench, "list_displays", lambda: [SimpleNamespace(width_pt=100, height_pt=100)])
    monkeypatch.setattr(bench, "warm_up_ocr", Mock())
    cap = Mock(supports_wgc_frame=True)
    cap.grab.return_value = Image.new("RGB", (100, 100))
    monkeypatch.setattr(bench, "make_backend", lambda mode: cap)

    def read(crop):
        clock.now += 0.030
        return [object()]

    recognize = Mock(side_effect=read)
    monkeypatch.setattr(bench, "_run_winrt_pass", recognize)
    snaps = iter([
        SnapshotResult("empty_tree", HWND, (), 3, False, 5, drop_stats=uia.DropStats(2, 1)),
        SnapshotResult("empty_tree", HWND, (), 0, False, 5, negative_cache_hit=True),
        SnapshotResult("timeout", HWND, (), 1, True, 5, drop_stats=uia.DropStats(budget_hit=True)),
        SnapshotResult("ok", HWND, (bound(),), 1, False, 5),
    ])

    def snapshot(*args, **kwargs):
        clock.now += 0.005
        return next(snaps)

    provider = Mock(snapshot=snapshot)
    from contextlib import nullcontext

    monkeypatch.setattr(bench, "Tier0Provider", lambda: nullcontext(provider))
    result = bench.run_benchmark("tier0", "test", 4)
    assert cap.grab.call_count == recognize.call_count == 3
    assert result["latencies_ms"] == [35, 35, 35, 5]
    assert [r["status"] for r in result["records"]] == ["empty_tree", "empty_tree", "timeout", "ok"]
    assert all(set(vars(uia.DropStats())) <= record.keys() for record in result["records"])
    assert result["totals"]["fallback_used"] == 3 and result["averages"]["e2e_ms"] == 27.5
    assert result["totals"]["negative_cache_hit"] == result["totals"]["budget_hit"] == 1
    assert result["totals"]["dropped_empty_name"] == 2 and result["totals"]["dropped_control_type"] == 1
    cap.close.assert_called_once()
    baseline = bench.run_benchmark("baseline", "test", 2)
    assert baseline["latencies_ms"] == [30, 30] and baseline["totals"]["fallback_used"] == 0


def test_local_startup_error_and_target_access_denied_remain_distinct():
    backend = FakeBackend(Node())
    backend.co_initialize_ex = Mock(side_effect=PermissionError())
    with Tier0Provider(backend=backend) as provider:
        assert provider.snapshot(HWND).status == "unsupported"
    backend = FakeBackend(Node())
    backend.element_from_point = Mock(side_effect=PermissionError())
    with Tier0Provider(backend=backend) as provider:
        assert provider.verify_point(bound(), *SAVE.rect.center).status == "blocked_integrity"
        backend.element_from_point = Mock(return_value=Node(replace(SAVE, is_enabled=False)))
        assert provider.verify_point(bound(), *SAVE.rect.center).status == "disabled"
        backend.element_from_point = Mock(return_value=Node(replace(SAVE, hwnd=HWND + 1)))
        assert provider.verify_point(bound(), *SAVE.rect.center).status != "ok"


def test_expired_half_open_probe_cancel_preserves_breaker_state():
    entered, release = threading.Event(), threading.Event()
    clock = Clock()
    backend = FakeBackend(Node())

    def slow(hwnd):
        entered.set()
        assert release.wait(2)
        return backend.tree

    with Tier0Provider(backend=backend, clock=clock, failure_threshold=1) as provider, ThreadPoolExecutor(1) as pool:
        backend.on_root = Mock(side_effect=TimeoutError)
        assert provider.snapshot(HWND).status == "timeout"
        clock.now = 15.0
        backend.on_root = slow
        future = pool.submit(provider.snapshot, HWND)
        try:
            assert entered.wait(1)
            provider.cancel()
            assert future.result(timeout=0.2).status == "cancelled"
            assert provider._open_until == 15.0 and provider._timeouts == 1
        finally:
            release.set()
        with provider._slot:
            assert provider._slot.wait_for(lambda: provider._active is None, timeout=1)
        backend.on_root = None
        assert provider.snapshot(HWND).status == "ok"
        assert provider._open_until is None and provider._timeouts == 0
