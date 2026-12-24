"""Exercise LAN selection, the real bind policy and the Windows start callback."""
import os

import pytest

from freefall.remote import network
from freefall.remote.network import LanAdapter
from test_remote_wiring import app, remote_factory  # reuse the Tk and service boundary fixtures


def physical(ip, name="Wi-Fi", **kw):
    return LanAdapter(ip, name=name, hardware=True, **kw)


@pytest.mark.parametrize("name", [
    "vEthernet (WSL)", "Hyper-V", "DockerNAT", "VMware Network Adapter VMnet1",
    "VirtualBox Host-Only", "Corporate VPN", "TAP-Windows Adapter V9", "tun0",
    "WireGuard", "Tailscale", "Wintun", "ZeroTier One", "虚拟网卡",
])
def test_route_cannot_resurrect_virtual_interface(monkeypatch, name):
    seen = []

    def bind(ip):
        seen.append(ip)
        return True

    monkeypatch.setattr(network, "_local_ipv4", bind)
    rows = [physical("192.168.88.1", name, metric=1, gateway=True),
            physical("10.20.30.40", metric=55)]
    got = network.detect_lan_ipv4(rows, route_ip="192.168.88.1")
    assert got.ipv4 == "10.20.30.40" and not got.alternatives
    assert seen == ["10.20.30.40"]


def test_filters_before_binding_including_both_benchmark_halves(monkeypatch):
    def forbidden(ip):
        pytest.fail(f"bind called for {ip}")

    monkeypatch.setattr(network, "_local_ipv4", forbidden)
    rows = [physical(ip) for ip in ("198.18.1.1", "198.19.255.254", "169.254.0.1",
                                    "100.64.1.2", "127.0.0.1", "0.0.0.0", "8.8.8.8", "::1")]
    rows.extend([physical("10.0.0.1", up=False), physical("10.0.0.2", if_type=131),
                 LanAdapter("10.0.0.3", name="Local Area", hardware=False),
                 physical("10.0.0.4", description="VMware Bridge")])
    assert not network.detect_lan_ipv4(rows, route_ip="10.0.0.9").ipv4


def test_rank_uses_hardware_gateway_route_and_numeric_order(monkeypatch):
    monkeypatch.setattr(network, "_local_ipv4", lambda ip: True)
    rows = [physical("192.168.56.10", gateway=True, metric=1),
            physical("172.16.2.45", metric=1),
            physical("10.0.0.100", gateway=True, metric=50),
            physical("10.0.0.9", gateway=True, metric=50),
            physical("10.3.4.5", gateway=True, metric=10)]
    for choice in (rows, list(reversed(rows))):
        found = network.detect_lan_ipv4(choice, route_ip="192.168.56.10")
        assert found.ipv4 == "10.3.4.5"
        assert found.alternatives == ("10.0.0.9", "10.0.0.100", "172.16.2.45")
        assert network.detect_lan_ipv4(choice, route_ip="10.0.0.100").ipv4 == "10.0.0.100"


def test_no_auto_bind_of_suspect_or_unverified_addresses(monkeypatch):
    monkeypatch.setattr(network, "_local_ipv4", lambda ip: True)
    monkeypatch.setattr(network, "_route_source_ipv4", lambda: "172.17.0.1")
    for row in (physical("172.17.0.1"), LanAdapter("192.168.2.3")):
        monkeypatch.setattr(network, "_enumerate_ipv4_candidates", lambda: [row])
        assert network.detect_lan_ipv4().manual_only
        with pytest.raises(ValueError, match="手动填写"):
            network.resolve_lan_host("")
        assert network.resolve_lan_host(row.ipv4) == (row.ipv4, "")


def test_real_local_udp_bind_and_windows_inventory():
    assert network._local_ipv4("127.0.0.1")
    if os.name == "nt":
        inventory = network.windows_adapters()
        assert any(r.ipv4 == "127.0.0.1" and r.if_type == 24 for r in inventory)
        assert all(network.classify_bind_host(r.ipv4) != "invalid" for r in inventory)


class TextVar:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


def panel(app, remote_factory, monkeypatch, inventories, **kw):
    # Leave detect_lan_ipv4, resolve_lan_host and the start callback intact.
    snapshots = iter(inventories)
    monkeypatch.setattr(network, "_enumerate_ipv4_candidates", lambda: next(snapshots))
    monkeypatch.setattr(network, "_route_source_ipv4", lambda: "198.18.1.1")
    monkeypatch.setattr(network, "_local_ipv4", lambda ip: True)
    app.tk.StringVar.side_effect = TextVar
    app._remote_bind = ""
    remote_factory.return_value.start.side_effect = OSError("stop before external listen")
    app._open_remote(**kw)
    start = app.tk.Button.call_args_list[0].kwargs["command"]
    entry = app.tk.Entry.call_args.kwargs["textvariable"]
    return start, entry


def test_cancel_and_retry_reenumerates_then_respects_manual_loopback(app, remote_factory, monkeypatch):
    start, entry = panel(app, remote_factory, monkeypatch, [
        [physical("192.168.2.22")], [physical("10.9.8.7")],
    ])
    ask = app.messagebox.askyesno
    ask.return_value = False
    start()
    start()
    assert entry.get() == "" and not remote_factory.called
    assert ask.call_count == 2
    for call, host in zip(ask.call_args_list, ["192.168.2.22", "10.9.8.7"]):
        assert host in call.args[1] and call.kwargs["default"] == "no"
    entry.set("127.0.0.1")
    start()
    cfg = remote_factory.call_args.args[0]
    assert cfg.host == "127.0.0.1" and not cfg.allow_insecure_lan
    assert ask.call_count == 2


def test_multiple_choices_require_separate_plaintext_consent(app, remote_factory, monkeypatch):
    rows = [physical("10.2.1.9", "Wi-Fi", gateway=True), physical("10.2.1.8", "Ethernet")]
    start, entry = panel(app, remote_factory, monkeypatch, [rows, rows])
    ask = app.messagebox.askyesno
    ask.side_effect = [True, False, True, True]
    start()
    assert not remote_factory.called and entry.get() == ""
    assert all(ip in ask.call_args_list[0].args[1] for ip in ("10.2.1.9", "10.2.1.8"))
    assert "未加密" in ask.call_args_list[1].args[1]
    start()
    config = remote_factory.call_args.args[0]
    assert config.host == "10.2.1.9" and config.allow_insecure_lan
    assert entry.get() == "" and all(c.kwargs["default"] == "no" for c in ask.call_args_list)


@pytest.mark.parametrize("both,authorized", [(False, False), (True, True)])
def test_cli_auto_start_refuses_ambiguity_or_no_tls(app, remote_factory, monkeypatch, both, authorized):
    rows = [physical("192.168.2.22")]
    if both:
        rows.append(physical("10.8.7.6"))
    _, entry = panel(app, remote_factory, monkeypatch, [rows], auto=True, allow_insecure=authorized)
    assert entry.get() == "" and not app.messagebox.askyesno.called
    remote_factory.assert_not_called()


def test_zero_adapters_or_inventory_error_leave_panel_idle(app, remote_factory, monkeypatch):
    start, _ = panel(app, remote_factory, monkeypatch, [[]])
    start()

    def unavailable():
        raise OSError("offline")

    monkeypatch.setattr(network, "_enumerate_ipv4_candidates", unavailable)
    start()
    assert "手动填写" in app.tk.Label.return_value.configure.call_args.kwargs["text"]
    assert not app.messagebox.askyesno.called and not remote_factory.called


def test_same_ip_on_distinct_interfaces_cannot_be_auto_selected(monkeypatch):
    rows = [physical("192.168.0.5", if_index=9), physical("192.168.0.5", if_index=3),
            physical("10.10.0.6", if_index=2)]
    monkeypatch.setattr(network, "_local_ipv4", lambda ip: True)
    assert network.detect_lan_ipv4(rows, "192.168.0.5").ipv4 == "10.10.0.6"
    assert not network.detect_lan_ipv4(rows[:2], "192.168.0.5").ipv4


def test_cli_with_missing_half_of_tls_pair_still_refuses_opt_in(app, remote_factory, monkeypatch):
    app._remote_tls = ("cert.pem", "")
    panel(app, remote_factory, monkeypatch, [[physical("10.2.1.9")]], auto=True, allow_insecure=True)
    assert "成对" in app.tk.Label.return_value.configure.call_args.kwargs["text"]
    assert not app.messagebox.askyesno.called
    remote_factory.assert_not_called()
