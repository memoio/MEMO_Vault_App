"""Zero-dependency ISO/IEC 18004 QR Code (Version 4-L) SVG generator for wallet addresses."""

from __future__ import annotations

import urllib.parse

# GF(256) log/exp tables for primitive polynomial x^8 + x^4 + x^3 + x^2 + 1 (0x11D)
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_val = 1
for _i in range(255):
    _GF_EXP[_i] = _val
    _GF_LOG[_val] = _i
    _val <<= 1
    if _val & 0x100:
        _val ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator_poly(ec_len: int) -> list[int]:
    poly = [1]
    for i in range(ec_len):
        nxt = [0] * (len(poly) + 1)
        root = _GF_EXP[i]
        for j, coef in enumerate(poly):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, root)
        poly = nxt
    return poly


def _rs_encode(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_generator_poly(ec_len)
    rem = [0] * ec_len
    for byte in data:
        factor = byte ^ rem[0]
        rem = rem[1:] + [0]
        if factor != 0:
            for j in range(ec_len):
                rem[j] ^= _gf_mul(gen[j + 1], factor)
    return rem


def _format_bits_l(mask_id: int) -> int:
    # Error correction level L = 0b01
    data5 = (0b01 << 3) | (mask_id & 0x7)
    rem = data5 << 10
    for shift in range(4, -1, -1):
        if rem & (1 << (shift + 10)):
            rem ^= 0x537 << shift
    return ((data5 << 10) | rem) ^ 0x5412


def _mask_bit(mask_id: int, r: int, c: int) -> bool:
    if mask_id == 0:
        return (r + c) % 2 == 0
    if mask_id == 1:
        return r % 2 == 0
    if mask_id == 2:
        return c % 3 == 0
    if mask_id == 3:
        return (r + c) % 3 == 0
    if mask_id == 4:
        return (r // 2 + c // 3) % 2 == 0
    if mask_id == 5:
        return (r * c) % 2 + (r * c) % 3 == 0
    if mask_id == 6:
        return ((r * c) % 2 + (r * c) % 3) % 2 == 0
    return ((r + c) % 2 + (r * c) % 3) % 2 == 0


def build_qr_matrix(text: str) -> list[list[int]]:
    """Encode up to 78 UTF-8 bytes into a 33x33 ISO/IEC 18004 Version 4-L QR matrix."""
    payload = text.encode("utf-8")
    if len(payload) > 78:
        raise ValueError("QR Version 4-L supports at most 78 bytes.")

    # 1) Encode Byte Mode stream into 80 data codewords
    bits: list[int] = [0, 1, 0, 0]  # Byte mode indicator = 0100
    for shift in range(7, -1, -1):
        bits.append((len(payload) >> shift) & 1)
    for byte in payload:
        for shift in range(7, -1, -1):
            bits.append((byte >> shift) & 1)
    # Terminator up to 4 zero bits
    for _ in range(min(4, 80 * 8 - len(bits))):
        bits.append(0)
    while len(bits) % 8 != 0:
        bits.append(0)
    data_cw = [
        int("".join(str(b) for b in bits[i : i + 8]), 2)
        for i in range(0, len(bits), 8)
    ]
    pad_bytes = (0xEC, 0x11)
    idx = 0
    while len(data_cw) < 80:
        data_cw.append(pad_bytes[idx % 2])
        idx += 1

    ec_cw = _rs_encode(data_cw, 20)
    all_cw = data_cw + ec_cw
    stream_bits: list[int] = []
    for cw in all_cw:
        for shift in range(7, -1, -1):
            stream_bits.append((cw >> shift) & 1)
    stream_bits.extend([0] * 7)  # 7 remainder bits for Version 4

    # 2) Build base 33x33 matrix & function reservation map
    size = 33
    base = [[0] * size for _ in range(size)]
    reserved = [[False] * size for _ in range(size)]

    def place_finder(top: int, left: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if 0 <= r < size and 0 <= c < size:
                    reserved[r][c] = True
                    if 0 <= dr <= 6 and 0 <= dc <= 6 and (
                        dr in (0, 6)
                        or dc in (0, 6)
                        or (2 <= dr <= 4 and 2 <= dc <= 4)
                    ):
                        base[r][c] = 1

    place_finder(0, 0)
    place_finder(0, size - 7)
    place_finder(size - 7, 0)

    # Alignment pattern at (26, 26)
    for dr in range(-2, 3):
        for dc in range(-2, 3):
            r, c = 26 + dr, 26 + dc
            reserved[r][c] = True
            base[r][c] = 1 if (abs(dr) == 2 or abs(dc) == 2 or (dr == 0 and dc == 0)) else 0

    # Timing patterns
    for i in range(8, size - 8):
        if not reserved[6][i]:
            reserved[6][i] = True
            base[6][i] = 1 if i % 2 == 0 else 0
        if not reserved[i][6]:
            reserved[i][6] = True
            base[i][6] = 1 if i % 2 == 0 else 0

    # Dark module & format info reservations
    reserved[size - 8][8] = True
    base[size - 8][8] = 1
    for c in (0, 1, 2, 3, 4, 5, 7, 8):
        reserved[8][c] = True
    for r in (0, 1, 2, 3, 4, 5, 7):
        reserved[r][8] = True
    for r in range(size - 7, size):
        reserved[r][8] = True
    for c in range(size - 8, size):
        reserved[8][c] = True

    # 3) Place data + EC bits in standard upward/downward 2-column zig-zag
    bit_idx = 0
    upward = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        row_iter = range(size - 1, -1, -1) if upward else range(size)
        for r in row_iter:
            for dc in (0, -1):
                c = col + dc
                if not reserved[r][c]:
                    base[r][c] = stream_bits[bit_idx]
                    bit_idx += 1
        upward = not upward
        col -= 2

    # 4) Apply mask 0 and write BCH(15,5) format bits
    mask_id = 0
    mat = [row[:] for row in base]
    for r in range(size):
        for c in range(size):
            if not reserved[r][c] and _mask_bit(mask_id, r, c):
                mat[r][c] ^= 1

    fmt = _format_bits_l(mask_id)
    tl_coords = [
        (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
        (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
    ]
    for idx_b, (r, c) in enumerate(tl_coords):
        mat[r][c] = (fmt >> (14 - idx_b)) & 1

    for idx_b in range(7):
        mat[size - 1 - idx_b][8] = (fmt >> (14 - idx_b)) & 1
    for idx_b in range(8):
        mat[8][size - 8 + idx_b] = (fmt >> (7 - idx_b)) & 1

    return mat


def generate_qr_svg_data_url(text: str, *, quiet_zone: int = 3) -> str:
    """Render QR matrix into a compact, crisp SVG data URI."""
    mat = build_qr_matrix(text)
    size = len(mat)
    total = size + quiet_zone * 2
    paths: list[str] = []
    for r, row in enumerate(mat):
        y = r + quiet_zone
        c = 0
        while c < size:
            if row[c]:
                run = 1
                while c + run < size and row[c + run]:
                    run += 1
                paths.append(f"M{c + quiet_zone} {y}h{run}v1h-{run}z")
                c += run
            else:
                c += 1
    path_d = "".join(paths)
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        f'shape-rendering="crispEdges">'
        f'<rect width="{total}" height="{total}" fill="#ffffff"/>'
        f'<path d="{path_d}" fill="#17202e"/></svg>'
    )
    return "data:image/svg+xml;utf8," + urllib.parse.quote(svg, safe="")
