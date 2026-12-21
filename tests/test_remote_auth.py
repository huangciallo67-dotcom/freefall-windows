from base64 import urlsafe_b64decode

import pytest

from freefall.remote import AuthManager


def test_single_use_and_token_roles():
    auth = AuthManager()
    old, _ = auth.issue_pairing_code()
    code, _ = auth.issue_pairing_code()
    assert len(code) == 6 and code.isdigit()
    assert auth.exchange_code(old, "a") is None
    session, stop = auth.exchange_code(code, "a")
    assert session != stop
    assert all(len(urlsafe_b64decode(t + "=")) == 32 for t in (session, stop))
    assert auth.exchange_code(code, "a") is None
    assert auth.verify_session_token(session) and auth.verify_stop_token(stop)
    assert not auth.verify_session_token(stop) and not auth.verify_stop_token(session)


def test_expiry_and_rotation(monkeypatch):
    now = 1
    monkeypatch.setattr("freefall.remote.auth.time.monotonic", lambda: now)
    auth = AuthManager()
    code, now = auth.issue_pairing_code()
    assert not auth.exchange_code(code, "a")
    code, _ = auth.issue_pairing_code()
    for i in range(5):
        assert not auth.locked
        assert not auth.exchange_code("wrong", str(i))
    assert auth.locked and auth._code != code
    rotated = auth._code
    assert not auth.exchange_code(rotated, "a")
    now += 60
    assert auth.exchange_code(rotated, "a")


def test_issue_during_lockout(monkeypatch):
    now = 1
    monkeypatch.setattr("freefall.remote.auth.time.monotonic", lambda: now)
    auth = AuthManager()
    auth.issue_pairing_code()
    for _ in range(5):
        assert auth.exchange_code("wrong", "a") is None
    state = auth._code, auth._expires, auth._failures, auth._locked_until
    now += 59
    with pytest.raises(RuntimeError, match="pairing locked"):
        auth.issue_pairing_code()
    assert state == (auth._code, auth._expires, auth._failures, auth._locked_until)
    assert auth.locked and auth.exchange_code(auth._code, "b") is None
    now += 1
    code, _ = auth.issue_pairing_code()
    assert auth.exchange_code(code, "b")


def test_eviction_and_revoke():
    auth = AuthManager()
    def pair():
        return auth.exchange_code(auth.issue_pairing_code()[0], "a")
    old, old_stop = pair()
    current, stop = pair()
    assert not auth.verify_session_token(old) and not auth.verify_stop_token(old_stop)
    code, _ = auth.issue_pairing_code()
    assert auth.revoke_all() == 1
    assert not auth.verify_session_token(current) and not auth.verify_stop_token(stop)
    assert not auth.exchange_code(code, "a")
