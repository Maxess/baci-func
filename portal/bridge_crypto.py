"""Stdlib-only HKDF-SHA256 + AES-256-GCM for the school-site bridge.

The site plugin (school-classroom v0.5.x) encrypts the bot inventory
(``groupBox``: bot tokens + messenger groups) with AES-256-GCM under
an HKDF-SHA256-derived key. Python's stdlib has no AES, so the block
cipher is implemented here directly (encrypt direction only — GCM's
CTR mode uses the encryption function for both directions). Correctness
is cross-checked against the ``cryptography`` package in the tests.
"""
from __future__ import annotations

import hashlib
import hmac


def hkdf_sha256(ikm: bytes, length: int, info: bytes = b"",
                salt: bytes | None = None) -> bytes:
    """RFC 5869 HKDF-SHA256 (PHP ``hash_hkdf('sha256', ..., null salt)``)."""
    if salt is None:
        salt = b"\x00" * 32
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    out = b""
    block = b""
    counter = 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        out += block
        counter += 1
    return out[:length]


# --------------------------------------------------------------------- AES
def _gf_mul(a: int, b: int) -> int:
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1B
        b >>= 1
    return p


def _gf_pow(a: int, e: int) -> int:
    r = 1
    while e:
        if e & 1:
            r = _gf_mul(r, a)
        a = _gf_mul(a, a)
        e >>= 1
    return r


def _rotl8(x: int, n: int) -> int:
    return ((x << n) | (x >> (8 - n))) & 0xFF


def _make_sbox():
    box = []
    for i in range(256):
        inv = 0 if i == 0 else _gf_pow(i, 254)
        box.append(inv ^ _rotl8(inv, 1) ^ _rotl8(inv, 2)
                   ^ _rotl8(inv, 3) ^ _rotl8(inv, 4) ^ 0x63)
    return box


_SBOX = _make_sbox()
_RCON = [0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36, 0x6C, 0xD8]
_KEY_CACHE: dict = {}


def _expand_key(key: bytes):
    cached = _KEY_CACHE.get(key)
    if cached:
        return cached
    nk = len(key) // 4
    nr = nk + 6
    words = [list(key[4 * i:4 * i + 4]) for i in range(nk)]
    for i in range(nk, 4 * (nr + 1)):
        temp = list(words[i - 1])
        if i % nk == 0:
            temp = temp[1:] + temp[:1]
            temp = [_SBOX[b] for b in temp]
            temp[0] ^= _RCON[i // nk - 1]
        elif nk > 6 and i % nk == 4:
            temp = [_SBOX[b] for b in temp]
        words.append([words[i - nk][j] ^ temp[j] for j in range(4)])
    _KEY_CACHE[key] = (words, nr)
    return words, nr


def _aes_encrypt_block(key: bytes, block: bytes) -> bytes:
    words, nr = _expand_key(key)
    st = [[block[c * 4 + r] for c in range(4)] for r in range(4)]  # st[row][col]

    def add_rk(rnd):
        for c in range(4):
            for r in range(4):
                st[r][c] ^= words[rnd * 4 + c][r]

    def sub_bytes():
        for r in range(4):
            for c in range(4):
                st[r][c] = _SBOX[st[r][c]]

    def shift_rows():
        for r in range(1, 4):
            row = [st[r][c] for c in range(4)]
            for c in range(4):
                st[r][c] = row[(c + r) % 4]

    def mix_columns():
        for c in range(4):
            a = [st[r][c] for r in range(4)]
            st[0][c] = _gf_mul(a[0], 2) ^ _gf_mul(a[1], 3) ^ a[2] ^ a[3]
            st[1][c] = a[0] ^ _gf_mul(a[1], 2) ^ _gf_mul(a[2], 3) ^ a[3]
            st[2][c] = a[0] ^ a[1] ^ _gf_mul(a[2], 2) ^ _gf_mul(a[3], 3)
            st[3][c] = _gf_mul(a[0], 3) ^ a[1] ^ a[2] ^ _gf_mul(a[3], 2)

    add_rk(0)
    for rnd in range(1, nr):
        sub_bytes()
        shift_rows()
        mix_columns()
        add_rk(rnd)
    sub_bytes()
    shift_rows()
    add_rk(nr)
    return bytes(st[r][c] for c in range(4) for r in range(4))


# --------------------------------------------------------------------- GCM
def _gf_mul128(x: int, y: int) -> int:
    z = 0
    v = y
    for i in range(128):
        if (x >> (127 - i)) & 1:
            z ^= v
        v = (v >> 1) ^ 0xE1000000000000000000000000000000 if v & 1 else v >> 1
    return z


def _ghash(h_int: int, data: bytes) -> int:
    y = 0
    for off in range(0, len(data), 16):
        y ^= int.from_bytes(data[off:off + 16], "big")
        y = _gf_mul128(y, h_int)
    return y


def _inc32(block: bytes) -> bytes:
    ctr = int.from_bytes(block[12:], "big")
    return block[:12] + ((ctr + 1) & 0xFFFFFFFF).to_bytes(4, "big")


def _gctr(key: bytes, icb: bytes, data: bytes) -> bytes:
    out = bytearray()
    cb = icb
    for off in range(0, len(data), 16):
        ks = _aes_encrypt_block(key, cb)
        chunk = data[off:off + 16]
        out += bytes(a ^ b for a, b in zip(chunk, ks))
        cb = _inc32(cb)
    return bytes(out)


def _pad16(b: bytes) -> bytes:
    return b + b"\x00" * ((16 - len(b) % 16) % 16)


def _gcm_tag(key: bytes, nonce: bytes, ciphertext: bytes, aad: bytes) -> bytes:
    h = int.from_bytes(_aes_encrypt_block(key, b"\x00" * 16), "big")
    j0 = nonce + b"\x00\x00\x00\x01"
    lengths = (len(aad) * 8).to_bytes(8, "big") + (len(ciphertext) * 8).to_bytes(8, "big")
    s = _ghash(h, _pad16(aad) + _pad16(ciphertext) + lengths)
    return (s ^ int.from_bytes(_aes_encrypt_block(key, j0), "big")).to_bytes(16, "big")


def aes_gcm_encrypt(key: bytes, nonce: bytes, plaintext: bytes, aad: bytes = b""):
    """AES-GCM encrypt (12-byte nonce). Returns (ciphertext, tag)."""
    if len(nonce) != 12:
        raise ValueError("GCM nonce must be 12 bytes")
    j0 = nonce + b"\x00\x00\x00\x01"
    ct = _gctr(key, _inc32(j0), plaintext)
    return ct, _gcm_tag(key, nonce, ct, aad)


def aes_gcm_decrypt(key: bytes, nonce: bytes, ciphertext: bytes, tag: bytes,
                    aad: bytes = b"") -> bytes:
    """AES-GCM decrypt with tag verification. Raises ValueError on mismatch."""
    if len(nonce) != 12:
        raise ValueError("GCM nonce must be 12 bytes")
    expected = _gcm_tag(key, nonce, ciphertext, aad)
    if not hmac.compare_digest(expected, tag):
        raise ValueError("GCM tag mismatch")
    j0 = nonce + b"\x00\x00\x00\x01"
    return _gctr(key, _inc32(j0), ciphertext)
