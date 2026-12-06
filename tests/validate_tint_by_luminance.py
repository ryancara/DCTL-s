#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Run the actual DCTL body as CPU float32 against independent references."""

import argparse
import ctypes as C
import hashlib
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile

import numpy as np


SPACES = (
    ("DWG_INTERMEDIATE", "DaVinci Wide Gamut / Intermediate", "DWG"),
    ("DWG_LINEAR", "DaVinci Wide Gamut / Linear", "DWG"),
    ("REC2020_LINEAR", "Rec.2020 / Linear", "Rec.2020"),
    ("AP1_ACESCCT", "ACES AP1 / ACEScct", "AP1"),
    ("AP1_LINEAR", "ACES AP1 / Linear", "AP1"),
    ("PROPHOTO_LINEAR", "ProPhoto RGB / Linear", "ProPhoto"),
    ("REC709_LINEAR", "Rec.709 / Linear", "Rec.709"),
)
BANDS = ("Blacks", "Shadows", "Midtones", "Highlights", "Whites")
ART_SLIDERS = [
    slider
    for band in BANDS
    for slider in (
        (f"{band.lower()}_hue", f"{band} Hue", 0, 0, 360, 0.1),
        (f"{band.lower()}_strength", f"{band} Strength", 0, 0, 1, 0.01),
    )
] + [("pivot", "Pivot", 0, -4, 4, 0.05)]
SLIDERS = ART_SLIDERS + [
    ("protect_neutrals", "Protect Neutrals", 0, 0, 1, 0.01),
    ("smoothing", "Smoothing", 1, 0.5, 2.5, 0.05),
]
BASELINE = "29faf6d7904624e967ab932fa6acb80d750154e8"
ART_LUMA = np.array([0.2790177, 0.6753402, 0.0456377])
FLOATS = np.ctypeslib.ndpointer(dtype=np.float32, flags="C_CONTIGUOUS")
SOURCE_HASHES = {
    "tinteq.ctl": "1dbe831bf230459c2fc735743b6b427b8df76e93e42d5b4cef47a77af9767ea0",
    "_artlib.ctl": "ceced1609cbde702a4bf5b9b9efa44fd5e6eaa98df65a707eafaddc9a719c2b5",
}

# The shim supplies Resolve vectors, math intrinsics and UI uniforms. The
# transform and its helpers are compiled directly from the DCTL source.
DCTL_SHIM = r"""
#include <cmath>
#define __DEVICE__
#define DEFINE_UI_PARAMS(name, label, type, initial, lo, hi, step) float name = initial;
struct float2 { float x, y; };
struct float3 { float x, y, z; };
static float2 make_float2(float x, float y) { return {x, y}; }
static float3 make_float3(float x, float y, float z) { return {x, y, z}; }
#define _log2f std::log2
#define _logf std::log
#define _exp2f std::exp2
#define _expf std::exp
#define _powf std::pow
#define _sinf std::sin
#define _cosf std::cos
#define _fminf std::fmin
#define _fmaxf std::fmax
"""

DCTL_WRAPPER = r"""
extern "C" void evaluate(int operation, int space, int count, const float* rgb,
                         const float* params, float* out)
{
    working_space = space;
    CONTROL_ASSIGNMENTS
    for (int i = 0; i < count; ++i) {
        const float* p = rgb + 3 * i;
        float3 x = make_float3(p[0], p[1], p[2]);
        float3 y;
        switch (operation) {
        case 1: y = to_rec2020(x, space); break;
        case 2: y = from_rec2020(x, space); break;
        default: y = transform(count, 1, i, 0, x.x, x.y, x.z); break;
        }
        out[3*i] = y.x;
        out[3*i+1] = y.y;
        out[3*i+2] = y.z;
    }
}
"""

CTL_WRAPPER = r"""
#include <algorithm>
#include <cstdio>
#include <exception>
#include <CtlFunctionCall.h>
#include <CtlSimdInterpreter.h>

static Ctl::SimdInterpreter interpreter;
static Ctl::FunctionCallPtr art_main;

extern "C" int load_ctl(const char* directory)
{
    try {
        interpreter.setUserModulePath({directory}, true);
        interpreter.loadModule("tinteq");
        art_main = interpreter.newFunctionCall("ART_main");
        return 0;
    } catch (const std::exception& e) {
        std::fprintf(stderr, "%s\n", e.what());
        return 1;
    }
}

extern "C" int evaluate_ctl(int count, const float* rgb, const float* params, float* out)
{
    try {
        for (int i = 0; i < 11; ++i)
            *reinterpret_cast<float*>(art_main->inputArg(i + 3)->data()) = params[i];

        const int capacity = static_cast<int>(interpreter.maxSamples());
        for (int start = 0; start < count; start += capacity) {
            const int n = std::min(capacity, count - start);
            for (int channel = 0; channel < 3; ++channel) {
                auto input = reinterpret_cast<float*>(art_main->inputArg(channel)->data());
                for (int i = 0; i < n; ++i)
                    input[i] = rgb[3 * (start + i) + channel];
            }
            art_main->callFunction(n);
            for (int channel = 0; channel < 3; ++channel) {
                auto output = reinterpret_cast<const float*>(art_main->outputArg(channel)->data());
                for (int i = 0; i < n; ++i)
                    out[3 * (start + i) + channel] = output[i];
            }
        }
        return 0;
    } catch (const std::exception& e) {
        std::fprintf(stderr, "%s\n", e.what());
        return 1;
    }
}
"""


def build_library(folder, name, source, *flags):
    cpp = folder / f"{name}.cpp"
    lib = folder / f"{name}.so"
    cpp.write_text(source, encoding="utf-8")
    compiler = shlex.split(os.environ.get("CXX", "c++"))
    subprocess.run(
        [*compiler, "-std=c++17", "-O2", "-ffp-contract=off", "-fPIC", "-shared",
         str(cpp), "-o", str(lib), *flags],
        check=True,
    )
    return C.CDLL(str(lib))


def dctl_runner(folder, name, source, expected_sliders):
    combo = re.search(
        r"^DEFINE_UI_PARAMS\(working_space, Colour Space, DCTLUI_COMBO_BOX, 0, "
        r"\{([^}]+)\}, \{([^}]+)\}\)$",
        source, re.M,
    )
    if combo is None:
        raise ValueError("Missing or malformed colour-space dropdown")
    assert [item.strip() for item in combo[1].split(",")] == [item[0] for item in SPACES]
    assert [item.strip() for item in combo[2].split(",")] == [item[1] for item in SPACES]
    assert re.search(r"^DEFINE_UI_PARAMS", source, re.M).start() == combo.start()
    sliders = re.findall(
        r"^DEFINE_UI_PARAMS\((\w+), ([^,]+), DCTLUI_SLIDER_FLOAT, (.+)\)$", source, re.M
    )
    assert [(param, label, *map(float, values.split(","))) for param, label, values in sliders] == expected_sliders
    source = source[:combo.start()] + f"enum {{ {combo[1]} }}; int working_space = 0;" + source[combo.end():]
    controls = "\n    ".join(f"{slider[0]} = params[{i}];" for i, slider in enumerate(expected_sliders))
    library = build_library(
        folder, name, DCTL_SHIM + source + DCTL_WRAPPER.replace("CONTROL_ASSIGNMENTS", controls)
    )
    evaluate = library.evaluate
    evaluate.argtypes = (C.c_int, C.c_int, C.c_int, FLOATS, FLOATS, FLOATS)
    evaluate.restype = None

    def run(rgb, params, space, operation=0, *, protection=0.0, smoothing=1.0):
        rgb = np.ascontiguousarray(rgb, dtype=np.float32)
        out = np.empty_like(rgb)
        values = np.array([*params, protection, smoothing], dtype=np.float32)
        evaluate(operation, space, len(rgb), rgb, values, out)
        return out

    return run


def ctl_runner(folder, prefix, scripts):
    for filename, digest in SOURCE_HASHES.items():
        path = scripts / filename
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(f"Unexpected upstream revision for {path}")
    # Match the Linux static CTL / OpenEXR 3.2 / Imath 3.1 build described in the README.
    library = build_library(
        folder, "original_ctl", CTL_WRAPPER,
        f"-I{prefix / 'include/CTL'}", f"-I{prefix / 'include/OpenEXR'}",
        f"-I{prefix / 'include/Imath'}", f"-L{prefix / 'lib'}",
        "-lIlmCtlSimd", "-lIlmCtlMath", "-lIlmCtl", "-lIex-3_2", "-lImath-3_1", "-pthread",
    )
    library.load_ctl.argtypes = (C.c_char_p,)
    library.load_ctl.restype = C.c_int
    if library.load_ctl(os.fsencode(scripts)):
        raise RuntimeError("Could not load the original tinteq.ctl")
    evaluate = library.evaluate_ctl
    evaluate.argtypes = (C.c_int, FLOATS, FLOATS, FLOATS)
    evaluate.restype = C.c_int

    def run(rgb, params):
        rgb = np.ascontiguousarray(rgb, dtype=np.float32)
        out = np.empty_like(rgb)
        if evaluate(len(rgb), rgb, params, out):
            raise RuntimeError("Original ART_main failed")
        return out

    return run


def tint_reference(rgb, params, *, protection=0.0, smoothing=1.0):
    """Independent double-precision model derived from tinteq and _artlib.

    Solve for the RGB delta directly from conservation of ART luminance.
    This avoids reproducing the forward and inverse Luv code paths.
    """
    rgb = rgb.astype(np.float64)
    y = rgb @ ART_LUMA
    stops = np.clip(np.log2(np.clip(y * 2.0 ** float(params[-1]), 1e-5, 32)), -14, 4)
    centers = np.arange(-16, 8, 2)
    distance_squared = (stops[:, None] - centers) ** 2
    weights = np.exp(-0.25 * distance_squared)
    if smoothing != 1.0:
        adjusted = np.exp(-distance_squared / (4 * smoothing**2))
        weights = adjusted / adjusted.sum(axis=1, keepdims=True) * weights.sum(axis=1, keepdims=True)
    # Fold the Gaussian weights by band and apply the fixed zero-stop sum.
    bands = np.column_stack((weights[:, :5].sum(1), weights[:, 5:8], weights[:, 8:].sum(1)))
    bands /= np.exp(-0.25 * centers**2).sum()
    hue, strength = params[:-1].astype(np.float64).reshape(5, 2).T
    angle = np.deg2rad(hue)
    red_delta = y * (bands @ (1.5 * strength * np.cos(angle)))
    blue_delta = -y * (bands @ (1.5 * strength * np.sin(angle)))
    green_delta = -(ART_LUMA[0] * red_delta + ART_LUMA[2] * blue_delta) / ART_LUMA[1]
    delta = np.column_stack((red_delta, green_delta, blue_delta))
    if protection != 0.0:
        magnitude = np.max(np.abs(rgb), axis=1)
        chroma = np.divide(np.ptp(rgb, axis=1), magnitude, out=np.zeros_like(magnitude), where=magnitude != 0)
        t = np.minimum(chroma / 0.2, 1.0)
        delta *= ((1 - protection) + protection * (3 * t**2 - 2 * t**3))[:, None]
    return rgb + delta


D65 = (0.3127, 0.3290)
CHROMATICITIES = {
    "DWG": ([(0.8000, 0.3130), (0.1682, 0.9877), (0.0790, -0.1155)], D65),
    "Rec.2020": ([(0.708, 0.292), (0.170, 0.797), (0.131, 0.046)], D65),
    "AP1": ([(0.713, 0.293), (0.165, 0.830), (0.128, 0.044)], (0.32168, 0.33767)),
    "ProPhoto": ([(0.734699, 0.265301), (0.159597, 0.840403), (0.036598, 0.000105)], (0.3457, 0.3585)),
    "Rec.709": ([(0.640, 0.330), (0.300, 0.600), (0.150, 0.060)], D65),
}
BRADFORD = np.array([[0.8951, 0.2664, -0.1614],
                     [-0.7502, 1.7135, 0.0367],
                     [0.0389, -0.0685, 1.0296]])


def xyz_from_xy(x, y):
    return np.array([x / y, 1, (1 - x - y) / y])


def rgb_to_xyz(gamut):
    primaries, white = CHROMATICITIES[gamut]
    p = np.column_stack([xyz_from_xy(*xy) for xy in primaries])
    return p * np.linalg.solve(p, xyz_from_xy(*white))


def convert_linear(rgb, source, target):
    """Independent matrix reference via published xy primaries and XYZ."""
    if source == target:
        return rgb.astype(np.float64)
    xyz = rgb @ rgb_to_xyz(source).T
    source_white = CHROMATICITIES[source][1]
    target_white = CHROMATICITIES[target][1]
    if source_white != target_white:
        ratios = (BRADFORD @ xyz_from_xy(*target_white)) / (BRADFORD @ xyz_from_xy(*source_white))
        xyz = np.linalg.solve(BRADFORD, (xyz @ BRADFORD.T * ratios).T).T
    return np.linalg.solve(rgb_to_xyz(target), xyz.T).T


def transfer(rgb, space, encode):
    """Reference transfer curves evaluated only on their selected branches."""
    result = np.array(rgb, dtype=np.float64)
    match SPACES[space][0], encode:
        case "DWG_INTERMEDIATE", True:
            log = result > 0.00262409
            result[~log] *= 10.44426855
            result[log] = 0.07329248 * np.log2(128 * (result[log] + 0.0075))
        case "DWG_INTERMEDIATE", False:
            log = result > 0.02740668
            result[~log] /= 10.44426855
            result[log] = np.exp2(result[log] / 0.07329248) / 128 - 0.0075
        case "AP1_ACESCCT", True:
            log = result > 1 / 128
            result[~log] = 0.0729055341958355 + 10.5402377416545 * result[~log]
            result[log] = (np.log2(result[log]) + 9.72) / 17.52
        case "AP1_ACESCCT", False:
            log = result > 0.155251141552511
            result[~log] = (result[~log] - 0.0729055341958355) / 10.5402377416545
            result[log] = np.exp2(17.52 * result[log]) / 2**9.72
    return result


def to_space(rec2020, space):
    return transfer(convert_linear(rec2020, "Rec.2020", SPACES[space][2]), space, True)


def to_rec2020(rgb, space):
    return convert_linear(transfer(rgb, space, False), SPACES[space][2], "Rec.2020")


def pixels():
    rng = np.random.default_rng(20231201)
    ramp = np.exp2(np.linspace(-24, 8, 257))
    patches = [
        [0, 0, 0], [-0.0, 0, -0.0], [1e-12, -1e-12, 2e-12],
        [1, 0, 0], [0, 1, 0], [0, 0, 1], [0.8, 0.24, 0.14],
        [-0.5, -0.25, -0.1], [-2.0, 0.2, 0.3], [0.3, 0.01, -0.8],
        [256, 48, -16], [0, -32, 192], [-64, 32, 96],
    ]
    signed = rng.uniform(-0.6, 1.4, size=(256, 3)) * np.exp2(rng.uniform(-20, 8, size=(256, 1)))
    return np.vstack((np.repeat(ramp[:, None], 3, 1), patches, signed)).astype(np.float32)


def settings():
    result = [np.zeros(11, dtype=np.float32)]
    # Isolated bands at all tested strengths, including the two hue endpoints.
    for band in range(5):
        for hue in (0, 45, 90, 135, 180, 225, 270, 315, 359.9, 360):
            for strength in (0.01, 0.5, 1):
                p = np.zeros(11, dtype=np.float32)
                p[2*band:2*band+2] = hue, strength
                result.append(p)
    # Overlapping, complementary and opposing hues, including extreme pivots.
    for pivot in (-4, -3, -1.25, 0, 0.05, 1.25, 3, 4):
        result.append(np.array([0, 1, 180, 1, 90, 0.5, 270, 0.5, 360, 0.25, pivot], dtype=np.float32))
        result.append(np.array([45, 0.02, 225, 0.5, 315, 1, 135, 0.75, 21, 1, pivot], dtype=np.float32))
    return result


class Errors:
    def __init__(self):
        self.maximum = self.total = self.count = 0

    def check(self, name, actual, expected, scale, relative, absolute):
        self.check_limit(name, actual, expected, absolute + relative * scale)

    def check_limit(self, name, actual, expected, limit):
        error = np.abs(actual.astype(np.float64) - expected)
        if not np.all(error <= limit):
            ratio = error / limit
            index = np.unravel_index(np.argmax(ratio), error.shape)
            expected_value = np.broadcast_to(expected, error.shape)[index]
            raise AssertionError(
                f"{name} at {index}: actual {actual[index]}, expected {expected_value}, "
                f"absolute error {error[index]}, limit {np.broadcast_to(limit, error.shape)[index]}"
            )
        self.maximum = max(self.maximum, error.max())
        self.total += error.sum()
        self.count += error.size

    def report(self, label):
        print(f"{label:42s} max {self.maximum:.8g}  mean {self.total/self.count:.8g}  n={self.count}")


def scale(rgb):
    # Use vector scale because matrices and opposing tints can cancel channels.
    return np.max(np.abs(rgb), axis=1, keepdims=True)


def validate(run, ctl, v1):
    chart = pixels()
    configs = settings()
    zero = configs[0]
    print(f"{len(chart)} RGB samples x {len(configs)} control settings")
    original = Errors()
    analytical = Errors()
    if ctl:
        baseline = Errors()
        baseline.check("Raw CTL defaults", ctl(chart, zero), chart, scale(chart), 1e-6, 1e-10)
        baseline.report("Raw CTL defaults vs identity")

    reference = ctl or tint_reference
    common_expected = []
    for i, config in enumerate(configs):
        result = run(chart, config, 2)
        analytical.check(f"Analytical settings {i}", result, tint_reference(chart, config),
                         scale(chart), 2e-6, 1e-10)
        expected = reference(chart, config)
        common_expected.append(expected)
        if ctl:
            original.check(f"Original CTL settings {i}", result, expected,
                           scale(chart), 2e-6, 1e-10)
    analytical.report("Linear Rec.2020 vs analytical reference")
    if ctl:
        original.report("Linear Rec.2020 vs original ART_main")

    for space, (_, label, gamut) in enumerate(SPACES):
        # Include exact-identity stress inputs in native code values, including signed zero.
        native = np.ascontiguousarray(to_space(chart, space), dtype=np.float32)
        identity_chart = np.vstack((native, chart))
        inactive = np.array([360, 0, 270, 0, 180, 0, 90, -0.0, 45, 0, 4], dtype=np.float32)
        for config in (zero, inactive):
            for protection in (0.0, 0.4, 1.0):
                for smoothing in (0.5, 1.0, 1.45, 2.5):
                    got = run(identity_chart, config, space, protection=protection, smoothing=smoothing)
                    np.testing.assert_array_equal(got.view(np.uint32), identity_chart.view(np.uint32))
        for config in configs:
            actual = run(native, config, space)
            baseline = v1(native, config, space)
            np.testing.assert_array_equal(actual.view(np.uint32), baseline.view(np.uint32),
                                          err_msg=f"{label} v1.0 defaults, settings {config}")

        forward, inverse, roundtrip, effect, equivalence = (Errors() for _ in range(5))
        rec = to_rec2020(native, space)
        forward.check(label, run(native, zero, space, 1), rec, scale(rec), 6e-6, 1e-9)
        expected_native = to_space(chart, space)
        inverse.check(label, run(chart, zero, space, 2), expected_native, scale(expected_native), 2e-6, 2e-6)
        decoded = run(native, zero, space, 1)
        roundtrip.check(label, run(decoded, zero, space, 2), native, scale(native), 6e-6, 3e-6)

        # Compare the complete DCTL against the independent transforms and also
        # bring the results back to common linear coordinates for comparison.
        native_linear = transfer(native, space, False)
        # The ACEScct toe offsets black. One code ULP at the offset is about
        # 7e-10 in linear light, before forward/inverse conversion and tint.
        black_floor = 3e-9 if space == 3 else 1e-10
        for i, config in enumerate(configs[1:], 1):
            candidate = run(native, config, space)
            tinted = reference(rec, config)
            expected_linear = convert_linear(tinted, "Rec.2020", gamut)
            expected = transfer(expected_linear, space, True)
            # Bound float32 error relative to the linear exposure, then
            # propagate it through the actual toe or log slope per channel.
            linear_budget = black_floor + 6e-6 * np.maximum(scale(native_linear), scale(expected_linear))
            code_budget = np.maximum(
                transfer(expected_linear + linear_budget, space, True) - expected,
                expected - transfer(expected_linear - linear_budget, space, True),
            )
            code_rounding = 2 * np.abs(np.spacing(expected.astype(np.float32)))
            effect.check_limit(f"{label}, settings {i}", candidate, expected,
                               code_budget + code_rounding)
            equivalence.check(f"{label}, settings {i}", to_rec2020(candidate, space),
                              common_expected[i], scale(chart), 1.5e-5, black_floor)

        print(f"\n{label} (bit-exact v1.0 defaults and zero-strength identity passed)")
        forward.report("  To Rec.2020 vs independent reference")
        inverse.report("  From Rec.2020 vs independent reference")
        roundtrip.report("  Native round trip")
        effect.report("  Tint in native encoding vs reference")
        equivalence.report("  Tint in common linear Rec.2020")

    print()
    for space, cut in ((0, 0.00262409), (3, 0.0078125)):
        decode_edges, encode_edges = Errors(), Errors()
        toe = np.float32(cut)
        linear = np.array([-1, 0, np.nextafter(toe, np.float32(0)), toe,
                           np.nextafter(toe, np.float32(1)), 65504, 131072], dtype=np.float32)
        gray = np.repeat(linear[:, None], 3, axis=1)
        encoded = np.ascontiguousarray(transfer(gray, space, True), dtype=np.float32)
        decoded = run(encoded, zero, space, 1)
        decode_edges.check("Transfer toe and extended HDR", decoded, gray, scale(gray), 6e-6, 1e-9)
        encode_edges.check("Transfer toe and extended HDR re-encode", run(gray, zero, space, 2),
                           encoded, scale(encoded), 2e-6, 2e-8)
        print(f"{SPACES[space][1]} transfer toe and >65,504 HDR")
        decode_edges.report("  Decode (linear units)")
        encode_edges.report("  Encode (code values)")


def validate_protection(run, equal):
    chroma = np.linspace(0, 0.4, 161)
    patch = np.column_stack((np.ones_like(chroma), 1 - chroma, 1 - chroma / 2))
    exposures = np.exp2([-20.0, -10.0, 0.0, 8.0])
    patch = (exposures[:, None, None] * patch).reshape(-1, 3)
    patch = np.vstack((patch, -patch)).astype(np.float32)
    delta = tint_reference(patch, equal) - patch
    delta_squared = np.sum(delta**2, axis=1)
    errors, luma = Errors(), Errors()
    masks = []
    for protection in (0.0, 0.25, 0.5, 0.75, 1.0):
        actual = run(patch, equal, 2, protection=protection)
        expected = tint_reference(patch, equal, protection=protection)
        errors.check(f"Neutral threshold at protection {protection}", actual, expected, scale(patch), 2e-6, 1e-10)
        actual_delta = actual.astype(np.float64) - patch
        luma.check("Protected luminance", (actual_delta @ ART_LUMA)[:, None], 0.0, scale(patch), 5e-7, 1e-10)

        # Project the measured adjustment onto the unprotected direction.
        # Positive/negative exposures share one mask despite distinct tonal weights.
        keep = (np.sum(actual_delta * delta, axis=1) / delta_squared).reshape(-1, len(chroma))
        np.testing.assert_allclose(keep, np.broadcast_to(keep[0], keep.shape), rtol=0, atol=2e-6)
        assert np.all(np.diff(keep, axis=1) >= -2e-6), "Mask must rise monotonically with chroma"
        masks.append(keep)
    assert np.all(np.diff(masks, axis=0) <= 2e-6), "Tint must fall monotonically with protection"

    # Above the cutoff, protection leaves vivid signed and HDR pixels alone.
    saturated = np.array([[1, 0, 0], [0, 0.8, 0], [-0.6, -0.2, -0.7], [64, 160, -16]], dtype=np.float32)
    np.testing.assert_array_equal(run(saturated, equal, 2, protection=1).view(np.uint32),
                                  run(saturated, equal, 2).view(np.uint32))
    errors.report("Protection chroma, exposure and hue (RGB)")
    luma.report("Protection luminance residual")


def validate_smoothing(run, tonal_settings, equal):
    # Step through both clamp boundaries and every band at 0.01 stop.
    patch = np.array([1.0, 0.6, 0.25])
    sweep = np.exp2(np.linspace(-17, 7, 2401))[:, None] * (patch / (patch @ ART_LUMA))
    sweep = sweep.astype(np.float32)
    errors, response, steps, luma = (Errors() for _ in range(4))
    for config in tonal_settings:
        for pivot in (-4.0, 0.0, 4.0):
            params = config.copy()
            params[-1] = pivot
            for smoothing in (0.5, 0.75, 1.0, 1.45, 2.0, 2.5):
                actual = run(sweep, params, 2, smoothing=smoothing)
                expected = tint_reference(sweep, params, smoothing=smoothing)
                errors.check(f"Smoothing {smoothing}, pivot {pivot}", actual, expected, scale(sweep), 3e-6, 1e-10)
                relative_error = (actual - expected) / scale(sweep)
                steps.check("Adjacent normalized tint steps", np.diff(relative_error, axis=0),
                            0.0, 1.0, 5e-6, 0.0)
                residual = (actual.astype(np.float64) - sweep) @ ART_LUMA
                luma.check("Smoothing luminance", residual[:, None], 0.0, scale(sweep), 5e-7, 1e-10)
                if config is equal:
                    # Equal bands make the combined Gaussian response observable
                    # in the RGB delta, independent of how weights are shared.
                    original = tint_reference(sweep, params)
                    response.check("Equal bands retain combined weight", actual, original,
                                   scale(sweep), 3e-6, 1e-10)
    errors.report("Smoothing sweep vs reference (linear RGB)")
    response.report("Equal bands vs original response (RGB)")
    steps.report("Adjacent steps in scale-normalized error")
    luma.report("Smoothing luminance residual")


def validate_extensions(run):
    isolated = np.zeros((5, 11), dtype=np.float32)
    for band in range(5):
        isolated[band, 2*band:2*band+2] = 45.0 + 45.0 * band, 0.8
    opposite = np.array([90, 0.5, 0, 1, 180, 1, 270, 0.7, 90, 0.75, 0], dtype=np.float32)
    equal = np.array([27, 0.65] * 5 + [0], dtype=np.float32)
    tonal_settings = [*isolated, opposite, equal]
    print("\nExtension checks")
    validate_protection(run, equal)
    validate_smoothing(run, tonal_settings, equal)

    chart = pixels()
    neutrals = np.vstack((chart[:259], -chart[:257]))
    # Exercise partial protection on near-neutral values as well as the
    # saturated, signed, black and HDR samples of the original chart.
    extended = np.vstack((chart, chart[:257] * [1, 0.9, 0.95]))
    for space, (_, label, _) in enumerate(SPACES):
        errors = Errors()
        native_neutrals = to_space(neutrals, space).astype(np.float32)
        for smoothing in (0.5, 1.0, 2.5):
            protected = run(native_neutrals, equal, space, protection=1.0, smoothing=smoothing)
            np.testing.assert_array_equal(protected.view(np.uint32), native_neutrals.view(np.uint32),
                                          err_msg=f"{label} full protection on neutrals")

        native = to_space(extended, space).astype(np.float32)
        rec = to_rec2020(native, space)
        black_floor = 3e-9 if space == 3 else 1e-10
        for config in tonal_settings:
            for protection, smoothing in ((0.0, 0.5), (0.0, 2.5), (0.4, 1.0), (1.0, 1.0),
                                          (0.55, 1.45), (1.0, 0.5), (1.0, 2.5)):
                actual = run(native, config, space, protection=protection, smoothing=smoothing)
                expected = tint_reference(rec, config, protection=protection, smoothing=smoothing)
                errors.check(f"{label}, protection {protection}, smoothing {smoothing}",
                             to_rec2020(actual, space), expected, scale(rec), 1.5e-5, black_floor)
        errors.report(f"  {label} (linear Rec.2020 RGB)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ctl-prefix", type=Path, help="prefix for a static AMPAS CTL build")
    parser.add_argument("--art-scripts", type=Path, help="checkout of the pinned ART-ctlscripts revision")
    args = parser.parse_args()
    if bool(args.ctl_prefix) != bool(args.art_scripts):
        parser.error("--ctl-prefix and --art-scripts must be supplied together")
    repo = Path(__file__).resolve().parents[1]
    baseline = subprocess.run(
        ["git", "show", f"{BASELINE}:TintByLuminance.dctl"], cwd=repo, capture_output=True, text=True,
    )
    if baseline.returncode:
        parser.error(f"v1.0 source unavailable. Fetch baseline commit {BASELINE} in this Git checkout.")
    with tempfile.TemporaryDirectory(prefix="validate-tint-") as directory:
        folder = Path(directory)
        ctl = ctl_runner(folder, args.ctl_prefix.resolve(), args.art_scripts.resolve()) if args.ctl_prefix else None
        print("CPU float32 DCTL shim. Reference:", "original AMPAS CTL + analytical model" if ctl else "analytical model")
        source = (repo / "TintByLuminance.dctl").read_text(encoding="utf-8")
        run = dctl_runner(folder, "dctl_cpu", source, SLIDERS)
        v1 = dctl_runner(folder, "dctl_v1", baseline.stdout, ART_SLIDERS)
        validate(run, ctl, v1)
        validate_extensions(run)


if __name__ == "__main__":
    main()
