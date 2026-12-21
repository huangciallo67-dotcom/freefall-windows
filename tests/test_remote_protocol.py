import pytest

from freefall.remote.protocol import make_ack, make_event, parse_client_frame, redact_secret
from freefall.remote.protocol import valid_command


@pytest.mark.parametrize("text", [None, 1, [], "", "   ", "x"*121, "x\n", "\tx", "a\0b",
                                  "x\x7f", "\x85x", "\ud800"])
def test_invalid_command(text):
    assert not valid_command(text)


def test_command_boundary():
    assert valid_command(" a ")
    assert valid_command(" " + "字"*120 + " ")


@pytest.mark.parametrize("bad", [b"\xff", "{", "[]", "{}", '{"op":1}', '{"op":"a","op":"b"}',
                                 '{"op":"ping","req_id":2}', '{"op":"中文中文中文"}'])
def test_invalid_frame(bad):
    with pytest.raises(ValueError, match="bad_frame"):
        parse_client_frame(bad, max_bytes=26)


def test_protocol():
    assert parse_client_frame(b'{"op":"ping"}', max_bytes=13) == {"op": "ping"}
    assert make_event("state", {}) == {"type": "event", "event": "state", "data": {}}
    assert make_ack("command", False, code="unsupported", req_id="r") == {
        "op": "command", "type": "ack", "ok": False, "code": "unsupported", "req_id": "r"}


def test_redaction():
    result = redact_secret('{"code":"012345","token":"secret"} stop_token=abc ' + "z"*43)
    assert all(secret not in result for secret in ("012345", "secret", "abc", "z"*43))
