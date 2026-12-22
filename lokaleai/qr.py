"""QR codes for the MFA setup, made in the app itself (ISO/IEC 18004: byte mode, error correction level M).

Only what an otpauth link needs, so there is no extra package and no picture service that would see the secret.
"""

from __future__ import annotations

# Per version (index 0 is unused): error correction codewords per block, and the number of blocks, for level M.
_ECC = (0, 10, 16, 26, 18, 24, 16, 18, 22, 22, 26, 30, 22, 22, 24, 24, 28, 28, 26, 26, 26)
_BLOCKS = (0, 1, 1, 1, 2, 2, 4, 4, 4, 5, 5, 5, 8, 9, 9, 10, 10, 11, 13, 14, 16)
MAX_VERSION = 20
QUIET = 4  # light modules around the code

# Exponents and logarithms in GF(256) with the QR polynomial.
_EXP = [1] * 255
for _i in range(1, 255):
    _v = _EXP[_i - 1] << 1
    _EXP[_i] = _v ^ 0x11D if _v & 0x100 else _v
_LOG = {v: i for i, v in enumerate(_EXP)}


def _mul(a: int, b: int) -> int:
    return _EXP[(_LOG[a] + _LOG[b]) % 255] if a and b else 0


def _codewords(version: int) -> int:
    """All codewords (data and error correction) a version holds."""
    bits = (16 * version + 128) * version + 64
    if version >= 2:
        n = version // 7 + 2
        bits -= (25 * n - 10) * n - 55
        if version >= 7:
            bits -= 36
    return bits // 8


def _capacity(version: int) -> int:
    return _codewords(version) - _ECC[version] * _BLOCKS[version]


def _generator(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        poly = [a ^ _mul(b, _EXP[i]) for a, b in zip(poly + [0], [0] + poly, strict=True)]
    return poly[1:]


def _remainder(data: list[int], gen: list[int]) -> list[int]:
    rest = [0] * len(gen)
    for byte in data:
        factor = byte ^ rest[0]
        rest = [r ^ _mul(g, factor) for r, g in zip(rest[1:] + [0], gen, strict=True)]
    return rest


def _data_codewords(data: bytes) -> tuple[int, list[int]]:
    for version in range(1, MAX_VERSION + 1):
        count_bits = 8 if version < 10 else 16
        if 4 + count_bits + 8 * len(data) <= 8 * _capacity(version):
            break
    else:
        raise ValueError("too long for a QR code")
    bits = f"{0b0100:04b}{len(data):0{count_bits}b}" + "".join(f"{b:08b}" for b in data)
    size = 8 * _capacity(version)
    bits += "0" * min(4, size - len(bits))
    bits += "0" * (-len(bits) % 8)
    words = [int(bits[i : i + 8], 2) for i in range(0, len(bits), 8)]
    pad = (0xEC, 0x11)
    words += [pad[i % 2] for i in range(_capacity(version) - len(words))]
    return version, words


def _interleave(version: int, words: list[int]) -> list[int]:
    blocks, ecc = _BLOCKS[version], _ECC[version]
    total = _codewords(version)
    short = total // blocks - ecc  # data length of the short blocks; the last ones hold one more
    long_from = blocks - total % blocks
    gen = _generator(ecc)
    data, check, at = [], [], 0
    for b in range(blocks):
        n = short + (b >= long_from)
        data.append(words[at : at + n])
        check.append(_remainder(data[-1], gen))
        at += n
    out = [d[i] for i in range(short + 1) for d in data if i < len(d)]
    return out + [e[i] for i in range(ecc) for e in check]


def _align_positions(version: int) -> list[int]:
    if version == 1:
        return []
    n = version // 7 + 2
    step = (version * 4 + n * 2 + 1) // (n * 2 - 2) * 2
    last = version * 4 + 10
    return [6] + [last - step * i for i in range(n - 1)][::-1]


_MASKS = (
    lambda x, y: (x + y) % 2 == 0,
    lambda x, y: y % 2 == 0,
    lambda x, y: x % 3 == 0,
    lambda x, y: (x + y) % 3 == 0,
    lambda x, y: (x // 3 + y // 2) % 2 == 0,
    lambda x, y: x * y % 2 + x * y % 3 == 0,
    lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
    lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0,
)


def _penalty(m: list[list[bool]]) -> int:
    n = len(m)
    score = 0
    for lines in (m, [list(c) for c in zip(*m, strict=True)]):
        for line in lines:
            text = "".join("1" if v else "0" for v in line)
            run = 1
            for i in range(1, n + 1):
                if i < n and text[i] == text[i - 1]:
                    run += 1
                    continue
                if run >= 5:
                    score += run - 2
                run = 1
            for pattern in ("00001011101", "10111010000"):
                score += 40 * sum(text.startswith(pattern, i) for i in range(n - 10))
    score += 3 * sum(m[y][x] == m[y][x + 1] == m[y + 1][x] == m[y + 1][x + 1] for y in range(n - 1) for x in range(n - 1))
    dark = sum(map(sum, m))
    return score + 10 * int(abs(dark * 20 - n * n * 10) / (n * n))


def _bch(value: int, poly: int, bits: int) -> int:
    rest = value
    for _ in range(bits):
        rest = (rest << 1) ^ ((rest >> (bits - 1)) * poly)
    return value << bits | rest


def matrix(text: str) -> list[list[bool]]:
    """The QR code as rows of modules (True = dark), without the quiet zone."""
    version, words = _data_codewords(text.encode())
    words = _interleave(version, words)
    n = version * 4 + 17
    dark = [[False] * n for _ in range(n)]
    fixed = [[False] * n for _ in range(n)]

    def put(x: int, y: int, value: bool) -> None:
        if 0 <= x < n and 0 <= y < n:
            dark[y][x], fixed[y][x] = value, True

    for i in range(n):  # timing
        put(6, i, i % 2 == 0)
        put(i, 6, i % 2 == 0)
    for cx, cy in ((3, 3), (n - 4, 3), (3, n - 4)):  # finders with their separators
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                put(cx + dx, cy + dy, max(abs(dx), abs(dy)) not in (2, 4))
    align = _align_positions(version)
    for cy in align:
        for cx in align:
            if (cx, cy) in ((6, 6), (6, n - 7), (n - 7, 6)):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    put(cx + dx, cy + dy, max(abs(dx), abs(dy)) != 1)
    if version >= 7:
        info = _bch(version, 0x1F25, 12)
        for i in range(18):
            bit = bool(info >> i & 1)
            put(n - 11 + i % 3, i // 3, bit)
            put(i // 3, n - 11 + i % 3, bit)

    def put_format(mask: int) -> None:
        info = _bch(mask, 0x537, 10) ^ 0x5412  # level M is 00
        bit = [bool(info >> i & 1) for i in range(15)]
        for i in range(6):
            put(8, i, bit[i])
        put(8, 7, bit[6])
        put(8, 8, bit[7])
        put(7, 8, bit[8])
        for i in range(9, 15):
            put(14 - i, 8, bit[i])
        for i in range(8):
            put(n - 1 - i, 8, bit[i])
        for i in range(8, 15):
            put(8, n - 15 + i, bit[i])
        put(8, n - 8, True)

    put_format(0)  # reserves the format area
    stream = [w >> (7 - k) & 1 for w in words for k in range(8)]
    at = 0
    for right in range(n - 1, 0, -2):
        if right <= 6:  # the timing column is skipped
            right -= 1
        for v in range(n):
            y = n - 1 - v if (right + 1) & 2 == 0 else v
            for x in (right, right - 1):
                if not fixed[y][x]:
                    dark[y][x] = at < len(stream) and bool(stream[at])
                    at += 1

    best, best_score = 0, None
    plain = [row[:] for row in dark]

    def masked(mask: int) -> None:
        fn = _MASKS[mask]
        for y in range(n):
            for x in range(n):
                dark[y][x] = plain[y][x] if fixed[y][x] else plain[y][x] != fn(x, y)
        put_format(mask)

    for mask in range(8):
        masked(mask)
        score = _penalty(dark)
        if best_score is None or score < best_score:
            best, best_score = mask, score
    masked(best)
    return dark


def qr_path(text: str) -> dict | None:
    """{size, d}: an SVG path with one unit per module, quiet zone included. None when the text is too long."""
    try:
        rows = matrix(text)
    except ValueError:
        return None
    parts = []
    for y, row in enumerate(rows):
        x = 0
        while x < len(row):
            if not row[x]:
                x += 1
                continue
            start = x
            while x < len(row) and row[x]:
                x += 1
            parts.append(f"M{start + QUIET} {y + QUIET}h{x - start}v1h-{x - start}z")
    return {"size": len(rows) + 2 * QUIET, "d": "".join(parts)}
