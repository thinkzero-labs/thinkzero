"""Ed25519 (RFC 8032, pure EdDSA) in the standard library, so tz keeps no dependencies.

Plain Python ints are slow next to a C library: a signature takes a few milliseconds and a check about twice that.
A fleet writes a few records a minute, so that is enough. Keys are 32-byte seeds, public keys and signatures are
the RFC's byte strings. The check is cofactorless ([S]B == R + [k]A), as most libraries do it."""
from __future__ import annotations

import hashlib

P = 2**255 - 19
L = 2**252 + 27742317777372353535851937790883648493
D = -121665 * pow(121666, P - 2, P) % P
SQRT_M1 = pow(2, (P - 1) // 4, P)
_Point = tuple[int, int, int, int]  # extended coordinates X, Y, Z, T with x = X/Z, y = Y/Z, x*y = T/Z


def _add(p: _Point, q: _Point) -> _Point:
    x1, y1, z1, t1 = p
    x2, y2, z2, t2 = q
    a, b = (y1 - x1) * (y2 - x2) % P, (y1 + x1) * (y2 + x2) % P
    c, d = 2 * t1 * t2 * D % P, 2 * z1 * z2 % P
    e, f, g, h = b - a, d - c, d + c, b + a
    return e * f % P, g * h % P, f * g % P, e * h % P


def _double(p: _Point) -> _Point:
    x1, y1, z1, _ = p
    a, b, c = x1 * x1 % P, y1 * y1 % P, 2 * z1 * z1 % P
    h = a + b
    e, g = h - (x1 + y1) * (x1 + y1), a - b
    f = c + g
    return e * f % P, g * h % P, f * g % P, e * h % P


_ZERO: _Point = (0, 1, 1, 0)


def _mul(k: int, p: _Point) -> _Point:
    q = _ZERO
    while k:
        if k & 1:
            q = _add(q, p)
        p, k = _double(p), k >> 1
    return q


def _recover_x(y: int, sign: int) -> int | None:
    if y >= P:
        return None
    x2 = (y * y - 1) * pow(D * y * y + 1, P - 2, P) % P
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (P + 3) // 8, P)
    if (x * x - x2) % P:
        x = x * SQRT_M1 % P
    if (x * x - x2) % P:
        return None
    return P - x if (x & 1) != sign else x


_BY = 4 * pow(5, P - 2, P) % P
_BX = _recover_x(_BY, 0) or 0
BASE: _Point = (_BX, _BY, 1, _BX * _BY % P)
_TABLE = [BASE]  # 2^i * B, so a signature needs adds only
for _ in range(255):  # scalars here stay under 2^256
    _TABLE.append(_double(_TABLE[-1]))


def _mul_base(k: int) -> _Point:
    q, i = _ZERO, 0
    while k:
        if k & 1:
            q = _add(q, _TABLE[i])
        k, i = k >> 1, i + 1
    return q


def _encode(p: _Point) -> bytes:
    zi = pow(p[2], P - 2, P)
    x, y = p[0] * zi % P, p[1] * zi % P
    return (y | ((x & 1) << 255)).to_bytes(32, "little")


def _decode(s: bytes) -> _Point | None:
    if len(s) != 32:
        return None
    y = int.from_bytes(s, "little")
    sign, y = y >> 255, y & ((1 << 255) - 1)
    x = _recover_x(y, sign)
    return None if x is None else (x, y, 1, x * y % P)


def _same(p: _Point, q: _Point) -> bool:
    return (p[0] * q[2] - q[0] * p[2]) % P == 0 and (p[1] * q[2] - q[1] * p[2]) % P == 0


def _h(*parts: bytes) -> int:
    return int.from_bytes(hashlib.sha512(b"".join(parts)).digest(), "little")


def _expand(seed: bytes) -> tuple[int, bytes]:
    if len(seed) != 32:
        raise ValueError("an Ed25519 seed is 32 bytes")
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], "little") & ((1 << 254) - 8) | (1 << 254)
    return a, h[32:]


def public_key(seed: bytes) -> bytes:
    return _encode(_mul_base(_expand(seed)[0]))


def sign(seed: bytes, msg: bytes) -> bytes:
    a, prefix = _expand(seed)
    pub = _encode(_mul_base(a))
    r = _h(prefix, msg) % L
    big_r = _encode(_mul_base(r))
    s = (r + _h(big_r, pub, msg) * a) % L
    return big_r + s.to_bytes(32, "little")


def verify(pub: bytes, msg: bytes, sig: bytes) -> bool:
    if len(sig) != 64 or len(pub) != 32:
        return False
    a, r = _decode(pub), _decode(sig[:32])
    s = int.from_bytes(sig[32:], "little")
    if a is None or r is None or s >= L:
        return False
    k = _h(sig[:32], pub, msg) % L
    return _same(_mul_base(s), _add(r, _mul(k, a)))
