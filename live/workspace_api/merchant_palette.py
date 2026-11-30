"""Stable, low-chroma chart colors and conservative recognition of original automatic colors."""

import colorsys
import math
from functools import lru_cache

NEUTRAL = "#6b7280"
PALETTE_VERSION = 2

# Steel blue, clay, teal, ochre, mauve and sage anchor the first six identities.
# Tints with differing lightness extend that set before using the wider muted gamut.
CURATED = (
    "#4d78a0",
    "#b37963",
    "#41756d",
    "#92723c",
    "#865670",
    "#81936d",
    "#78658f",
    "#956247",
    "#a77683",
    "#537e8c",
    "#796c50",
    "#ac8b73",
    "#665767",
    "#5e7354",
    "#8094a5",
    "#9c7f9b",
    "#8e5f5c",
    "#6f8359",
)
MIN_CURATED_DISTANCE = 0.072


def components(color):
    return tuple(int(color[n : n + 2], 16) / 255 for n in (1, 3, 5))


def linear(value):
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


@lru_cache(maxsize=16384)
def lab(color):
    r, g, b = map(linear, components(color))
    l = (0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b) ** (1 / 3)
    m = (0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b) ** (1 / 3)
    s = (0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b) ** (1 / 3)
    return (
        0.2104542553 * l + 0.793617785 * m - 0.004072047 * s,
        1.9779984951 * l - 2.428592205 * m + 0.4505937099 * s,
        0.0259040371 * l + 0.7827717662 * m - 0.808675766 * s,
    )


def distance(left, right):
    return sum((x - y) ** 2 for x, y in zip(lab(left), lab(right)))


def contrast(color):
    r, g, b = map(linear, components(color))
    return 1.05 / (0.2126 * r + 0.7152 * g + 0.0722 * b + 0.05)


def muted(color):
    _, a, b = lab(color)
    return (
        0.033 <= math.hypot(a, b) <= 0.105
        and colorsys.rgb_to_hls(*components(color))[2] <= 0.43
        and contrast(color) >= 3.1
        and distance(color, NEUTRAL) >= 0.055**2
    )


def hls_color(hue, light, saturation):
    rgb = colorsys.hls_to_rgb(hue / 360, light, saturation)
    return "#" + "".join(f"{round(v * 255):02x}" for v in rgb)


@lru_cache(maxsize=1)
def supplementary():
    candidates = dict.fromkeys(
        hls_color(h, l, s)
        for h in range(0, 360, 3)
        for l in (0.29, 0.34, 0.39, 0.44, 0.49, 0.54, 0.59)
        for s in (0.17, 0.23, 0.29, 0.35, 0.41)
    )
    return tuple(c for c in candidates if muted(c))


def more_muted_colors(supplier_id, used):
    # Visit every RGB value in a deterministic permutation, retaining only the same
    # low-chroma, contrast-qualified gamut. This handles long-lived catalogs.
    start = supplier_id * 2654435761
    result = []
    for i in range(1 << 24):
        c = f"#{(start + i * 0x9E3779) & 0xFFFFFF:06x}"
        if c not in used and muted(c):
            result.append(c)
            if len(result) >= 128:
                break
    if not result:
        raise ValueError("no unused muted RGB color is available")
    return result


def scores(candidates, used):
    anchors = used | {NEUTRAL, "#f7f8fa", "#172032"}
    return {c: min(distance(c, old) for old in anchors) for c in candidates if c not in used}


def allocate(ids, stored):
    used = {r["color"] for r in stored}
    assigned = {}
    candidates = None
    for sid in sorted(ids):
        # Reserving space around dormant colors keeps the palette distinct on re-selection.
        color = next(
            (
                c
                for c in CURATED
                if c not in used
                and muted(c)
                and all(distance(c, old) >= MIN_CURATED_DISTANCE**2 for old in used)
            ),
            None,
        )
        if color is None:
            if candidates is None:
                candidates = scores(supplementary(), used)
            if not candidates:
                candidates = scores(more_muted_colors(sid, used), used)
            color = max(candidates, key=candidates.get)
        assigned[sid] = color
        used.add(color)
        if candidates is not None:
            candidates.pop(color, None)
            for c, dist in candidates.items():
                candidates[c] = min(dist, distance(c, color))
    return assigned


def original_automatic_prefix(stored_colors):
    """Recognize the original v1 automatic sequence from its actual stored hex values.

    The old allocator always picked the same next color for a given palette and
    never released dormant colors. A missing prefix member makes later origins
    uncertain. Colors outside the confirmed prefix are left alone.
    """
    legacy = dict.fromkeys(
        hls_color(h, l, s)
        for h in range(0, 360, 3)
        for l in (0.30, 0.38, 0.46, 0.54, 0.60)
        for s in (0.48, 0.64, 0.80)
    )
    eligible = (c for c in legacy if contrast(c) >= 3 and distance(c, NEUTRAL) >= 0.06**2)
    remaining = scores(eligible, set())
    known = set()
    while remaining and len(known) < len(stored_colors):
        color = max(remaining, key=remaining.get)
        if color not in stored_colors:
            break
        known.add(color)
        del remaining[color]
        for c, dist in remaining.items():
            remaining[c] = min(dist, distance(c, color))
    return known
