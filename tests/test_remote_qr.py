import pytest

from freefall.remote import qr_pure as qr


@pytest.mark.parametrize("version", range(1, 11))
def test_versions(version):
    v, m = qr.encode_qr_matrix("hello", min_version=version, max_version=version, quiet_zone=0)
    assert v == version and len(m) == 17 + 4*v
    assert all(len(row) == len(m) for row in m)
    if version >= 7:
        assert sum(m[i//3][-11+i%3] << i for i in range(18)) == qr._version_bits(v)


@pytest.mark.parametrize("url", ["http://127.0.0.1:8765", "https://" + "a"*28 + ":65535"])
def test_origin(url):
    version, matrix = qr.encode_qr_matrix(url)
    assert version == 3 and len(matrix) == 37
    for y, row in enumerate(matrix):
        assert len(row) == 37
        for x, b in enumerate(row):
            if min(x, y, 36-x, 36-y) < 4:
                assert b is False
    m = [row[4:-4] for row in matrix[4:-4]]
    for cx, cy in [(3, 3), (25, 3), (3, 25)]:
        for dx in range(-3, 4):
            for dy in range(-3, 4):
                assert m[cy+dy][cx+dx] == (max(abs(dx), abs(dy)) != 2)
    assert .35 < sum(map(sum, m))/841 < .65
    fmt = m[8][:6] + m[8][7:9] + [m[i][8] for i in (7, 5, 4, 3, 2, 1, 0)]
    assert fmt == [m[i][8] for i in range(28, 21, -1)] + m[8][-8:]
    assert int("".join(str(int(b)) for b in fmt), 2) in {
        0x5412, 0x5125, 0x5e7c, 0x5b4b, 0x45f9, 0x40ce, 0x4f97, 0x4aa0}


def test_known_vectors():
    # V1-M HELLO WORLD (alphanumeric input codewords)
    data = [32, 91, 11, 120, 209, 114, 220, 77, 67, 64, 236, 17, 236, 17, 236, 17]
    assert qr._rs_remainder(data, qr._rs_divisor(10)) == [196,35,39,119,235,215,231,226,93,23]
    assert qr._version_bits(7) == 0x07c94


def test_render():
    url = "https://192.168.1.20:8765"
    image = qr.render_qr_pil(url)
    assert image.size == (296, 296) and set(image.tobytes()) == {0, 255}
    assert qr.render_qr_png(url).startswith(b"\x89PNG")
    assert 'viewBox="0 0 37 37"' in qr.render_qr_svg(url)


@pytest.mark.parametrize("bad", ["", "a"*214, "http://127.0.0.1:8765/#token=x",
                                 "hello?", "a#b", "myToKeNvalue", "token"])
def test_invalid(bad):
    with pytest.raises(ValueError):
        qr.encode_qr_matrix(bad)
