"""OKHSL -> sRGB conversion, port of tau-tui/src/oklab.ts (OKHSL subset).

Björn Ottosson's color spaces; saturation is relative to the sRGB gamut at each
hue and lightness. Port of his reference implementation (MIT).
"""

from __future__ import annotations

import math
import re
from typing import Tuple

Vector = Tuple[float, float, float]
Matrix = tuple  # 3x3 as tuple of 3-tuples

LINEAR_SRGB_TO_LMS = (
    (0.4122214694707629, 0.5363325372617349, 0.0514459932675022),
    (0.2119034958178251, 0.6806995506452344, 0.1073969535369405),
    (0.0883024591900564, 0.2817188391361215, 0.6299787016738222),
)
LMS_TO_LAB = (
    (0.210454268309314, 0.793617774702305, -0.0040720430116193),
    (1.9779985324311684, -2.42859224204858, 0.450593709617411),
    (0.0259040424655478, 0.7827717124575296, -0.8086757549230774),
)
LAB_TO_LMS = (
    (1, 0.3963377773761749, 0.2158037573099136),
    (1, -0.1055613458156586, -0.0638541728258133),
    (1, -0.0894841775298119, -1.2914855480194092),
)
LMS_TO_LINEAR_SRGB = (
    (4.0767416360759583, -3.3077115392580629, 0.2309699031821043),
    (-1.2684379732850315, 2.6097573492876882, -0.341319376002657),
    (-0.0041960761386756, -0.7034186179359362, 1.7076146940746117),
)

SATURATION_FIT = (
    ((-1.8817031, -0.80936501), (1.19086277, 1.76576728, 0.59662641, 0.75515197, 0.56771245)),
    ((1.8144408, -1.19445267), (0.73956515, -0.45954404, 0.08285427, 0.12541073, -0.14503204)),
    ((0.13110758, 1.81333971), (1.35733652, -0.00915799, -1.1513021, -0.50559606, 0.00692167)),
)

K1 = 0.206
K2 = 0.03
K3 = (1 + K1) / (1 + K2)


def _multiply(m: Matrix, vec: Vector) -> Vector:
    x, y, z = vec
    return tuple(row[0] * x + row[1] * y + row[2] * z for row in m)


def _okhsl_to_oklab_lightness(x: float) -> float:
    return (x * x + K1 * x) / (K3 * (x + K2))


def _linear_to_srgb(value: float) -> float:
    return 1.055 * value ** (1 / 2.4) - 0.055 if value > 0.0031308 else 12.92 * value


def _oklab_to_linear_srgb(lab: Vector) -> Vector:
    lms = tuple(v**3 for v in _multiply(LAB_TO_LMS, lab))
    return _multiply(LMS_TO_LINEAR_SRGB, lms)


def _linear_srgb_to_rgb(linear: Vector) -> Tuple[int, int, int]:
    return tuple(round(min(1, max(0, _linear_to_srgb(v))) * 255) for v in linear)


def _lms_slopes(a: float, b: float) -> Vector:
    return tuple(row[1] * a + row[2] * b for row in LAB_TO_LMS)


def _max_saturation(a: float, b: float) -> float:
    channel = 2
    for i, (point, _) in enumerate(SATURATION_FIT):
        if i == 2 or point[0] * a + point[1] * b > 1:
            channel = i
            break
    k0, k1, k2, k3, k4 = SATURATION_FIT[channel][1]
    weights = LMS_TO_LINEAR_SRGB[channel]
    saturation = k0 + k1 * a + k2 * b + k3 * a * a + k4 * a * b

    slopes = _lms_slopes(a, b)
    base = [1 + saturation * k for k in slopes]
    dot = lambda values: sum(weights[i] * values[i] for i in range(3))
    f = dot([v**3 for v in base])
    f1 = dot([3 * slopes[i] * base[i] ** 2 for i in range(3)])
    f2 = dot([6 * slopes[i] ** 2 * base[i] for i in range(3)])
    return saturation - (f * f1) / (f1 * f1 - 0.5 * f * f2)


def _cusp(a: float, b: float):
    saturation = _max_saturation(a, b)
    linear = _oklab_to_linear_srgb((1, saturation * a, saturation * b))
    lightness = (1 / max(linear)) ** (1 / 3)
    return (lightness, lightness * saturation)


def _max_chroma(a: float, b: float, lightness: float, cusp_lb):
    cusp_l, cusp_c = cusp_lb
    if lightness <= cusp_l:
        return (cusp_c * lightness) / cusp_l
    t = (cusp_c * (lightness - 1)) / (cusp_l - 1)
    slopes = _lms_slopes(a, b)
    lms = [lightness + t * k for k in slopes]
    cubes = [v**3 for v in lms]
    first = [3 * slopes[i] * lms[i] ** 2 for i in range(3)]
    second = [6 * slopes[i] ** 2 * lms[i] for i in range(3)]
    dot = lambda row, values: row[0] * values[0] + row[1] * values[1] + row[2] * values[2]
    steps = []
    for row in LMS_TO_LINEAR_SRGB:
        f = dot(row, cubes) - 1
        f1 = dot(row, first)
        f2 = dot(row, second)
        u = f1 / (f1 * f1 - 0.5 * f * f2)
        steps.append(-f * u if u >= 0 else float("inf"))
    return t + min(steps)


def _chroma_stops(L: float, a: float, b: float):
    peak = _cusp(a, b)
    c_max = _max_chroma(a, b, L, peak)
    k = c_max / min(L * (peak[1] / peak[0]), (1 - L) * (peak[1] / (1 - peak[0])))
    mid_s = 0.11516993 + 1 / (
        7.4477897
        + 4.1590124 * b
        + a * (
            -2.19557347
            + 1.75198401 * b
            + a * (
                -2.13704948
                - 10.02301043 * b
                + a * (-4.24894561 + 5.38770819 * b + 4.69891013 * a)
            )
        )
    )
    mid_t = 0.11239642 + 1 / (
        1.6132032
        - 0.68124379 * b
        + a * (
            0.40370612
            + 0.90148123 * b
            + a * (
                -0.27087943
                + 0.6122399 * b
                + a * (0.00299215 - 0.45399568 * b - 0.14661872 * a)
            )
        )
    )
    c_mid = 0.9 * k * math.sqrt(math.sqrt(1 / (1 / (L * mid_s) ** 4 + 1 / ((1 - L) * mid_t) ** 4)))
    c0 = math.sqrt(1 / (1 / (L * 0.4) ** 2 + 1 / ((1 - L) * 0.8) ** 2))
    return (c0, c_mid, c_max)


def okhsl_to_rgb(hue: float, saturation: float, lightness: float) -> Tuple[int, int, int]:
    L = _okhsl_to_oklab_lightness(lightness)
    lab = (L, 0.0, 0.0)
    if L > 0 and L < 1 and saturation > 0:
        angle = (2 * math.pi * (((hue % 360) + 360) % 360)) / 360
        a = math.cos(angle)
        b = math.sin(angle)
        c0, c_mid, c_max = _chroma_stops(L, a, b)
        if saturation < 0.8:
            t = 1.25 * saturation
            k1 = 0.8 * c0
            chroma = (t * k1) / (1 - (1 - k1 / c_mid) * t)
        else:
            t = 5 * (saturation - 0.8)
            k1 = (0.2 * c_mid**2 * 1.25**2) / c0
            chroma = c_mid + (t * k1) / (1 - (1 - k1 / (c_max - c_mid)) * t)
        lab = (L, chroma * a, chroma * b)
    return _linear_srgb_to_rgb(_oklab_to_linear_srgb(lab))


_OKHSL_RE = re.compile(r"^okhsl\(\s*([\d.]+)\s+([\d.]+)%\s+([\d.]+)%\s*\)$")
_OKLCH_RE = re.compile(r"^oklch\(\s*([\d.]+)%\s+([\d.]+)\s+([\d.]+)\s*\)$")


def parse_color(value: str):
    """Parse a theme color: okhsl(), oklch(), #rrggbb, or a CSS-ish name. Returns (r,g,b) or None."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    m = _OKHSL_RE.match(value)
    if m:
        h, s, l = float(m.group(1)), float(m.group(2)) / 100, float(m.group(3)) / 100
        return okhsl_to_rgb(h, s, l)
    m = _OKLCH_RE.match(value)
    if m:
        # oklch(L% C H) -> approximate via okhsl is not exact; use oklch directly.
        L = float(m.group(1)) / 100
        C = float(m.group(2))
        H = float(m.group(3))
        angle = math.radians(H)
        a = C * math.cos(angle)
        b = C * math.sin(angle)
        return _linear_srgb_to_rgb(_oklab_to_linear_srgb((L, a, b)))
    if value.startswith("#") and len(value) == 7:
        return (int(value[1:3], 16), int(value[3:5], 16), int(value[5:7], 16))
    return None