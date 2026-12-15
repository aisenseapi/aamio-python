"""Field wire format. Interleaved RS(15,9) over GF(16), roots alpha^0 to alpha^5."""
from binascii import crc_hqx

EXP = (1, 2, 4, 8, 3, 6, 12, 11, 5, 10, 7, 14, 15, 13, 9)
LOG = (0,) + tuple(EXP.index(n) for n in range(1, 16))
MUL = tuple(tuple(EXP[(LOG[i]+LOG[j]) % 15] if i and j else 0
                  for j in range(16)) for i in range(16))


def _syndromes(row):
    result = []
    for x in EXP[:6]:
        y = 0
        for c in row:
            y = MUL[x][y] ^ c
        result.append(y)
    return result


def _solve(locations, values):
    # Unknown symbols have weights alpha^(14-i). Use the first n equations.
    n = len(locations)
    m = [[EXP[((14-i)*j) % 15] for i in locations] + [values[j]] for j in range(n)]
    for i in range(n):
        if not m[i][i]:
            raise ValueError("singular error pattern")
        inv = EXP[-LOG[m[i][i]]]
        m[i] = [MUL[inv][v] for v in m[i]]
        for j in range(n):
            if i != j:
                scale = MUL[m[j][i]]
                m[j] = [x ^ scale[y] for x, y in zip(m[j], m[i])]
    return [r[-1] for r in m]


def block(data):
    if len(data) != 9:
        raise ValueError("bad data length")
    return data + _solve(range(9, 15), _syndromes(data + [0]*6))


def repair(symbols):
    if len(symbols) != 15 or any(type(k) is not int or not 0 <= k < 16 for k in symbols):
        raise ValueError("bad symbol block")
    row = list(symbols)
    s = _syndromes(row)
    if not any(s):
        return row[:9], 0
    # Berlekamp-Massey, coefficients in ascending degree.
    c, b = [1]+[0]*6, [1]+[0]*6
    degree, shift, last = 0, 1, 1
    for i in range(6):
        d = s[i]
        for j in range(1, degree+1):
            d ^= MUL[c[j]][s[i-j]]
        if d:
            before = c.copy()
            factor = MUL[EXP[(LOG[d]-LOG[last]) % 15]]
            for j in range(shift, 7):
                c[j] ^= factor[b[j-shift]]
            if 2*degree <= i:
                degree, b, last, shift = i+1-degree, before, d, 0
        shift += 1
    if degree > 3:
        raise ValueError("too many errors")
    positions = []
    for i in range(15):
        y = 0
        for v in reversed(c[:degree+1]):
            y = MUL[EXP[i-14]][y] ^ v
        if y == 0:
            positions.append(i)
    if len(positions) != degree:
        raise ValueError("invalid error roots")
    bits = 0
    for i, change in zip(positions, _solve(positions, s)):
        row[i] ^= change
        bits += change.bit_count()
    if any(_syndromes(row)):
        raise ValueError("uncorrectable")
    return row[:9], bits


def count(n):
    if type(n) is not int or not 0 <= n <= 255:
        raise ValueError("expected 0..255 bytes")
    return (2*(n+2)+8)//9


def encode(data):
    n = len(data)
    size = count(n)
    head = [10, 1, n >> 4, n & 15]
    check = crc_hqx(bytes(head), 65535) & 255
    header = block(head + [check >> 4, check & 15, 0, 0, 0])
    raw = data + crc_hqx(data, 65535).to_bytes(2, "big")
    digits = [i for x in raw for i in (x >> 4, x & 15)]
    digits.extend([0]*(9*size - len(digits)))
    rows = [block(digits[i:i+9]) for i in range(0, len(digits), 9)]
    return header + [v for col in zip(*rows) for v in col]


def header(symbols):
    h, bits = repair(symbols[:15])
    if h[:2] != [10, 1] or any(h[6:]) or h[4]*16+h[5] != (crc_hqx(bytes(h[:4]), 65535) & 255):
        raise ValueError("invalid hop header")
    return h[2]*16+h[3], bits


def decode(symbols):
    n, bits = header(symbols)
    size = count(n)
    if len(symbols) != 15*(size+1):
        raise ValueError("wrong length")
    digits = []
    for offset in range(size):
        row, errors = repair(symbols[15+offset::size])
        digits.extend(row)
        bits += errors
    raw = bytes(a*16+b for a,b in zip(digits[::2],digits[1::2]))
    if any(digits[2*n+4:]) or crc_hqx(raw[:n],65535) != int.from_bytes(raw[n:n+2],"big"):
        raise ValueError("bad payload")
    return raw[:n], bits
