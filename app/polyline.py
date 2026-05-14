"""
Decoder for Strava's encoded polyline strings (Google polyline format).

Strava puts a compact encoded polyline in `map.summary_polyline` on activity
responses. This is the standard Google polyline encoding — variable-length
chunks of base64-ish bytes that decode to a sequence of (lat, lng) pairs.

We need this for suburbs-crossed sampling: pick N points along the route at
roughly even intervals and reverse-geocode each.
"""

from __future__ import annotations


def decode_polyline(encoded: str) -> list[tuple[float, float]]:
    """Decode a Google-style polyline string into [(lat, lng), ...].

    Returns an empty list on malformed input rather than raising — callers
    have nothing useful to do with the exception anyway.
    """
    if not encoded:
        return []
    out: list[tuple[float, float]] = []
    index = 0
    lat = 0
    lng = 0
    length = len(encoded)
    try:
        while index < length:
            # Decode the latitude delta.
            shift = 0
            result = 0
            while True:
                b = ord(encoded[index]) - 63
                index += 1
                result |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            dlat = ~(result >> 1) if (result & 1) else (result >> 1)
            lat += dlat

            # Decode the longitude delta.
            shift = 0
            result = 0
            while True:
                b = ord(encoded[index]) - 63
                index += 1
                result |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            dlng = ~(result >> 1) if (result & 1) else (result >> 1)
            lng += dlng

            out.append((lat / 1e5, lng / 1e5))
    except (IndexError, ValueError):
        # Truncated input — return whatever we managed to decode.
        return out
    return out


def sample_evenly(
    points: list[tuple[float, float]], n: int
) -> list[tuple[float, float]]:
    """Pick `n` points from `points` at roughly equal index intervals.

    Used for the suburbs-crossed feature: we don't need every point on the
    polyline, just a handful spread across the ride. Always includes the
    first and last point.
    """
    if not points or n <= 0:
        return []
    if len(points) <= n:
        return list(points)
    step = (len(points) - 1) / (n - 1)
    return [points[round(i * step)] for i in range(n)]
