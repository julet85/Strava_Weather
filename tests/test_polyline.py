"""Tests for app.polyline — Google-style polyline decoder."""

from __future__ import annotations

from app.polyline import decode_polyline, sample_evenly


def test_decode_polyline_canonical_example() -> None:
    """Google's documented example: '_p~iF~ps|U_ulLnnqC_mqNvxq`@'."""
    encoded = "_p~iF~ps|U_ulLnnqC_mqNvxq`@"
    points = decode_polyline(encoded)
    assert len(points) == 3
    # Documented decoded values, to 5 decimal places.
    assert abs(points[0][0] - 38.5) < 0.001
    assert abs(points[0][1] - (-120.2)) < 0.001
    assert abs(points[1][0] - 40.7) < 0.001
    assert abs(points[1][1] - (-120.95)) < 0.001
    assert abs(points[2][0] - 43.252) < 0.001
    assert abs(points[2][1] - (-126.453)) < 0.001


def test_decode_empty_returns_empty() -> None:
    assert decode_polyline("") == []


def test_decode_malformed_returns_partial() -> None:
    # Truncated input — should return whatever was successfully decoded.
    result = decode_polyline("_p~iF")
    assert result == []  # incomplete pair — nothing decoded


def test_sample_evenly_basic() -> None:
    pts = [(i, i) for i in range(10)]
    sampled = sample_evenly(pts, 3)
    # First and last should be included, plus one in the middle.
    assert sampled[0] == (0, 0)
    assert sampled[-1] == (9, 9)
    assert len(sampled) == 3


def test_sample_evenly_n_greater_than_points() -> None:
    """If we ask for more samples than we have, get them all."""
    pts = [(0, 0), (1, 1), (2, 2)]
    assert sample_evenly(pts, 10) == pts


def test_sample_evenly_empty() -> None:
    assert sample_evenly([], 5) == []
    assert sample_evenly([(0, 0)], 0) == []
