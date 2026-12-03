"""The faster shape grouping (omr_service.homr_speedups) must give exactly what homr's own function gives."""

import numpy as np
import pytest
from homr import bounding_boxes as bb

from omr_service import homr_speedups


def shapes(seed, n, kind):
    """n shapes scattered like the marks on a page: mostly small, some long and thin, some touching or repeated."""
    rng = np.random.default_rng(seed)
    out = []
    for _ in range(n):
        r = rng.random()
        if r < 0.1 and out:  # a repeat of an earlier shape
            out.append(kind(out[int(rng.integers(len(out)))].box, None))
            continue
        cx, cy = rng.uniform(0, 1200, 2)
        if r < 0.25:  # stems and line pieces
            w, h = rng.uniform(1, 4), rng.uniform(30, 300)
        elif r < 0.35 and out:  # touching an earlier shape along its long side
            (px, py), (pw, ph), pa = out[-1].box
            cx, cy, w, h = px + (pw + 6) / 2, py, 6.0, ph
        else:  # noteheads, dots, accidentals
            w, h = rng.uniform(3, 25, 2)
        angle = float(rng.choice([0.0, 90.0, rng.uniform(-80, 80)]))
        out.append(kind(((float(cx), float(cy)), (float(w), float(h)), angle), None))
    return out


def as_ids(groups):
    return [[id(box) for box in group] for group in groups]


@pytest.mark.parametrize("kind", [bb.RotatedBoundingBox, bb.BoundingEllipse])
@pytest.mark.parametrize("seed", range(4))
def test_same_groups_in_the_same_order_as_homr(seed, kind):
    boxes = shapes(seed, 700, kind)
    ours = homr_speedups.merge_overlaying_bounding_boxes(boxes)
    assert as_ids(ours) == as_ids(homr_speedups._original_merge(boxes))
    assert any(len(group) > 1 for group in ours)  # some shapes did overlap


def test_few_shapes_go_to_homr_unchanged():
    boxes = shapes(9, homr_speedups.SMALL - 1, bb.RotatedBoundingBox)
    assert as_ids(homr_speedups.merge_overlaying_bounding_boxes(boxes)) == as_ids(homr_speedups._original_merge(boxes))


def test_homr_runner_installs_it():
    from omr_service import homr_runner  # noqa: F401  (installs the speed-up on import)

    assert bb.merge_overlaying_bounding_boxes is homr_speedups.merge_overlaying_bounding_boxes
