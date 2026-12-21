import json
import subprocess
from unittest.mock import Mock

import pytest

from freefall.remote import RemoteConfig, network


def test_loopback():
    assert RemoteConfig().host == "127.0.0.1"
    assert network.validate_bind_policy("127.0.0.1", 0).origin == "http://127.0.0.1:0"
    assert network.validate_bind_policy("::1", 8765).origin == "http://[::1]:8765"


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "8.8.8.8", "localhost", "169.254.1.2",
                                  "172.32.0.1", "::ffff:192.168.1.1"])
def test_forbidden(host):
    with pytest.raises(ValueError):
        network.validate_bind_policy(host, 8765, allow_insecure_lan=True)


@pytest.mark.parametrize("host", ["10.1.2.3", "172.31.1.2", "192.168.0.2"])
def test_lan(host):
    with pytest.raises(ValueError):
        network.validate_bind_policy(host, 8765)
    assert network.validate_bind_policy(host, 8765, allow_insecure_lan=True).transport_mode == "lan_insecure"
    with pytest.raises(ValueError):
        network.validate_bind_policy(host, 8765, cert_path="absent", key_path="absent")


@pytest.mark.parametrize("port", [-1, 80, 65536])
def test_bad_port(port):
    with pytest.raises(ValueError):
        network.validate_bind_policy("127.0.0.1", port)


def test_tailscale(monkeypatch):
    ip = "100.64.0.2"
    node = {"TailscaleIPs": ["::1", ip], "CurAddr": "", "Relay": "sea"}
    status = {"Self": node, "BackendState": "Running"}
    run = Mock()
    run.return_value.stdout = json.dumps(status)
    monkeypatch.setattr(network.subprocess, "run", run)
    local = Mock(return_value=True)
    monkeypatch.setattr(network, "_local_ipv4", local)
    result = network.probe_tailscale(10)
    assert result.available and result.is_derp_relayed
    local.assert_called_once_with(ip)
    assert run.call_args.args == (["tailscale", "status", "--json"],)
    options = run.call_args.kwargs
    assert options["shell"] is False and options["timeout"] == 1
    assert options["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)
    node["CurAddr"] = "direct"
    run.return_value.stdout = json.dumps(status)
    assert not network.validate_bind_policy(ip, 0, allow_insecure_lan=True).is_derp_relayed
    local.return_value = False
    with pytest.raises(ValueError):
        network.validate_bind_policy(ip, 0, allow_insecure_lan=True)
    local.return_value = True
    status["BackendState"] = "Stopped"
    run.return_value.stdout = json.dumps(status)
    assert not network.probe_tailscale().available
    run.side_effect = subprocess.TimeoutExpired("tailscale", 1)
    assert not network.probe_tailscale().available
