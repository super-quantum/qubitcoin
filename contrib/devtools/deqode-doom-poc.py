#!/usr/bin/env python3
# Copyright (c) 2025 Superquantum
# Distributed under the MIT software license, see the accompanying
# file COPYING or http://www.opensource.org/licenses/mit-license.php.

"""Standalone DOOM-Stern vs plain Stern proof-of-concept for deqode.

Demonstrates multi-target Decoding One Out of Many (Sendrier 2011) when the
stabilizer parity-check matrix H is seeded from hashPrevBlock alone (before
seeding DeriveColumns from SHA256(header[0:80])).

Usage:
    python3 contrib/devtools/deqode-doom-poc.py
"""

import hashlib
import itertools
import random
import struct
import time

CODE_TAG = "QubitcoinDeqode/code"
SYNDROME_TAG = "QubitcoinDeqode/syndrome"


class HashStream:
    def __init__(self, tag: str, seed: bytes):
        th = hashlib.sha256(tag.encode("ascii")).digest()
        self.prefix = th + th
        self.seed = bytes(seed)
        self.counter = 0
        self.used = 4
        self.block = b""

    def next(self) -> int:
        if self.used == 4:
            self.counter += 1
            self.used = 0
            self.block = hashlib.sha256(
                self.prefix + self.seed + self.counter.to_bytes(8, "big")
            ).digest()
        word = int.from_bytes(self.block[8 * self.used : 8 * self.used + 8], "big")
        self.used += 1
        return word


def derive_columns(n: int, r: int, seed: bytes, gate_mult: int = 24):
    st, res, avail = HashStream(CODE_TAG, seed), 0, 0

    def take(width: int) -> int:
        nonlocal res, avail
        if avail < width:
            res, avail = st.next(), 64
        v = res & ((1 << width) - 1)
        res >>= width
        avail -= width
        return v

    def below(bound: int) -> int:
        width = (bound - 1).bit_length()
        while True:
            v = take(width)
            if v < bound:
                return v

    cx, cz = [0] * n, [0] * n
    for i in range(r):
        cz[i] = 1 << i
    for _ in range(gate_mult * n):
        g, f = below(3), below(n)
        if g == 0:
            cx[f], cz[f] = cz[f], cx[f]
        elif g == 1:
            cz[f] ^= cx[f]
        else:
            s = below(n - 1)
            s += s >= f
            cx[s] ^= cx[f]
            cz[f] ^= cz[s]
    return cx, cz


def derive_syndrome(r: int, seed: bytes) -> int:
    st, v = HashStream(SYNDROME_TAG, seed), 0
    for i in range((r + 63) // 64):
        v |= st.next() << (64 * i)
    return v & ((1 << r) - 1)


def doom_stern(cols, syndromes, n, r, w, ell, p1, p2, rng, want=20):
    """Multi-target DOOM-Stern over a shared H (N = len(syndromes); N=1 is plain Stern)."""
    m, top_rows = len(cols), r - ell
    order = list(range(m))
    found, it = [], 0
    while len(found) < want:
        it += 1
        rng.shuffle(order)
        row_vec = [0] * r
        for j, c in enumerate(order):
            v = cols[c]
            for row in range(r):
                if (v >> row) & 1:
                    row_vec[row] |= 1 << j
        U = [1 << row for row in range(r)]
        piv_pos, row_cur = [], 0
        for j in range(m):
            if row_cur == top_rows:
                break
            p_row = next((rr for rr in range(row_cur, r) if (row_vec[rr] >> j) & 1), -1)
            if p_row == -1:
                continue
            if p_row != row_cur:
                row_vec[row_cur], row_vec[p_row] = row_vec[p_row], row_vec[row_cur]
                U[row_cur], U[p_row] = U[p_row], U[row_cur]
            for rr in range(r):
                if rr != row_cur and ((row_vec[rr] >> j) & 1):
                    row_vec[rr] ^= row_vec[row_cur]
                    U[rr] ^= U[row_cur]
            piv_pos.append(j)
            row_cur += 1
        if row_cur < top_rows:
            continue

        piv_set = set(piv_pos)
        rem = [j for j in range(m) if j not in piv_set]
        mid = len(rem) // 2

        def extract(j):
            top = sum((1 << rr) for rr in range(top_rows) if (row_vec[rr] >> j) & 1)
            win = sum((1 << rr) for rr in range(ell) if (row_vec[top_rows + rr] >> j) & 1)
            return order[j], top, win

        c1 = [extract(j) for j in rem[:mid]]
        c2 = [extract(j) for j in rem[mid:]]
        piv_orig = [order[j] for j in piv_pos]

        # Side 1: hash table on ell-bit window
        L1 = {}
        for comb in itertools.combinations(c1, p1):
            t_x = w_x = 0
            for _, t, wv in comb:
                t_x ^= t
                w_x ^= wv
            L1.setdefault(w_x, []).append((t_x, [o for o, _, _ in comb]))

        # Shared window projection of all N syndromes via U_win
        U_top, U_win = U[:top_rows], U[top_rows:]
        syn_win = [
            sum((1 << b) for b, u in enumerate(U_win) if (u & s).bit_count() & 1)
            for s in syndromes
        ]

        # Side 2 (multi-target): probe L1 for collisions B1*e1 == B2*e2 ^ s'_win
        c2_list = []
        for comb in itertools.combinations(c2, p2):
            t_x = w_x = 0
            for _, t, wv in comb:
                t_x ^= t
                w_x ^= wv
            c2_list.append((t_x, w_x, [o for o, _, _ in comb]))

        for j_idx, sw in enumerate(syn_win):
            for t2, w2, cols2 in c2_list:
                hits = L1.get(w2 ^ sw)
                if not hits:
                    continue
                s = syndromes[j_idx]
                st = sum((1 << b) for b, u in enumerate(U_top) if (u & s).bit_count() & 1)
                for t1, cols1 in hits:
                    e0 = st ^ t1 ^ t2
                    xm = zm = 0
                    for rr in range(top_rows):
                        if (e0 >> rr) & 1:
                            col = piv_orig[rr]
                            if col < n:
                                xm |= 1 << col
                            else:
                                zm |= 1 << (col - n)
                    for col in cols1 + cols2:
                        if col < n:
                            xm |= 1 << col
                        else:
                            zm |= 1 << (col - n)
                    if (xm | zm).bit_count() <= w:
                        found.append((j_idx, xm, zm))
                        if len(found) >= want:
                            return it, found
    return it, found


def main():
    # Same n=48, r=28, w=6 sizing used in src/test/deqode_tests.cpp
    n, r, w = 48, 28, 6
    prev_hash = bytes.fromhex(
        "0102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f20"
    )
    cx, cz = derive_columns(n, r, prev_hash)
    cols = cz + cx

    def syn_for_nonce(nonce: int) -> int:
        p80 = (
            struct.pack("<i", 0x20010000)
            + prev_hash
            + bytes(32)
            + struct.pack("<III", 0x11223344, 0x1C233D9A, nonce)
        )
        return derive_syndrome(r, hashlib.sha256(p80).digest())

    syns = [syn_for_nonce(i) for i in range(1024)]

    def verify(xm: int, zm: int, syn: int) -> bool:
        out = 0
        for q in range(n):
            if (xm >> q) & 1:
                out ^= cz[q]
            if (zm >> q) & 1:
                out ^= cx[q]
        return out == syn and (xm | zm).bit_count() <= w

    t0 = time.perf_counter()
    it1, f1 = doom_stern(cols, syns[:1], n, r, w, ell=10, p1=2, p2=2, rng=random.Random(1), want=20)
    dt1 = time.perf_counter() - t0

    t0 = time.perf_counter()
    itN, fN = doom_stern(cols, syns, n, r, w, ell=14, p1=2, p2=1, rng=random.Random(1), want=20)
    dtN = time.perf_counter() - t0

    assert all(verify(xm, zm, syns[j]) for j, xm, zm in f1)
    assert all(verify(xm, zm, syns[j]) for j, xm, zm in fN)
    print(f"Plain Stern (N=1,    ell=10, p=2:2): {len(f1)} valid witnesses in {it1:3d} iters ({dt1:.3f}s)")
    print(f"DOOM-Stern  (N=1024, ell=14, p=2:1): {len(fN)} valid witnesses in {itN:3d} iters ({dtN:.3f}s) -> {dt1/dtN:.1f}x faster")


if __name__ == "__main__":
    main()
