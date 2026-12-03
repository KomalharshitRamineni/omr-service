"""A faster merge_overlaying_bounding_boxes for homr 0.7.1, with the same result. homr_runner installs it.

homr groups overlapping shapes on each page by checking every pair (n*(n-1)/2 calls of is_overlapping: 2.6 million
on one test page, 0.88 s a page on a laptop). Here numpy first rules out the pairs whose centres are further apart
than the sum of their long sides, which is the quick test homr's is_overlapping starts with
(_can_shapes_possibly_touch), with a small margin so that rounding cannot rule out a pair homr would keep. homr's own
is_overlapping then decides every remaining pair, in the same order (i < j). The groups depend only on which pairs
overlap (union-find, listed in the order of their first shape), so the result is the same lists of the same shapes
in the same order: identical MusicXML on 27 of 27 test pages, merging 0.88 s -> 0.07 s a page (2026-12-02).
homr itself is not modified: its callers look the function up in homr.bounding_boxes, which install() replaces.
"""

import numpy as np
from homr import bounding_boxes as bb

_original_merge = bb.merge_overlaying_bounding_boxes
SMALL = 64  # below this many shapes homr's own loop is cheap; keep it
_CHUNK = 512  # rows of the distance matrix at a time, to bound memory on pages with many shapes


def merge_overlaying_bounding_boxes(boxes):
    boxes = list(boxes)
    n = len(boxes)
    if n < SMALL or any(isinstance(b, bb.BoundingBox) or not isinstance(b, bb.AngledBoundingBox) for b in boxes):
        return _original_merge(boxes)
    cx = np.array([b.box[0][0] for b in boxes], dtype=np.float64)
    cy = np.array([b.box[0][1] for b in boxes], dtype=np.float64)
    major = np.array([max(b.box[1]) for b in boxes], dtype=np.float64)
    uf = bb.UnionFind(n)
    for start in range(0, n, _CHUNK):
        rows = slice(start, min(n, start + _CHUNK))
        dist = np.sqrt((cx[rows, None] - cx[None, :]) ** 2 + (cy[rows, None] - cy[None, :]) ** 2)
        maybe = dist <= (major[rows, None] + major[None, :]) * (1 + 1e-9) + 1e-6
        for k, i in enumerate(range(rows.start, rows.stop)):
            for j in np.flatnonzero(maybe[k, i + 1:]) + i + 1:
                if boxes[i].is_overlapping(boxes[int(j)]):
                    uf.union(i, int(j))
    merged = {}
    for i in range(n):
        merged.setdefault(uf.find(i), []).append(boxes[i])
    return list(merged.values())


def install():
    bb.merge_overlaying_bounding_boxes = merge_overlaying_bounding_boxes
