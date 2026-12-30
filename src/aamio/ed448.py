"""Ed448 signatures, checked and never made: RFC 8032, with nothing but the standard library.

The guide at https://aamio.at/llms.txt is signed with Ed448, and PyNaCl, the one library this client needs, has only
Ed25519. What is checked here is public, the key, the text and the signature, so nothing has to take the same time for
every input, and there is no signing here because that would. One check takes some thousandths of a second.

The equation is the one RFC 8032 gives, with the cofactor, 4[S]B = 4R + 4[k]A, which is how OpenSSL checks one, and
aamio for Node asks OpenSSL. A key that is a point of small order is refused as well, and so is a first half that is:
a key like that fits signatures nobody made with it.
"""

import hashlib

KEY_BYTES = 57
SIGNATURE_BYTES = 114

_P = 2 ** 448 - 2 ** 224 - 1
_ORDER = 2 ** 446 - 13818066809895115352007386748515426880336692474882178609894547503885
_D = -39081
_BASE = (224580040295924300187604334099896036246789641632564134246125461686950415467406032909029192869357953282578032075146446173674602635247710,
         298819210078481492676017930443930673437544040154080242095928241372331506189835876003536878655418784733982303233503462500531545062832660, 1)
_NEUTRAL = (0, 1, 1)


def _add(one, other):
    """Two points added, in projective coordinates. Complete: no pair of points on the curve is an exception."""
    x1, y1, z1 = one
    x2, y2, z2 = other
    a = z1 * z2 % _P
    b = a * a % _P
    c = x1 * x2 % _P
    d = y1 * y2 % _P
    e = _D * c * d % _P
    f, g = b - e, b + e
    h = (x1 + y1) * (x2 + y2)
    return a * f * (h - c - d) % _P, a * g * (d - c) % _P, f * g % _P


def _double(point):
    x, y, z = point
    b = (x + y) ** 2 % _P
    c = x * x % _P
    d = y * y % _P
    e = c + d
    j = e - 2 * z * z
    return (b - e) * j % _P, e * (c - d) % _P, e * j % _P


def _point(data):
    """The point 57 bytes stand for, or None: a number past the field, a point off the curve and a zero with a sign are none."""
    y = int.from_bytes(data, "little")
    sign, y = y >> 455, y & (1 << 455) - 1
    if y >= _P:
        return None
    u, v = (y * y - 1) % _P, (_D * y * y - 1) % _P
    x = u ** 3 * v * pow(u ** 5 * v ** 3, (_P - 3) // 4, _P) % _P
    if (v * x * x - u) % _P or (sign and not x):
        return None
    return (_P - x if x & 1 != sign else x), y, 1


def _small(point):
    """Whether four times the point is nothing."""
    x, y, z = _double(_double(point))
    return x == 0 and y == z


def verify(public, message, signature):
    """Whether signature, 114 bytes, is the Ed448 signature of message by the key public, 57 bytes."""
    if len(public) != KEY_BYTES or len(signature) != SIGNATURE_BYTES:
        return False
    key, first = _point(public), _point(signature[:KEY_BYTES])
    scalar = int.from_bytes(signature[KEY_BYTES:], "little")
    if key is None or first is None or scalar >= _ORDER or _small(key) or _small(first):
        return False
    # dom4 of RFC 8032: the name, no prehash, and a context of no bytes.
    digest = hashlib.shake_256(b"SigEd448\x00\x00" + signature[:KEY_BYTES] + public + message).digest(SIGNATURE_BYTES)
    challenge = _ORDER - int.from_bytes(digest, "little") % _ORDER
    # [S]B - [k]A, both at once, bit by bit from the top.
    both = _add(_BASE, key)
    total = _NEUTRAL
    for bit in range(446, -1, -1):
        total = _double(total)
        base, minus = scalar >> bit & 1, challenge >> bit & 1
        if base or minus:
            total = _add(total, both if base and minus else _BASE if base else key)
    return _small(_add(total, (_P - first[0], first[1], 1)))
