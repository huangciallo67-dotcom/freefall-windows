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
        branch = Node(replace(SAVE, runtime_id=()), children=(branch,))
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
    backend = FakeBackend(*([replace(node, data=replace(node.data, runtime_id=()))] * 4000))
    with Tier0Provider(backend=backend, max_candidates=9999, max_visited=9999) as provider:
        result = provider.snapshot(HWND, max_candidates=9999, max_visited=9999)
    assert result.truncated and len(result.candidates) == count
    assert result.visited_nodes == backend.yielded == visited


def test_per_request_and_constructor_caps_can_tighten_limits():
    backend = FakeBackend(*(Node(replace(SAVE, runtime_id=(i,))) for i in range(3)))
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
    properties = {30000, 30011, 30005, 30003, 30001, 30010, 30022, 30019, 30002, 30020, 30009, 30031}
    library = SimpleNamespace(CLSID_CUIAutomation8=object(), IUIAutomation2=object())
    client = Mock()
    factory = Mock(return_value=client)
    module = SimpleNamespace(GetModule=Mock(side_effect=AssertionError), gen_dir="original")
    gen = SimpleNamespace(__path__=["original"])
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    com = SimpleNamespace(client=module, gen=gen, CoCreateInstance=factory)
    monkeypatch.setitem(sys.modules, "comtypes", com)
    monkeypatch.setitem(sys.modules, "comtypes.client", module)
    monkeypatch.setattr(uia.static, "load_uia_static_bindings", lambda: library)
    root = client.ElementFromHandleBuildCache.return_value = Node(ROOT)
    child = Node()
    walker = client.ControlViewWalker
    walker.GetFirstChildElementBuildCache.side_effect = [child, None, child]
    walker.GetNextSiblingElementBuildCache.return_value = None
    adapter = uia._RealUiaComBackend()
    adapter._client = None
    adapter._com = com
    backend = FakeBackend()
    backend.root = adapter.root
    backend.children = adapter.children
    with Tier0Provider(backend=backend) as provider:
        assert provider.snapshot(HWND).candidates == (bound(),)
        capped = provider.snapshot(HWND, max_candidates=1)
        assert capped.truncated and capped.candidates == (bound(),)
    cache = client.CreateCacheRequest.return_value
    assert adapter._not_supported is client.ReservedNotSupportedValue
    assert cache.TreeScope == 1
    assert len(cache.method_calls) == len(properties)
    cache.AddProperty.assert_has_calls([call(prop) for prop in properties], any_order=True)
    factory.assert_called_once_with(library.CLSID_CUIAutomation8, interface=library.IUIAutomation2)
    module.GetModule.assert_not_called()
    assert gen.__path__ == ["original"] and module.gen_dir == "original"
    assert not list(tmp_path.iterdir())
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
        *(Node(replace(SAVE, automation_id=str(i), runtime_id=(i,))) for i in range(len(bad))),
        Node(replace(SAVE, is_offscreen=True, runtime_id=(42,)), (Node(disabled),)),
    )
    def read(node):
        if node.data.automation_id.isdigit():
            raw = SimpleNamespace(**dict(zip(("left", "top", "right", "bottom"), bad[int(node.data.automation_id)])))
            return uia._RealUiaComBackend().candidate(SimpleNamespace(CachedIsPassword=False, CachedBoundingRectangle=raw))
        return node.data

    backend.on_read = read
    with Tier0Provider(backend=backend) as provider:
        result = provider.snapshot(HWND)
    assert result.status == "ok" and result.candidates == (bound(disabled, replace(SAVE, runtime_id=(42,))),)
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
        return Node(ROOT, children=(Node(replace(SAVE, name=str(hwnd))),))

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

    backend.window_info = lambda hwnd: (hwnd or 1, 1000 + (hwnd or 1))
    backend.window_pid = Mock(side_effect=lambda hwnd: 1000 + hwnd)

    def timed_root(hwnd):
        if hwnd == 1 and clock.now < 15:
            raise TimeoutError
        if hwnd == 1:
            entered.set()
            assert release.wait(2)
        return backend.tree

    backend.on_root = timed_root
    with Tier0Provider(backend=backend, clock=clock) as provider:
        assert provider.revalidate(SAVE, 1).status == "timeout"
        assert provider.snapshot(3).status == "ok"
        for _ in range(2):
            assert provider.snapshot(1).status == "timeout"
        calls = len(backend.calls)
        assert provider.revalidate(SAVE, 1).status == "circuit_open"
        backend.window_pid.assert_called_once_with(1)
        assert len(backend.calls) == calls
        assert provider.snapshot(3).status == "ok"
        count = sum(c[0] == "root" for c in backend.calls)
        clock.now = 14.999
        assert provider.snapshot(1).status == provider.snapshot(0).status == "circuit_open"
        assert sum(c[0] == "root" for c in backend.calls) == count
        clock.now = 15.0
        with ThreadPoolExecutor(max_workers=1) as pool:
            probe = pool.submit(provider.snapshot, 1)
            try:
                assert entered.wait(1)
                concurrent = provider.snapshot(1)
                assert concurrent.status == "circuit_open"
                assert provider.snapshot(3).status == "busy"
            finally:
                release.set()
            success = probe.result(timeout=1)
        assert success.status == "ok" and success.request_id < concurrent.request_id
        assert provider.snapshot(1).status == provider.snapshot(3).status == "ok"


def test_failed_probe_reopens_for_a_full_cooldown():
    clock = Clock()
    backend = FakeBackend(Node())
    with Tier0Provider(backend=backend, clock=clock, failure_threshold=1) as provider:
        assert provider.snapshot(HWND, 0).status == "timeout"
        backend.on_root = Mock(side_effect=TimeoutError)
        assert provider.snapshot(HWND).status == "timeout"
        clock.now = 15
        assert provider.snapshot(HWND).status == "timeout"
        backend.on_root = None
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
        assert root.status == "unknown_integrity" and root.drop_stats.dropped_pid_unknown == 1
        assert provider.revalidate(bound()).status == "unknown_integrity"
        assert provider.verify_point(bound(), *SAVE.rect.center).status == "unknown_integrity"
        assert not any(c[0] == "root" for c in backend.calls)
        backend.pid = PID
        snap = provider.snapshot(0)
        assert snap.candidates == (bound(),) and snap.drop_stats.dropped_pid_unknown == 1
        assert snap.visited_nodes == 2 and backend.yielded == 2
        target = replace(bound(ROW), primary_label_runtime_id=LABEL.runtime_id)
        for unsafe in (Node(pid=pid), Node(pid=os.getpid()), Node(hwnd=888)):
            backend.path = (unsafe,)
            expected = "unknown_integrity" if unsafe.pid == pid else "missing"
            assert provider.verify_point(bound(), *SAVE.rect.center).status == expected
            backend.path = (Node(LABEL), replace(unsafe, data=ROW))
            expected = "unknown_integrity" if unsafe.pid == pid else "identity_mismatch"
            assert provider.verify_point(target, *LABEL.rect.center).status == expected
        backend.blocked.add(PID + 9)
        backend.path = (Node(LABEL), Node(ROW, pid=PID + 9))
        assert provider.verify_point(target, *LABEL.rect.center).status == "blocked_integrity"
        assert sum(c[0] == "parent" for c in backend.calls) == 4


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


@pytest.mark.parametrize("stage", ["cache", "module", "factory", "scope", "request", "walker"])
def test_initialization_access_denied_is_unsupported_not_uipi(monkeypatch, tmp_path, stage):
    from unittest.mock import PropertyMock

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    module = Mock(gen_dir="original")
    gen = SimpleNamespace(__path__=["original"])
    com = SimpleNamespace(client=module, gen=gen, CoCreateInstance=Mock())
    monkeypatch.setitem(sys.modules, "comtypes", com)
    bindings = Mock()
    monkeypatch.setattr(uia.static, "load_uia_static_bindings", bindings)
    factory = com.CoCreateInstance
    client = factory.return_value
    cache = client.CreateCacheRequest.return_value
    if stage in {"walker", "scope"}:
        obj, name = (client, "ControlViewWalker") if stage == "walker" else (cache, "TreeScope")
        monkeypatch.setattr(type(obj), name, PropertyMock(side_effect=PermissionError()), raising=False)
    else:
        {"module": bindings, "factory": factory, "cache": cache.AddProperty,
         "request": client.CreateCacheRequest}[stage].side_effect = PermissionError()
    backend = FakeBackend()
    adapter = uia._RealUiaComBackend()
    adapter._client = None
    adapter._com = com
    backend.root = adapter.root
    backend.element_from_point = adapter.element_from_point
    with Tier0Provider(backend=backend) as provider:
        assert provider.snapshot(HWND).status == "unsupported"
        assert provider.verify_point(bound(), *SAVE.rect.center).status == "unsupported"
    module.GetModule.assert_not_called()
    assert module.gen_dir == "original" and gen.__path__ == ["original"]
    assert not list(tmp_path.iterdir())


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
            assert provider._windows[HWND, PID].failures == 1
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


def test_missing_foreground_is_terminal_for_all_requests():
    backend = FakeBackend(Node())
    backend.window_info = Mock(return_value=(0, 0))
    with Tier0Provider(backend=backend) as provider:
        assert provider.snapshot(0).status == "unknown_integrity"
        assert provider.revalidate(bound()).status == "unknown_integrity"
        assert provider.verify_point(bound(), *SAVE.rect.center).status == "unknown_integrity"
        assert not any(c[0] in {"root", "point"} for c in backend.calls)


@pytest.mark.parametrize("status", [
    "blocked_integrity", "unknown_integrity", "disabled", "ambiguous", "identity_mismatch", "renamed",
])
def test_dispatch_keeps_late_completed_veto(monkeypatch, status):
    clock = Clock()
    original = uia.Future.result

    def late(future, *args, **kwargs):
        result = original(future, *args, **kwargs)
        clock.now = 1.0
        return result

    with Tier0Provider(backend=FakeBackend(), clock=clock) as provider:
        monkeypatch.setattr(provider, "_execute", lambda backend, req: RevalidateResult(status))
        monkeypatch.setattr(uia.Future, "result", late)
        assert provider.verify_point(bound(), *SAVE.rect.center).status == status


def test_snapshot_outcome_gate_atomic_claim_and_publication():
    gate = uia.SnapshotOutcomeGate()
    for status in uia.OCR_FALLBACK_STATUSES | {"ok", "cancelled"}:
        gate.publish_veto(status)
    assert gate.veto_status is None
    assert gate.claim_timeout_fallback() is None
    gate.publish_veto("unknown_integrity")
    assert gate.claim_timeout_fallback() == "unknown_integrity"
    gate.publish_veto("blocked_integrity")
    assert gate.veto_status == "blocked_integrity"

    gate = uia.SnapshotOutcomeGate()
    start = threading.Barrier(3, timeout=3)

    def publish(status):
        start.wait()
        gate.publish_veto(status)

    with ThreadPoolExecutor(max_workers=2) as pool:
        writers = [pool.submit(publish, status) for status in ("disabled", "ambiguous")]
        start.wait()
        claimed = gate.claim_timeout_fallback()
        for writer in writers:
            writer.result()
    winner = gate.veto_status
    assert winner in {"disabled", "ambiguous"}
    assert claimed in {None, winner}
    gate.publish_veto("blocked_integrity")
    assert gate.claim_timeout_fallback() == winner


@pytest.mark.parametrize("status", ["blocked_integrity", "unknown_integrity"])
@pytest.mark.parametrize("cancelled", [False, True])
def test_snapshot_worker_publishes_veto_before_completion_even_if_cancelled(monkeypatch, status, cancelled):
    backend = FakeBackend()
    gate = uia.SnapshotOutcomeGate()
    release = threading.Event()
    observed = []
    original = uia.Future.set_result

    def inspect_completion(future, result):
        observed.append((threading.current_thread(), gate.veto_status))
        original(future, result)

    def integrity(pid):
        if cancelled:
            assert release.wait(3)
        return "unknown" if status == "unknown_integrity" else status

    backend.integrity_status = integrity
    monkeypatch.setattr(uia.Future, "set_result", inspect_completion)
    with Tier0Provider(backend=backend) as provider:
        try:
            result = provider.snapshot(HWND, budget_ms=150 if cancelled else 400, outcome_gate=gate)
            if cancelled:
                assert result.status == "timeout" and provider._active.future.cancelled()
                assert gate.claim_timeout_fallback() is None
            else:
                assert result.status == status
        finally:
            release.set()
        with provider._slot:
            assert provider._slot.wait_for(lambda: provider._active is None, timeout=2)
        assert gate.veto_status == status
        assert observed == ([] if cancelled else [(provider._thread, status)])


@pytest.mark.parametrize("status", ["blocked_integrity", "unknown_integrity", "disabled"])
@pytest.mark.parametrize("race", ["deadline", "wait_timeout", "released_slot"])
def test_dispatch_recovers_completed_snapshot_veto_after_deadline(monkeypatch, status, race):
    clock = Clock()
    original = uia.Future.result
    verdict = SnapshotResult(status, HWND, (), 0, False, 1)

    def wait(future, timeout=None):
        completed = original(future, timeout=timeout)
        if timeout is not None:
            clock.now = 0.4 if race == "deadline" else 0.401
            if race == "released_slot":
                with provider._slot:
                    assert provider._active.future is future
                    provider._active = None
                    provider._slot.notify_all()
            if race != "deadline":
                raise TimeoutError
        return completed

    with Tier0Provider(backend=FakeBackend(), clock=clock) as provider:
        monkeypatch.setattr(provider, "_execute", lambda backend, req: verdict)
        monkeypatch.setattr(uia.Future, "result", wait)
        gate = uia.SnapshotOutcomeGate()
        gate.publish_veto = Mock(wraps=gate.publish_veto)
        assert provider._dispatch(HWND, 400, None, None, provider._limits, outcome_gate=gate) is verdict
        assert gate.publish_veto.call_args_list == [call(status), call(status)]
        assert gate.veto_status == status
        assert provider._active is None
        assert provider._worker_breaker.failures == 0


@pytest.mark.parametrize("hung", [False, True])
def test_snapshot_timeout_advances_resolved_window_breaker(hung):
    clock = Clock()
    backend = FakeBackend(Node())
    entered, release = threading.Event(), threading.Event()

    def slow_root(hwnd):
        entered.set()
        if hung:
            assert release.wait(2)
        else:
            clock.now = 1.0
        return backend.tree

    backend.on_root = slow_root
    with Tier0Provider(backend=backend, clock=clock, failure_threshold=1) as provider:
        try:
            result = provider.snapshot(HWND, budget_ms=100)
            assert entered.is_set() and isinstance(result, SnapshotResult)
            assert result.status == "timeout" and result.truncated and result.drop_stats.budget_hit
            window = provider._windows[HWND, PID]
            assert window.failures == 1 and window.open_until == clock.now + 15
            assert provider._worker_breaker.failures == int(hung)
            assert provider.snapshot(HWND).status == "circuit_open"
        finally:
            release.set()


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
    backend = FakeBackend(Node(row, (Node(LABEL), Node(button))))
    with Tier0Provider(backend=backend) as provider:
        snap = provider.snapshot(0)
        target = replace(bound(row), rect=LABEL.rect, primary_label_runtime_id=(7,),
                         primary_label_automation_id="System.ItemNameDisplay")
        assert snap.candidates == (target, bound(button, row))
        assert target.rect.center == (380, 120) and row.rect.center == (750, 120)
        assert provider.revalidate(target).candidate == target
        for path in [(Node(row),), (Node(LABEL), Node(row))]:
            backend.path = path
            assert provider.verify_point(target, *target.rect.center).status == "ok"
        backend.path = (Node(fallback), Node(row))
        assert provider.verify_point(target, *target.rect.center).status == "identity_mismatch"
        assert sum(c[0] == "parent" for c in backend.calls) == 1
        backend.path = (Node(button), Node(row))
        assert provider.verify_point(target, *target.rect.center).status == "identity_mismatch"
        backend.path = (Node(LABEL), Node(replace(row, runtime_id=(9,))))
        assert provider.verify_point(target, *target.rect.center).status != "ok"
        backend.tree = Node(ROOT, (Node(row, (
            Node(replace(LABEL, is_offscreen=True, runtime_id=(2,), automation_id="hidden")),
            Node(replace(LABEL, rect=Rect(250, 100, 320, 140), name="Outside")),
            Node(replace(fallback, control_type="Edit", runtime_id=(3,))), Node(fallback),
        )),))
        anchored = provider.snapshot(HWND).candidates[0]
        assert anchored.rect == fallback.rect and anchored.primary_label_runtime_id == (6,)
        backend.path = (Node(replace(fallback, control_type="Edit")), Node(row))
        assert provider.verify_point(anchored, *anchored.rect.center).status == "ok"


@pytest.mark.parametrize("kind", ["Button", "CheckBox", "ComboBox", "Edit", "Hyperlink", "MenuItem",
                                  "RadioButton", "Slider", "Spinner", "SplitButton", "TabItem", "Thumb",
                                  "ScrollBar", "ToolBar", "ListItem", "TreeItem", "DataItem", "Unknown",
                                  "Custom", "Pane", "Group", "Header", "TitleBar", "Separator", "StatusBar"])
def test_interactive_hit_or_intermediate_control_never_clicks_through(kind):
    child = Node(replace(SAVE, runtime_id=(55,), control_type=kind))
    decorative = Node(replace(SAVE, runtime_id=(56,), control_type="Text"))
    backend = FakeBackend()
    with Tier0Provider(backend=backend) as provider:
        for path in [(child, Node()), (decorative, child, Node())]:
            backend.path = path
            assert provider.verify_point(bound(), *SAVE.rect.center).status == "identity_mismatch"
    assert sum(c[0] == "parent" for c in backend.calls) == 0


@pytest.mark.parametrize("target", [ROOT, SAVE, ROW])
@pytest.mark.parametrize("kind,nonleaf", [
    ("Text", False), ("Image", False), ("Toggle", False), ("Text", True), ("Image", True),
])
def test_unbound_hit_never_asks_for_parent(target, kind, nonleaf):
    child = Node(replace(target, runtime_id=(54,), control_type=kind), (Node(),) if nonleaf else ())
    backend = FakeBackend()
    backend.path = (child, Node(target))
    with Tier0Provider(backend=backend) as provider:
        assert provider.verify_point(bound(target), *target.rect.center).status == "identity_mismatch"
    assert sum(c[0] == "parent" for c in backend.calls) == 0


def test_unproven_hit_state_and_parent_step_bound():
    backend = FakeBackend()
    with Tier0Provider(backend=backend) as provider:
        for changed in (dict(name="Delete"), dict(is_enabled=False), dict(is_password=True),
                        dict(is_offscreen=True), dict(runtime_id=(5,)), dict(control_type="Hyperlink")):
            backend.path = (Node(replace(SAVE, **changed)),)
            assert provider.verify_point(bound(), *SAVE.rect.center).status != "ok"
        assert provider.verify_point(bound(), SAVE.rect.right, SAVE.rect.top).status == "drifted"
        for kind in ("Text", "Image"):
            backend.path = (Node(replace(SAVE, control_type=kind, runtime_id=(5,))), Node())
            assert provider.verify_point(bound(), *SAVE.rect.center).status == "identity_mismatch"
        assert sum(c[0] == "parent" for c in backend.calls) == 0
        target = replace(bound(ROW), primary_label_runtime_id=LABEL.runtime_id)
        backend.path = (Node(LABEL), Node(replace(LABEL, control_type="Text", runtime_id=(6,))), Node(ROW))
        assert provider.verify_point(target, *LABEL.rect.center).status == "identity_mismatch"
        assert sum(c[0] == "parent" for c in backend.calls) == 1


def test_electron_drop_stats_negative_ttl_window_title_pid_and_fresh_probe():
    clock = Clock()
    backend = FakeBackend(
        Node(replace(SAVE, control_type="Pane", runtime_id=(1,)), (Node(replace(SAVE, name=" \t ")),)),
        Node(replace(SAVE, is_offscreen=True, runtime_id=(2,))), Node(pid=0, children=(Node(),)),
        Node(replace(SAVE, automation_id="invalid", runtime_id=(3,))),
    )
    backend.on_read = lambda node: None if node.data.automation_id == "invalid" else node.data
    backend.window_info = Mock(return_value=(HWND, PID, "Electron"))
    with Tier0Provider(backend=backend, clock=clock, negative_cache_ttl_s=2) as provider:
        first = provider.snapshot(0)
        assert first.status == "empty_tree" and first.visited_nodes == 5 and not first.negative_cache_hit
        assert first.drop_stats == uia.DropStats(1, 1, 1, 1, 1, False)
        with pytest.raises(FrozenInstanceError):
            first.drop_stats.budget_hit = True
        backend.tree = replace(backend.tree, children=tuple(n for n in backend.tree.children if n.pid))
        clean = provider.snapshot(HWND)
        assert not clean.negative_cache_hit and clean.visited_nodes == 4 and not clean.truncated
        clock.now = 1.999
        hit = provider.snapshot(HWND)
        assert hit.status == "empty_tree" and hit.negative_cache_hit and hit.hwnd == HWND
        assert hit.visited_nodes == 0 and not hit.truncated and hit.drop_stats == uia.DropStats()
        assert backend.yielded == 9
        clock.now = 2.0
        assert not provider.snapshot(HWND).negative_cache_hit
        backend.window_info.return_value = (HWND, PID, "New tab")
        assert not provider.snapshot(HWND).negative_cache_hit
        backend.window_info.return_value = (HWND, PID + 1, "New tab")
        assert not provider.snapshot(HWND).negative_cache_hit
        assert backend.yielded == 21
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
    monkeypatch.setattr(bench, "_foreground_hwnd_and_rect", lambda: (HWND, (0, 0, 100, 100)))
    monkeypatch.setattr(bench, "_window_pid", lambda hwnd: PID)
    monkeypatch.setattr(bench, "_check_capture_gate", lambda *args: (True, "allowed"))
    monkeypatch.setattr(bench, "list_displays", lambda: [SimpleNamespace(x=0, y=0, width_pt=100, height_pt=100)])
    monkeypatch.setattr(bench, "warm_up_ocr", Mock())
    cap = Mock(supports_wgc_frame=True)
    cap.grab.return_value = Image.new("RGB", (100, 100))
    monkeypatch.setattr(bench, "make_backend", lambda mode: cap)

    def read(crop):
        clock.now += 0.030
        return [SimpleNamespace(text="Save", bbox=(0, 0, 20, 20))]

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
    assert cap.grab.call_count == recognize.call_count == 4  # Three timed fallbacks plus comparison.
    assert len(result["coord_deltas"]) == 1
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
            assert provider._windows[HWND, PID].open_until == 15.0 and provider._windows[HWND, PID].failures == 1
        finally:
            release.set()
        with provider._slot:
            assert provider._slot.wait_for(lambda: provider._active is None, timeout=1)
        backend.on_root = None
        assert provider.snapshot(HWND).status == "ok"
        assert provider._windows[HWND, PID].open_until is None and provider._windows[HWND, PID].failures == 0


@pytest.mark.parametrize("kind,flags", [
    ("Text", {"is_keyboard_focusable": True}), ("Image", {"is_invokable": True}),
    ("Custom", {}), ("Pane", {}), ("Group", {}),
])
@pytest.mark.parametrize("target", [ROW, SAVE])
def test_strict_display_boundary_at_center_and_on_path(kind, flags, target):
    backend = FakeBackend()
    obstacle = Node(replace(target, runtime_id=(44,), control_type=kind, **flags))
    text = Node(replace(target, runtime_id=(45,), control_type="Text"))
    with Tier0Provider(backend=backend) as provider:
        for path in [(obstacle, Node(target)), (text, obstacle, Node(target))]:
            backend.path = path
            assert provider.verify_point(bound(target), *target.rect.center).status == "identity_mismatch"


@pytest.mark.parametrize("other", [
    replace(LABEL, runtime_id=(22,)),
    replace(LABEL, runtime_id=(22,), is_offscreen=True),
    replace(LABEL, runtime_id=(22,), name="Other"),
    replace(LABEL, runtime_id=(22,), automation_id="", control_type="Text"),
])
def test_conflicting_row_children_never_bind_or_suppress(other):
    backend = FakeBackend(Node(ROW, (Node(LABEL), Node(other))))
    with Tier0Provider(backend=backend) as provider:
        snap = provider.snapshot(HWND)
        assert not snap.truncated
        row = snap.candidates[0]
        assert row == bound(ROW) and not row.primary_label_runtime_id
        assert bound(LABEL, ROW) in snap.candidates
        if not other.is_offscreen:
            assert bound(other, ROW) in snap.candidates
        for label in (LABEL, other):
            if label.control_type == "Edit":
                backend.path = (Node(label), Node(ROW))
                assert provider.verify_point(row, *label.rect.center).status == "identity_mismatch"


@pytest.mark.parametrize("child", [
    replace(LABEL, name="Other"), replace(LABEL, name="Other", automation_id="plain"),
    replace(LABEL, automation_id="plain"), replace(LABEL, is_password=True),
    replace(LABEL, runtime_id=()), replace(LABEL, is_offscreen=True), replace(LABEL, is_enabled=False),
    replace(LABEL, rect=Rect(200, 105, 440, 135)),
])
def test_ineligible_edits_do_not_bind_or_verify(child):
    backend = FakeBackend(Node(ROW, (Node(child),)))
    backend.path = (Node(child), Node(ROW))
    with Tier0Provider(backend=backend) as provider:
        row = provider.snapshot(HWND).candidates[0]
        assert row == bound(ROW)
        assert provider.verify_point(row, *LABEL.rect.center).status == "identity_mismatch"


def test_localized_explorer_value_only_binds_exact_runtime_id_after_complete_walk():
    child = Node(replace(LABEL, name="名称"))
    backend = FakeBackend(Node(ROW, (child,)))
    backend.is_explorer_window = Mock(return_value=True)
    backend.item_display_value = Mock(return_value="  ＳＡＶＥ ")
    with Tier0Provider(backend=backend) as provider:
        partial = provider.snapshot(HWND, max_visited=2)
        assert partial.truncated and partial.candidates == (bound(ROW), bound(child.data, ROW))
        assert backend.item_display_value.call_count == 0
        snap = provider.snapshot(HWND)
        row, = snap.candidates
        assert row.rect == LABEL.rect and row.label_runtime_id == LABEL.runtime_id
        assert backend.item_display_value.call_count == 1
        assert backend.item_display_value.call_args.args[0] is child
        assert backend.item_display_value.call_args.kwargs == {"expected_pid": PID}
        backend.path = (child, Node(ROW))
        assert provider.verify_point(row, *row.rect.center).status == "ok"
        backend.path = (Node(replace(child.data, runtime_id=(12,))), Node(ROW))
        assert provider.verify_point(row, *row.rect.center).status == "identity_mismatch"
        backend.path = (child, Node(replace(ROW, runtime_id=(34,), control_type="Pane")), Node(ROW))
        assert provider.verify_point(row, *row.rect.center).status == "identity_mismatch"
        backend.item_display_value.return_value = "Other"
        assert provider.snapshot(HWND).candidates == (bound(ROW), bound(child.data, ROW))


@pytest.mark.parametrize("case", [
    "max_visited", "max_candidates", "cycle", "skipped", "nested_skip", "duplicate", "zero_rect",
    "password_duplicate", "offscreen_duplicate", "disabled_duplicate", "focusable_duplicate",
    "competing_text", "non_explorer", "no_verifier", "focusable", "invokable", "password", "matching_name",
])
def test_display_value_never_requested_without_unique_safe_explorer_cell(case):
    child = Node(replace(LABEL, name="Save" if case == "matching_name" else "名称",
                         is_keyboard_focusable=case == "focusable", is_password=case == "password",
                         is_invokable=case == "invokable"), (Node(pid=0),) if case == "nested_skip" else ())
    duplicate = Node(replace(LABEL, runtime_id=(22,), is_password=case == "password_duplicate",
                             is_enabled=case != "disabled_duplicate", is_offscreen=case == "offscreen_duplicate",
                             is_keyboard_focusable=case == "focusable_duplicate"))
    extra = {
        "cycle": (child,), "skipped": (Node(pid=0),),
        "competing_text": (Node(replace(LABEL, automation_id="", control_type="Text", runtime_id=(23,))),),
    }.get(case, (duplicate,) if case.endswith("duplicate") or case == "zero_rect" else ())
    backend = FakeBackend(Node(ROW, (child, *extra)))
    if case == "zero_rect":
        backend.on_read = lambda node: None if node is duplicate else node.data
    if case != "no_verifier":
        backend.is_explorer_window = Mock(return_value=case != "non_explorer")
    backend.item_display_value = Mock(return_value="Save")
    with Tier0Provider(backend=backend) as provider:
        snap = provider.snapshot(HWND, **({case: 2} if case.startswith("max_") else {}))
    assert snap.status == "ok"
    assert snap.candidates[0].primary_label_runtime_id == (LABEL.runtime_id if case == "matching_name" else ())
    assert backend.item_display_value.call_count == 0


@pytest.mark.parametrize("name", ["名称", ROW.name])
def test_allowed_foreign_explorer_child_never_reads_or_binds(name):
    child = Node(replace(LABEL, name=name), pid=PID + 5)
    backend = FakeBackend(Node(ROW, (child,)))
    backend.is_explorer_window = Mock(return_value=True)
    backend.item_display_value = Mock(return_value=ROW.name)
    with Tier0Provider(backend=backend) as provider:
        snap = provider.snapshot(HWND)
    assert ("integrity", child.pid) in backend.calls
    assert snap.candidates == (bound(ROW), bound(child.data, ROW))
    assert backend.item_display_value.call_count == 0


CELL_PROPS = {
    30002: "CurrentProcessId", 30019: "CurrentIsPassword", 30003: "CurrentControlType",
    30011: "CurrentAutomationId", 30010: "CurrentIsEnabled", 30022: "CurrentIsOffscreen",
    30009: "CurrentIsKeyboardFocusable", 30008: "CurrentHasKeyboardFocus", 30046: "readonly",
    30012: "CurrentClassName", 30024: "CurrentFrameworkId", 30045: "value",
}


def live_cell(readonly=False, **changes):
    fields = dict(CachedIsPassword=False, CurrentProcessId=PID, CurrentIsPassword=0, CurrentControlType=50004,
                  CurrentAutomationId="System.ItemNameDisplay", CurrentIsEnabled=True, CurrentIsOffscreen=False,
                  CurrentIsKeyboardFocusable=False, CurrentHasKeyboardFocus=0,
                  CurrentClassName="UIProperty", CurrentFrameworkId="DirectUI", readonly=readonly, value="Save")
    fields.update(changes)

    def get(prop_id, ignore_default):
        assert ignore_default == 1
        value = fields[CELL_PROPS[prop_id]]
        if isinstance(value, BaseException):
            raise value
        return value

    element = Mock(CachedIsPassword=fields["CachedIsPassword"])
    element.GetCurrentPropertyValueEx.side_effect = get
    return element


def assert_no_value_read(element):
    element.GetCurrentPropertyValue.assert_not_called()
    assert [c.args[0] for c in element.GetCurrentPropertyValueEx.call_args_list].count(30045) == 0


@pytest.mark.parametrize("changes", [
    {"CurrentProcessId": PID + 5}, {"CurrentProcessId": float(PID)}, {"CurrentProcessId": None},
    {"CachedIsPassword": True}, {"CachedIsPassword": None}, {"CurrentIsPassword": True}, {"CurrentIsPassword": None},
    {"CurrentIsKeyboardFocusable": True}, {"CurrentHasKeyboardFocus": True},
    {"CurrentIsKeyboardFocusable": 0.0}, {"CurrentHasKeyboardFocus": None},
    {"CurrentClassName": "TextBox"}, {"CurrentFrameworkId": "XAML"},
    {"CurrentControlType": 50000}, {"CurrentControlType": 50004.0}, {"CurrentAutomationId": "Other"},
    {"CurrentIsEnabled": False}, {"CurrentIsOffscreen": True},
    {"readonly": None}, {"readonly": 0.0}, {"readonly": -1}, {"readonly": RuntimeError()},
])
def test_live_cell_denial_never_reads_value(changes):
    adapter = uia._RealUiaComBackend()
    adapter._client = SimpleNamespace()
    element = live_cell(**changes)
    assert adapter.item_display_value(element, lambda: 80, expected_pid=PID) == ""
    assert_no_value_read(element)


@pytest.mark.parametrize("expected_pid", [None, False, True, 0, -1, float(PID)])
def test_invalid_expected_pid_rejected_before_any_live_read(expected_pid):
    adapter = uia._RealUiaComBackend()
    adapter._client = SimpleNamespace()
    element = live_cell()
    assert adapter.item_display_value(element, lambda: 80, expected_pid=expected_pid) == ""
    element.GetCurrentPropertyValueEx.assert_not_called()
    assert_no_value_read(element)


@pytest.mark.parametrize("prop_id", list(CELL_PROPS)[:-1])
@pytest.mark.parametrize("by_check", [True, False])
def test_unsupported_live_proof_never_reads_value(prop_id, by_check):
    adapter = uia._RealUiaComBackend()
    # A false-like sentinel must also defeat the otherwise valid password flag.
    ns = False if prop_id == 30019 else object()
    check = Mock(side_effect=lambda value: by_check and value is ns)
    adapter._client = SimpleNamespace(ReservedNotSupportedValue=object() if by_check else ns,
                                      CheckNotSupported=check)
    element = live_cell(**{CELL_PROPS[prop_id]: ns})
    assert adapter.item_display_value(element, lambda: 80, expected_pid=PID) == ""
    assert element.GetCurrentPropertyValueEx.call_args == call(prop_id, 1)
    assert check.call_args.args[0] is ns
    assert_no_value_read(element)


def test_not_supported_check_failure_and_cached_sentinel_fail_closed():
    adapter = uia._RealUiaComBackend()
    adapter._client = SimpleNamespace(CheckNotSupported=Mock(side_effect=RuntimeError))
    element = live_cell()
    assert adapter._live_prop(element, 30019, lambda: 80) == (False, None)
    assert adapter.item_display_value(element, lambda: 80, expected_pid=PID) == ""
    assert_no_value_read(element)
    adapter._client = SimpleNamespace()
    adapter._not_supported = False
    assert adapter._live_prop(live_cell(CurrentIsPassword=False), 30019, lambda: 80) == (False, None)


@pytest.mark.parametrize("error", [uia.CancelledError, TimeoutError, PermissionError])
@pytest.mark.parametrize("stage", ["timeouts", "check_ns", "read"])
def test_live_proof_propagates_safety_errors_without_reading_value(error, stage):
    adapter = uia._RealUiaComBackend()
    element = live_cell(CurrentIsPassword=error() if stage == "read" else False)

    class Client:
        def __setattr__(self, name, value):
            if stage == "timeouts":
                raise error
            super().__setattr__(name, value)

        def CheckNotSupported(self, value):
            if stage == "check_ns":
                raise error
            return False

    adapter._client = Client()
    with pytest.raises(error):
        adapter.item_display_value(element, lambda: 80, expected_pid=PID)
    assert_no_value_read(element)


@pytest.mark.parametrize("value", ["Save", 123, None])
def test_display_value_requires_supported_string(value):
    adapter = uia._RealUiaComBackend()
    adapter._client = SimpleNamespace(CheckNotSupported=lambda v: v == "Save")
    element = live_cell(value=value)
    assert adapter.item_display_value(element, lambda: 80, expected_pid=PID) == ""
    assert element.GetCurrentPropertyValueEx.call_args_list.count(call(30045, 1)) == 1


def test_not_supported_pointer_alias_rejected():
    import ctypes

    adapter = uia._RealUiaComBackend()
    adapter._client = SimpleNamespace(CheckNotSupported=lambda value: False)
    adapter._com = SimpleNamespace(IUnknown=ctypes.c_void_p)
    sentinel = ctypes.c_void_p()
    adapter._not_supported = ctypes.pointer(sentinel)
    alias = ctypes.pointer(sentinel)
    assert alias is not adapter._not_supported
    assert adapter._live_prop(live_cell(CurrentIsPassword=alias), 30019, lambda: 80) == (False, None)
    other = ctypes.pointer(ctypes.c_void_p())
    assert adapter._live_prop(live_cell(CurrentIsPassword=other), 30019, lambda: 80) == (True, other)


@pytest.mark.parametrize("readonly", [True, 1, False, 0])
def test_verified_explorer_cell_reads_once_and_binds(readonly):
    adapter = uia._RealUiaComBackend()
    adapter._client = SimpleNamespace()
    element = live_cell(readonly)
    backend = FakeBackend(Node(ROW, (Node(replace(LABEL, name="名称")),)))
    backend.is_explorer_window = Mock(return_value=True)
    backend.item_display_value = lambda node, check, **kw: adapter.item_display_value(element, check, **kw)
    with Tier0Provider(backend=backend) as provider:
        row, = provider.snapshot(HWND).candidates
    backend.is_explorer_window.assert_called_once_with(HWND, PID)
    assert row.primary_label_runtime_id == LABEL.runtime_id and row.rect == LABEL.rect
    element.GetCurrentPropertyValue.assert_not_called()
    assert element.GetCurrentPropertyValueEx.call_args_list == [
        call(prop, 1) for prop in CELL_PROPS if not readonly or prop not in (30012, 30024)
    ]
    assert element.GetCurrentPropertyValueEx.call_args_list.count(call(30045, 1)) == 1


def test_display_value_rechecks_password_and_reads_only_uncached_value_inside_budget():
    adapter = uia._RealUiaComBackend()
    adapter._client = SimpleNamespace()
    check = Mock(return_value=80)
    element = live_cell(CachedIsPassword=True)
    assert adapter.item_display_value(element, check, expected_pid=PID) == ""
    element.GetCurrentPropertyValue.assert_not_called()
    element.GetCurrentPropertyValueEx.assert_not_called()
    element.CachedIsPassword = False
    assert adapter.item_display_value(element, check, expected_pid=PID) == "Save"
    assert element.GetCurrentPropertyValueEx.call_args_list == [call(prop, 1) for prop in CELL_PROPS]
    assert check.call_count >= 4
    for error in (PermissionError, TimeoutError):
        for prop in ("readonly", "value"):
            element = live_cell(**{prop: error()})
            with pytest.raises(error):
                adapter.item_display_value(element, check, expected_pid=PID)


@pytest.mark.parametrize("window_class,image,expected", [
    ("CabinetWClass", "Windows/explorer.exe", True),
    ("ExploreWClass", "Windows/explorer.exe", True),
    ("CabinetWClass", "tmp/explorer.exe", False),
    ("Notepad", "Windows/explorer.exe", False),
    ("CabinetWClass", None, False),
])
def test_explorer_identity_requires_real_image_and_window_class(monkeypatch, window_class, image, expected):
    user32, kernel32 = Mock(), Mock()
    monkeypatch.setattr(uia.ctypes, "WinDLL", lambda name, **kw: {"user32": user32, "kernel32": kernel32}[name],
                        raising=False)

    def write(buffer, text):
        buffer.value = text
        return len(text)

    user32.GetClassNameW.side_effect = lambda hwnd, buf, size: write(buf, window_class)
    kernel32.GetSystemWindowsDirectoryW.side_effect = lambda buf, size: write(buf, os.path.normpath("C:/Windows"))
    kernel32.OpenProcess.return_value = 1234
    kernel32.QueryFullProcessImageNameW.side_effect = (
        (lambda handle, flags, buf, size: write(buf, os.path.normpath("C:/" + image))) if image else OSError()
    )
    adapter = uia._RealUiaComBackend()
    assert not adapter.is_explorer_window(0, PID) and not adapter.is_explorer_window(HWND, 0)
    assert adapter.is_explorer_window(HWND, PID) is expected
    if window_class == "Notepad":
        kernel32.OpenProcess.assert_not_called()
    else:
        kernel32.OpenProcess.assert_called_once_with(0x1000, False, PID)
        kernel32.CloseHandle.assert_called_once()
        assert kernel32.CloseHandle.call_args.args[0].value == 1234


def test_decoder_reads_cached_interaction_flags():
    adapter = uia._RealUiaComBackend()
    adapter._runtime_id = 30000
    adapter._type_names = {50020: "Text"}
    element = SimpleNamespace(
        CachedIsPassword=False, CachedBoundingRectangle=SAVE.rect, CachedControlType=50020,
        CachedAutomationId="caption", CachedName="Save", CachedIsEnabled=True, CachedIsOffscreen=False,
        CachedIsKeyboardFocusable=True, GetCachedPropertyValue=Mock(side_effect={30000: (7,), 30031: True}.__getitem__),
    )
    decoded = adapter.candidate(element)
    assert decoded.is_keyboard_focusable and decoded.is_invokable


@pytest.mark.parametrize("automation_id", ["", "save"])
def test_bare_pane_is_not_a_stable_container(automation_id):
    pane = replace(ROOT, runtime_id=(), automation_id="", control_type="Pane")
    button = replace(SAVE, runtime_id=(), automation_id=automation_id)
    backend = FakeBackend(Node(pane, (Node(button),)), Node(pane))
    with Tier0Provider(backend=backend) as provider:
        old, = provider.snapshot(HWND).candidates
        assert old.parent_key == "Pane:" and old.parent_runtime_id == ()
        live = shifted(2, original=button)
        backend.tree = Node(ROOT, (Node(pane), Node(pane, (Node(live),))), HWND)
        backend.path = (Node(live), Node(pane), backend.tree)
        assert provider.revalidate(old).status == "missing"
        assert provider.verify_point(old, *old.rect.center).status == "missing"


@pytest.mark.parametrize("automation_id", ["", "save"])
def test_weak_identity_counts_far_siblings_before_drift(automation_id):
    button = replace(SAVE, runtime_id=(), automation_id=automation_id)
    far = Node(shifted(300, original=button))
    backend = FakeBackend(Node(button), far)
    with Tier0Provider(backend=backend) as provider:
        assert provider.revalidate(bound(button)).status == "ambiguous"
        backend.tree = Node(ROOT, (far,), HWND)
        assert provider.revalidate(bound(button)).status == "drifted"


@pytest.mark.parametrize("pid", [0, -1, PID + 2])
def test_root_element_unknown_integrity_is_terminal(pid):
    backend = FakeBackend(Node())
    backend.tree = replace(backend.tree, pid=pid)
    backend.unknown.add(pid)
    with Tier0Provider(backend=backend) as provider:
        snap = provider.snapshot(HWND)
        assert snap.status == "unknown_integrity" and snap.drop_stats.dropped_pid_unknown == 1
        assert provider.revalidate(SAVE).status == "unknown_integrity"
        assert backend.yielded == 0


@pytest.mark.parametrize("child", [Node(pid=os.getpid()), Node(hwnd=888)])
def test_self_or_excluded_branch_prevents_negative_cache(child):
    backend = FakeBackend(child)
    with Tier0Provider(backend=backend, self_hwnds=[888]) as provider:
        for _ in range(2):
            snap = provider.snapshot(HWND)
            assert snap.status == "empty_tree" and snap.skipped_branch is True
            assert not snap.negative_cache_hit and not snap.truncated and not provider._negative
            assert snap.visited_nodes == 1 and snap.drop_stats.dropped_pid_unknown == 0
    assert sum(c[0] == "root" for c in backend.calls) == 2


@pytest.mark.parametrize("unknown", [True, False])
def test_incomplete_negative_evidence_never_populates_cache(unknown):
    backend = FakeBackend(Node(replace(SAVE, name=""), pid=0 if unknown else PID))
    with Tier0Provider(backend=backend) as provider:
        first = provider.snapshot(HWND, max_visited=2 if unknown else 1)
        assert first.status == "empty_tree" and not first.candidates
        assert first.truncated == (not unknown) and first.drop_stats.dropped_pid_unknown == int(unknown)
        backend.tree = Node(ROOT, (Node(),))
        second = provider.snapshot(HWND)
        assert second.status == "ok" and not second.negative_cache_hit and second.candidates == (bound(),)


def test_cycle_back_edge_and_duplicate_sibling_end_only_the_repeated_level():
    a, b, c = (replace(SAVE, runtime_id=(i,)) for i in range(3))
    backend = FakeBackend(Node(a, (Node(b, (Node(a),)),)), Node(c))
    with Tier0Provider(backend=backend) as provider:
        snap = provider.snapshot(HWND)
        assert snap.truncated and snap.visited_nodes == 4
        assert snap.candidates == (bound(a), bound(b, a), bound(c))
        backend.tree = Node(ROOT, (Node(a), Node(a), Node(c)))
        dup = provider.snapshot(HWND)
        assert dup.truncated and dup.visited_nodes == 2 and dup.candidates == (bound(a),)
        backend.tree = Node(ROOT, (Node(ROOT),))
        assert provider.snapshot(HWND).truncated


def test_identical_empty_ids_do_not_form_cycles_and_cousins_are_independent():
    empty = replace(SAVE, runtime_id=())
    backend = FakeBackend(*(Node(empty, (Node(empty), Node(SAVE))) for _ in range(3)))
    with Tier0Provider(backend=backend) as provider:
        snap = provider.snapshot(HWND)
        assert not snap.truncated and snap.visited_nodes == len(snap.candidates) == 9


def test_recycled_hwnd_resets_open_breaker_and_window_state_is_bounded():
    backend = FakeBackend(Node())
    backend.pid = 1001
    backend.on_root = Mock(side_effect=TimeoutError)
    with Tier0Provider(backend=backend) as provider:
        for _ in range(3):
            assert provider.snapshot(1).status == "timeout"
        assert provider.snapshot(1).status == "circuit_open"
        backend.pid = 1002
        backend.on_root = None
        assert provider.snapshot(1).status == "ok"
        assert (1, 1001) not in provider._windows
        for hwnd in range(2, 70):
            assert provider.snapshot(hwnd).status == "ok"
        assert len(provider._windows) <= 64


def test_hung_native_calls_trip_global_worker_breaker_across_windows():
    entered, release = threading.Event(), threading.Event()
    backend = FakeBackend(Node())
    clock = Clock()

    def hang(hwnd):
        entered.set()
        assert release.wait(2)
        return backend.tree

    backend.on_root = hang
    with Tier0Provider(backend=backend, clock=clock) as provider:
        for hwnd in (1, 2, 3):
            entered.clear()
            release.clear()
            try:
                assert provider.snapshot(hwnd, budget_ms=60).status == "timeout"
                assert entered.is_set()
                assert provider.snapshot(4).status == ("busy" if hwnd < 3 else "circuit_open")
            finally:
                release.set()
            with provider._slot:
                assert provider._slot.wait_for(lambda: provider._active is None, timeout=1)
        backend.on_root = None
        assert provider.snapshot(4).status == "circuit_open"
        clock.now = 15.0
        assert provider.snapshot(4).status == "ok"
        assert provider.snapshot(1).status == "ok"


def test_shared_fallback_policy_is_explicit():
    allowed = {"empty_tree", "timeout", "busy", "circuit_open", "com_error", "error", "unsupported",
               "unavailable", "incomplete", "miss", "unsafe_label"}
    assert uia.OCR_FALLBACK_STATUSES == allowed
    assert all(map(uia.is_ocr_fallback_allowed, allowed))
    assert not any(map(uia.is_ocr_fallback_allowed, [
        "blocked_integrity", "unknown_integrity", "disabled", "ambiguous", "identity_mismatch",
        "renamed", "password", "cancelled", "ok", "unknown",
    ]))


@pytest.fixture
def benchmark(monkeypatch):
    from contextlib import nullcontext
    from PIL import Image
    from scripts import bench_uia_tier0 as bench

    cap = Mock(supports_wgc_frame=True)
    cap.grab.return_value = Image.new("RGB", (100, 100))
    provider = Mock()
    monkeypatch.setattr(bench, "ensure_dpi_aware", Mock())
    monkeypatch.setattr(bench, "_foreground_hwnd_and_rect", lambda: (HWND, (0, 0, 100, 100)))
    monkeypatch.setattr(bench, "_window_pid", lambda hwnd: PID)
    monkeypatch.setattr(bench, "_integrity_status", lambda pid: "allowed")
    display = SimpleNamespace(x=0, y=0, width_pt=100, height_pt=100)
    monkeypatch.setattr(bench, "list_displays", lambda: [display])
    monkeypatch.setattr(bench, "warm_up_ocr", Mock())
    monkeypatch.setattr(bench, "make_backend", lambda mode: cap)
    monkeypatch.setattr(bench, "image_rect", lambda *args: (0, 0, 100, 100))
    monkeypatch.setattr(bench, "_run_winrt_pass", Mock(return_value=[]))
    monkeypatch.setattr(bench, "Tier0Provider", lambda: nullcontext(provider))
    return bench, cap, provider


@pytest.mark.parametrize("status", [
    "blocked_integrity", "unknown_integrity", "disabled", "ambiguous", "identity_mismatch",
    "renamed", "cancelled", "password",
])
def test_benchmark_stops_before_capture_on_terminal_decisions(benchmark, status):
    bench, cap, provider = benchmark
    provider.snapshot.return_value = SnapshotResult(status, HWND, (), 0, False, 1)
    result = bench.run_benchmark("tier0", "test", 1)
    record, = result["records"]
    assert record["status"] == status and not record["fallback_used"] and record["ocr_boxes"] == 0
    assert result["ocr_inside_uia_rect_rate"] == 0.0
    cap.grab.assert_not_called()
    bench._run_winrt_pass.assert_not_called()


@pytest.mark.parametrize("status", ["blocked_integrity", "unknown_integrity"])
def test_benchmark_never_compares_after_integrity_stop_even_if_next_scan_succeeds(benchmark, status):
    bench, cap, provider = benchmark
    provider.snapshot.side_effect = [
        SnapshotResult(status, HWND, (), 0, False, 1),
        SnapshotResult("ok", HWND, (SAVE,), 1, False, 1),
    ]
    result = bench.run_benchmark("tier0", "test", 2)
    assert result["aborted"] and result["completed_runs"] == 1
    assert [r["status"] for r in result["records"]] == [status]
    provider.snapshot.assert_called_once()
    cap.grab.assert_not_called()
    bench._run_winrt_pass.assert_not_called()


@pytest.mark.parametrize("mode", ["baseline", "tier0"])
@pytest.mark.parametrize("case", ["no_hwnd", "no_rect", "empty_rect", "no_pid", "denied", "blocked_integrity",
                                  "unknown", "outside", "zero_focus"])
def test_benchmark_capture_gate_fails_before_grab(benchmark, monkeypatch, mode, case):
    bench, cap, provider = benchmark
    provider.snapshot.return_value = SnapshotResult("timeout", HWND, (), 0, True, 1)
    if case in {"no_hwnd", "no_rect", "empty_rect"}:
        hwnd = 0 if case == "no_hwnd" else HWND
        rect = (0, 0, 0, 5) if case == "empty_rect" else None
        monkeypatch.setattr(bench, "_foreground_hwnd_and_rect", lambda: (hwnd, rect))
    elif case == "no_pid":
        monkeypatch.setattr(bench, "_window_pid", lambda hwnd: 0)
    elif case == "denied":
        monkeypatch.setattr(bench, "_window_pid", Mock(side_effect=PermissionError))
    elif case == "outside":
        monkeypatch.setattr(bench, "image_rect", lambda *args: None)
    elif case == "zero_focus":
        monkeypatch.setattr(bench, "image_rect", lambda *args: (0, 0, 0, 0))
    else:
        monkeypatch.setattr(bench, "_integrity_status", lambda pid: case)
    record, = bench.run_benchmark(mode, "test", 1)["records"]
    expected = "blocked_integrity" if case in {"blocked_integrity", "denied"} else "unknown_integrity"
    assert record["status"] == expected and record["hit"] is False
    assert record["fallback_used"] is False and record["ocr_boxes"] == 0
    assert cap.grab.call_count == bench._run_winrt_pass.call_count == 0


@pytest.mark.parametrize("mode", ["baseline", "tier0"])
@pytest.mark.parametrize("change,expected", [
    ("switch", "window_changed"), ("gone", "unknown_integrity"),
    ("elevated_switch", "window_changed"), ("elevated", "blocked_integrity"),
])
def test_benchmark_rechecks_foreground_before_each_grab(benchmark, monkeypatch, mode, change, expected):
    bench, cap, provider = benchmark
    rect = (0, 0, 100, 100)
    initial = (HWND, rect)
    changed = {"gone": (0, None), "elevated": initial}.get(change, (HWND + 1, rect))
    # Startup, one full iteration, then change immediately before the next grab.
    checks_per_run = 4 if mode == "tier0" else 3
    foreground = Mock(side_effect=[initial] * (2 * checks_per_run - 1) + [changed])
    monkeypatch.setattr(bench, "_foreground_hwnd_and_rect", foreground)
    if change == "elevated_switch":
        monkeypatch.setattr(bench, "_window_pid", lambda hwnd: PID if hwnd == HWND else PID + 1)
        monkeypatch.setattr(bench, "_integrity_status", lambda pid: "allowed" if pid == PID else "blocked_integrity")
    if change == "elevated":
        monkeypatch.setattr(bench, "_integrity_status", Mock(
            side_effect=["allowed"] * (2 * checks_per_run - 2) + ["blocked_integrity"],
        ))
    provider.snapshot.return_value = SnapshotResult("timeout", HWND, (), 0, True, 1)
    bench._run_winrt_pass.return_value = [object()]
    result = bench.run_benchmark(mode, "test", 2)
    first, second = result["records"]
    assert first["ocr_boxes"] == 1
    assert second["status"] == expected and second["hit"] is False
    assert second["fallback_used"] is False and second["ocr_boxes"] == 0
    assert cap.grab.call_count == bench._run_winrt_pass.call_count == 1
    assert foreground.call_count == 2 * checks_per_run and result["coord_deltas"] == []


def test_benchmark_changed_foreground_blocks_even_later_comparison(benchmark, monkeypatch):
    bench, cap, provider = benchmark
    rect = (0, 0, 100, 100)
    foreground = Mock(side_effect=[(HWND, rect), (HWND, rect), (HWND + 1, rect)])
    monkeypatch.setattr(bench, "_foreground_hwnd_and_rect", foreground)
    provider.snapshot.side_effect = [
        SnapshotResult("ok", HWND, (SAVE,), 1, False, 1), SnapshotResult("timeout", HWND, (), 0, True, 1),
    ]
    result = bench.run_benchmark("tier0", "test", 3)
    first, last = result["records"]
    assert first["hit"] and last["status"] == "window_changed"
    assert result["aborted"] and not result["coord_deltas"]
    provider.snapshot.assert_called_once()
    assert foreground.call_count == 3
    cap.grab.assert_not_called()
    bench._run_winrt_pass.assert_not_called()


@pytest.mark.parametrize("mode", ["baseline", "tier0"])
def test_benchmark_aborts_on_first_switch_even_if_window_returns(benchmark, monkeypatch, mode):
    bench, cap, provider = benchmark
    initial = (HWND, (0, 0, 100, 100))
    probes = 5 if mode == "tier0" else 4
    foreground = Mock(side_effect=[initial] * probes + [(HWND + 1, initial[1])] + [initial] * 12)
    monkeypatch.setattr(bench, "_foreground_hwnd_and_rect", foreground)
    provider.snapshot.return_value = SnapshotResult("timeout", HWND, (), 0, True, 1)
    bench._run_winrt_pass.return_value = [object()]
    result = bench.run_benchmark(mode, "test", 4)
    assert len(result["records"]) == result["completed_runs"] == 2
    assert result["aborted"] and result["runs"] == 4
    assert result["records"][0]["ocr_boxes"] == 1 and result["averages"]["ocr_boxes"] == 0.5
    assert result["records"][-1]["status"] == "window_changed"
    assert foreground.call_count == probes + 1 and provider.snapshot.call_count == int(mode == "tier0")
    assert cap.grab.call_count == bench._run_winrt_pass.call_count == 1
    assert result["coord_deltas"] == []


@pytest.mark.parametrize("mode", ["baseline", "tier0"])
def test_benchmark_aborts_on_same_hwnd_pid_reuse(benchmark, monkeypatch, mode):
    bench, cap, provider = benchmark
    probes = 5 if mode == "tier0" else 4
    pid = Mock(side_effect=[PID] * probes + [PID + 1] + [PID] * 12)
    monkeypatch.setattr(bench, "_window_pid", pid)
    provider.snapshot.return_value = SnapshotResult("timeout", HWND, (), 0, True, 1)
    bench._run_winrt_pass.return_value = [object()]
    result = bench.run_benchmark(mode, "test", 4)
    assert len(result["records"]) == result["completed_runs"] == 2
    assert result["aborted"] and result["records"][-1]["status"] == "window_changed"
    assert pid.call_args_list == [call(HWND)] * (probes + 1)
    assert provider.snapshot.call_count == int(mode == "tier0")
    assert cap.grab.call_count == bench._run_winrt_pass.call_count == 1
    assert result["coord_deltas"] == []


@pytest.mark.parametrize("mode", ["baseline", "tier0"])
@pytest.mark.parametrize("change,expected", [
    ("hwnd", "window_changed"), ("pid", "window_changed"), ("denied", "blocked_integrity"),
    ("unknown", "unknown_integrity"), ("elevated", "blocked_integrity"),
])
def test_benchmark_discards_frame_if_target_changes_during_grab(benchmark, monkeypatch, mode, change, expected):
    bench, cap, provider = benchmark
    provider.snapshot.return_value = SnapshotResult("timeout", HWND, (), 0, True, 1)

    def switch(*args):
        if change == "hwnd":
            monkeypatch.setattr(bench, "_foreground_hwnd_and_rect", lambda: (HWND + 1, (0, 0, 100, 100)))
        elif change == "denied":
            monkeypatch.setattr(bench, "_window_pid", Mock(side_effect=PermissionError))
        elif change == "elevated":
            monkeypatch.setattr(bench, "_integrity_status", lambda pid: "blocked_integrity")
        else:
            monkeypatch.setattr(bench, "_window_pid", lambda hwnd: PID + 1 if change == "pid" else 0)
        return cap.grab.return_value

    cap.grab.side_effect = switch
    result = bench.run_benchmark(mode, "test", 4)
    aborted, = result["records"]
    assert result["aborted"] and aborted["status"] == expected
    assert not aborted["fallback_used"] and not result["coord_deltas"]
    cap.grab.assert_called_once()
    bench._run_winrt_pass.assert_not_called()


@pytest.fixture(params=[(10, 10, 110, 110), (0, 0, 90, 80)], ids=["drag", "resize"])
def changed_rect(request):
    return request.param


def assert_rect_drift_aborts_batch(benchmark, mode, grabs):
    bench, cap, provider = benchmark
    provider.snapshot.return_value = SnapshotResult("timeout", HWND, (), 0, True, 1)
    cap.grab.return_value = Mock(size=(100, 100))
    result = bench.run_benchmark(mode, "test", 4)
    record, = result["records"]
    assert result["aborted"] is True and result["completed_runs"] == 1
    assert record["status"] == "window_changed" and record["ocr_boxes"] == 0
    assert not record["fallback_used"] and not result["coord_deltas"]
    assert provider.snapshot.call_count == int(mode == "tier0")
    assert cap.grab.call_count == grabs
    cap.grab.return_value.crop.assert_not_called()
    bench._run_winrt_pass.assert_not_called()


@pytest.mark.parametrize("mode", ["baseline", "tier0"])
def test_benchmark_aborts_on_rect_drift_before_grab(benchmark, monkeypatch, mode, changed_rect):
    bench, _, _ = benchmark

    def map_entry(*args):
        monkeypatch.setattr(bench, "_foreground_hwnd_and_rect", lambda: (HWND, changed_rect))
        return (0, 0, 100, 100)

    monkeypatch.setattr(bench, "image_rect", map_entry)
    assert_rect_drift_aborts_batch(benchmark, mode, grabs=0)


@pytest.mark.parametrize("mode", ["baseline", "tier0"])
def test_benchmark_discards_frame_on_rect_drift_during_grab(benchmark, monkeypatch, mode, changed_rect):
    bench, cap, _ = benchmark

    def grab(*args):
        monkeypatch.setattr(bench, "_foreground_hwnd_and_rect", lambda: (HWND, changed_rect))
        return cap.grab.return_value

    cap.grab.side_effect = grab
    assert_rect_drift_aborts_batch(benchmark, mode, grabs=1)


@pytest.mark.parametrize("switch", [False, True])
def test_benchmark_comparison_uses_live_display_and_rect(benchmark, monkeypatch, switch):
    bench, cap, provider = benchmark
    initial, moved = (0, 0, 100, 100), (200, 100, 300, 200)
    other = SimpleNamespace(x=100, y=0, width_pt=2400, height_pt=1200)
    displays = [*bench.list_displays(), other]
    monkeypatch.setattr(bench, "list_displays", lambda: displays)
    monkeypatch.setattr(bench, "_foreground_hwnd_and_rect", Mock(side_effect=[
        (HWND, initial), (HWND, initial), *[(HWND + int(switch), moved)] * 3,
    ]))
    focus = Mock(return_value=(1, 2, 30, 40))
    monkeypatch.setattr(bench, "image_rect", focus)
    provider.snapshot.return_value = SnapshotResult("ok", HWND, (SAVE,), 1, False, 1)
    bench._run_winrt_pass.return_value = [SimpleNamespace(text="Save", bbox=(0, 0, 2, 2))]
    result = bench.run_benchmark("tier0", "test", 1)
    assert result["hwnd"] == HWND and result["window_rect"] == list(initial)
    if switch:
        cap.grab.assert_not_called()
        assert not result["coord_deltas"]
    else:
        cap.grab.assert_called_once_with(other, 2400)
        assert focus.call_args_list == [call(moved, other, (2400, 1200)), call(moved, other, (100, 100))]
        assert result["coord_deltas"][0]["ocr_center"] == [148, 36]


def test_benchmark_separates_circuit_and_negative_hits(benchmark):
    bench, cap, provider = benchmark
    provider.snapshot.side_effect = [
        SnapshotResult("circuit_open", HWND, (), 0, False, 1, negative_cache_hit=True),
        SnapshotResult("empty_tree", HWND, (), 0, False, 1, negative_cache_hit=True),
        SnapshotResult("ok", HWND, (SAVE,), 1, True, 1),
    ]
    result = bench.run_benchmark("tier0", "test", 3)
    assert cap.grab.call_count == bench._run_winrt_pass.call_count == 3
    assert [r["negative_cache_hit"] for r in result["records"]] == [False, True, False]
    assert [r["circuit_open_hit"] for r in result["records"]] == [True, False, False]
    for key in ("negative_cache_hits", "circuit_open_hits"):
        assert result[key] == result["totals"][key] == 1


def test_benchmark_reports_real_column_bounds_and_inside_rate(benchmark):
    bench, _, provider = benchmark
    column = Rect(305, 258, 710, 287)
    candidates = (replace(ROW, rect=column), replace(ROW, name="Load", rect=column))
    boxes = [SimpleNamespace(text=name, bbox=(x, 260, x + 20, 280))
             for name, x in [("Save", 315), ("Load", 710)]]
    deltas = bench._measure_coord_delta(candidates, boxes, 0, 0, 1, 1)
    assert deltas[0]["uia_rect"] == [305, 258, 710, 287]
    assert deltas[0]["dx_px"] == 182 and deltas[0]["ocr_inside_uia_rect"] is True
    assert deltas[1]["ocr_inside_uia_rect"] is False
    provider.snapshot.return_value = SnapshotResult("ok", HWND, candidates, 2, False, 1)
    bench._run_winrt_pass.return_value = boxes
    result = bench.run_benchmark("tier0", "test", 1)
    assert result["coord_deltas"] == deltas
    assert result["ocr_inside_uia_rect_rate"] == 0.5 and result["ocr_inside_uia_rect_count"] == 1


def test_window_breaker_failed_probe_reopens_independently_of_other_windows():
    clock = Clock()
    backend = FakeBackend(Node())
    backend.window_info = lambda hwnd: (hwnd or 1, 1000 + (hwnd or 1))

    def probe(hwnd):
        if hwnd == 1 and clock.now < 15:
            raise TimeoutError
        if hwnd == 1 and clock.now == 15:
            raise RuntimeError("failed half-open probe")
        return backend.tree

    backend.on_root = probe
    with Tier0Provider(backend=backend, clock=clock) as provider:
        for _ in range(3):
            assert provider.snapshot(1).status == "timeout"
        assert provider.snapshot(1).status == "circuit_open"
        clock.now = 15
        assert provider.snapshot(0).status == "error"
        clock.now = 29.999
        assert provider.snapshot(3).status == "ok"
        assert provider.snapshot(1).status == "circuit_open"
        clock.now = 30
        assert provider.snapshot(1).status == "ok"


def test_display_value_deadline_after_read_discards_entire_scan():
    clock = Clock()
    backend = FakeBackend(Node(ROW, (Node(replace(LABEL, name="名称")),)))
    backend.is_explorer_window = Mock(return_value=True)

    def slow_value(element, check, *, expected_pid):
        assert expected_pid == PID
        assert check() > 0
        clock.now = 0.401
        return ROW.name

    backend.item_display_value = slow_value
    with Tier0Provider(backend=backend, clock=clock) as provider:
        snap = provider.snapshot(HWND)
        assert snap.status == "timeout" and not snap.candidates


def test_duplicate_display_id_with_invalid_bounds_disqualifies_first_label():
    invalid = Node(replace(LABEL, runtime_id=(20,)))
    backend = FakeBackend(Node(ROW, (Node(LABEL), invalid)))
    backend.on_read = lambda node: None if node is invalid else node.data
    with Tier0Provider(backend=backend) as provider:
        snap = provider.snapshot(HWND)
        assert snap.candidates == (bound(ROW), bound(LABEL, ROW))
        assert snap.drop_stats.dropped_zero_rect == 1
