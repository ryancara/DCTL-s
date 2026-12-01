# Tint by Luminance for DaVinci Resolve

A standalone DCTL port of Alberto Griggio’s ART Tint by Luminance. It takes the
colour space of the node input and returns RGB in that same space.

## Install and use

1. In Resolve Studio, open **Project Settings → Color Management → Lookup Tables → Open LUT Folder**.
2. Copy `TintByLuminance.dctl` there and click **Update Lists**. Restart Resolve if the file does not appear.
3. On the Color page, add the **DCTL** effect to a node and select **TintByLuminance**.
4. Set **Colour Space** to the gamut and transfer function at that node. In a colour-managed project, use the working space at the node. In a manually managed project, place the node between any required input and output transforms.

| Colour Space | Reference white |
| --- | --- |
| DaVinci Wide Gamut / Intermediate (default) | D65 |
| DaVinci Wide Gamut / Linear | D65 |
| Rec.2020 / Linear | D65 |
| ACES AP1 / ACEScct | D60 |
| ACES AP1 / Linear | D60 |
| ProPhoto RGB / Linear | D50 |
| Rec.709 / Linear | D65 |

Each tonal band exposes **Hue** (0–360°, step 0.1°) followed by **Strength**
(0–1, step 0.01). All ten sliders default to zero. Hue follows ART’s opponent
axes. At 0° a positive-luminance pixel receives a positive red change, and at
90° it receives a negative blue change, with green adjusted to preserve ART
luminance. Negative luminance reverses the signed adjustment. **Pivot** ranges
from −4 to +4 stops in 0.05-stop steps and defaults to zero. Positive pivot raises
the luminance used to look up weights and shifts the bands toward darker input
values. Pivot leaves the luminance used for the chromatic adjustment unscaled.

## Processing domain

ART’s `@ART-colorspace: "rec2020"` selects its linear `Rec2020` working profile.
The ART host normalizes RGB from its internal 65535 scale before calling the CTL.
ART’s Rec.2020 colourimetry is stored as a D50-adapted XYZ matrix. Its luminance
row is `(0.2790177, 0.6753402, 0.0456377)`. The CTL’s custom linear `Luv`
coordinates are `(L, L − B, R − L)`, where `L` is that weighted dot product.
The inverse reconstructs red and blue, then solves for green at the original
`L`. The DCTL uses those exact coefficients for the creative transform.

The weight lookup uses `clamp(log2(clamp(Y, 1e-5, 32)), -14, 4)` after scaling
the input by `2^pivot` for that lookup. The variance-2 Gaussians have these
centres, in log₂ luminance units.

| Band | Centres |
| --- | --- |
| Blacks | −16, −14, −12, −10, −8 |
| Shadows | −6 |
| Midtones | −4 |
| Highlights | −2 |
| Whites | 0, 2, 4, 6 |

The twelve terms retain the CTL’s fixed denominator, the sum of those
Gaussians at zero stops. Hue and strength map to
`1.5 × strength × (sin(hue), cos(hue))` in the `(u, v)` plane. The weighted
chromatic change is multiplied by the original, signed `L`. RGB remains
unclipped, and the transform applies no rendering or gamut mapping.

### Colour-space conversions

Inputs with a transfer function are decoded to linear light. Precomputed
matrices convert the selected linear RGB coordinates to linear Rec.2020, and
the corresponding inverse matrices return the result. The matrices are
composed in double precision through XYZ at D65. Bradford adaptation maps
the AP1 D60 and ProPhoto D50 whites to D65 by scaling the cone responses, so
neutral RGB maps to neutral RGB across whites. D65 spaces share the same white.
The Rec.2020 mode bypasses both matrices.

These outer conversions use the published working-space colourimetry. ART’s
host uses its own rounded D50 ICC matrices when converting from other working
profiles. The exact ART luminance row remains part of the creative transform.
For ACEScct the float logarithmic branch extends above the half-float storage
limit of 65,504 linear units, following the ACES encoding documentation.
Both log modes retain the linear toe for negative values.

### Exact identity

When all five strengths are zero, the DCTL returns the input RGB directly, in
any selected space and at any hue or pivot setting. Raw CTL still evaluates
its forward and inverse opponent transforms, which can leave a small
rounding residual.

## Numerical validation

Run the standalone validator with Python 3.10+, NumPy and a C++17 compiler
(`CXX` may override the compiler). Run both commands below from the
`TintByLuminance/` directory. A CPU shim compiles the DCTL body with
float32 vectors and scalar math. An independent float64 reference folds the
Gaussian bands and solves the luminance-conserving RGB delta algebraically.
Colour conversion is checked independently by deriving the RGB-to-XYZ matrices
from published primaries and applying the Bradford transform explicitly.

```sh
python3 validate.py
```

For direct comparison with the unmodified `tinteq.ctl` and `_artlib.ctl`, use
a Linux install prefix containing static, PIC builds of AMPAS CTL at
`1ba51f921d3949b8de3001bfda2fa02feff70580`, OpenEXR 3.2.12 and Imath
3.1.12. Build each in that prefix with `BUILD_SHARED_LIBS=OFF` and
`CMAKE_POSITION_INDEPENDENT_CODE=ON`. For CTL, point `CMAKE_PREFIX_PATH` at
the prefix and set `CTL_BUILD_TESTS=OFF` and `CTL_BUILD_TOOLS=OFF`. The
validator checks both CTL source hashes before loading `ART_main`.
[AMPAS CTL source](https://github.com/ampas/CTL/tree/1ba51f921d3949b8de3001bfda2fa02feff70580)

```sh
git clone https://github.com/artraweditor/ART-ctlscripts.git /tmp/ART-ctlscripts
git -C /tmp/ART-ctlscripts checkout 8f4a7850ff5a039820ec8df3a84e99693234f17f
python3 validate.py --ctl-prefix /path/to/ctl-prefix --art-scripts /tmp/ART-ctlscripts
```

Both CPU validation modes passed on Linux with GCC 14.2 and NumPy 2.3.5.
The main chart uses 526 RGB samples and 167 settings, with single and
overlapping bands, opposing hues, 0° through 360°, strengths from 0 to 1,
and pivots from −4 to +4. Samples include neutral exposures from 2⁻²⁴ to
2⁸, saturated and mixed patches, signed values, absolute black and HDR.
Separate conversion tests cover the log toes and neutral values through
131,072. Bit-exact identity passed in every space at default settings and
with nonzero hues and pivot.

Absolute per-channel errors for the linear Rec.2020 creative transform.

| Reference | Maximum | Mean |
| --- | ---: | ---: |
| Original `ART_main`, all settings | 3.052e−5 | 1.152e−9 |
| Original `ART_main`, active settings | 0 | 0 |
| Independent float64 reference, all settings | 1.181e−4 | 3.389e−7 |

The active-settings result comes from the **Rec.2020 / Linear** row’s
**Tint in native encoding vs reference** comparison when the validator runs
in original CTL mode. Both inputs and outputs are linear Rec.2020, so that
comparison exercises the creative transform directly. The full original-CTL
error comes from the intentional identity bypass.
The float64 error includes float32 rounding in the hue, weight and pixel
calculations.

The table below gives **maximum / mean** absolute component errors. Forward
and inverse checks compare each matrix and transfer path with the independent
colourimetry. The two tint columns use active settings and the original CTL
as the creative reference. The common-space check decodes the output and
compares with tinting the same chart directly in linear Rec.2020.

| Mode | To linear Rec.2020 | From linear Rec.2020 | Native round trip | Tint in native encoding | Tint in linear Rec.2020 |
| --- | ---: | ---: | ---: | ---: | ---: |
| DWG / Intermediate | 7.209e−5 / 1.535e−6 | 2.197e−5 / 1.449e−7 | 4.578e−5 / 1.844e−7 | 6.141e−4 / 4.177e−7 | 7.737e−4 / 3.002e−6 |
| DWG / Linear | 1.526e−5 / 2.694e−7 | 1.526e−5 / 1.891e−7 | 3.052e−5 / 2.822e−7 | 9.532e−5 / 4.675e−7 | 1.084e−4 / 5.984e−7 |
| Rec.2020 / Linear | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 |
| AP1 / ACEScct | 1.900e−4 / 3.128e−6 | 7.823e−5 / 2.573e−7 | 6.104e−5 / 2.593e−7 | 1.219e−3 / 7.387e−7 | 9.607e−4 / 4.640e−6 |
| AP1 / Linear | 3.052e−5 / 4.443e−7 | 1.526e−5 / 2.483e−7 | 3.052e−5 / 5.829e−7 | 1.018e−4 / 6.640e−7 | 1.047e−4 / 6.758e−7 |
| ProPhoto / Linear | 3.052e−5 / 3.444e−7 | 1.776e−5 / 2.715e−7 | 3.052e−5 / 5.070e−7 | 8.074e−5 / 6.096e−7 | 9.867e−5 / 6.773e−7 |
| Rec.709 / Linear | 1.659e−5 / 2.059e−7 | 2.506e−5 / 3.800e−7 | 3.052e−5 / 5.229e−7 | 1.221e−4 / 6.546e−7 | 8.381e−5 / 4.915e−7 |

Log decoding magnifies code-value rounding at high exposure, and the linear
toe magnifies a small absolute linear error when an active tint produces a
negative channel. The validator propagates a linear error budget through
the applicable encoding branch and reports the original absolute errors.
The separate transfer-edge tests through 131,072 yielded decode errors of
`0.03125 / 0.005766` for DWG and `0.08203125 / 0.01209` for ACEScct in linear
units. The encode errors were `1.192e−7 / 1.845e−8` for DWG and
`1.192e−7 / 1.703e−8` for ACEScct in code values.

### Resolve and GPU verification

Resolve compilation and GPU execution remain untested. First load the effect
on macOS/Metal and confirm the dropdown and slider order. Use a float HDR
ramp and signed colour patches to compare the node against the reference
with zero strengths, then with opposing tints and both pivot extremes.
Repeat the compilation and image comparison on CUDA and OpenCL where those
backends are available.

## Sources and licence

- The creative port incorporates Alberto Griggio’s 2023 `tinteq.ctl` and the
  relevant luminance, Luv, Gaussian, clamp and logarithm formulas from
  `_artlib.ctl`. Both use GPL-3.0-or-later and are pinned at ART-ctlscripts
  revision `8f4a7850ff5a039820ec8df3a84e99693234f17f`.
  [tinteq.ctl](https://github.com/artraweditor/ART-ctlscripts/blob/8f4a7850ff5a039820ec8df3a84e99693234f17f/tinteq.ctl) · [_artlib.ctl](https://github.com/artraweditor/ART-ctlscripts/blob/8f4a7850ff5a039820ec8df3a84e99693234f17f/_artlib.ctl)
- ART host inspection used revision `d0faa8bdd571284335620a36bdbebc2017e4ef78`.
  [CTL metadata](https://github.com/artraweditor/ART/blob/d0faa8bdd571284335620a36bdbebc2017e4ef78/src/engine/ctl.cc) · [CTL integration](https://github.com/artraweditor/ART/blob/d0faa8bdd571284335620a36bdbebc2017e4ef78/src/engine/clutstore.cc) · [ICC matrices](https://github.com/artraweditor/ART/blob/d0faa8bdd571284335620a36bdbebc2017e4ef78/src/engine/iccmatrices.h)
- DWG and Intermediate use Blackmagic’s published matrix and curve constants,
  cross-checked with Colour revision `136aa0beccd772355d7abbab17655c93b16a6b9f`.
  [Blackmagic technical note](https://documents.blackmagicdesign.com/InformationNotes/DaVinci_Resolve_17_Wide_Gamut_Intermediate.pdf) · [DWG matrix](https://github.com/colour-science/colour/blob/136aa0beccd772355d7abbab17655c93b16a6b9f/colour/models/rgb/datasets/davinci_wide_gamut.py) · [Intermediate curve](https://github.com/colour-science/colour/blob/136aa0beccd772355d7abbab17655c93b16a6b9f/colour/models/rgb/transfer_functions/davinci_intermediate.py)
- AP1 and ACEScct use the Academy’s published matrix and transfer-function
  constants. [ACES-dev v1.3 matrix](https://github.com/ampas/aces-dev/blob/1256fee50ee35548c6eab8eca854ff3349008489/transforms/ctl/README-MATRIX.md#ap1-to-xyz-matrix) · [ACEScct specification](https://github.com/ampas/aces-docs/blob/ef03499b58a349de4d09c4c739742dab4ca61122/docs/encodings/acescct.md)
- Linear Rec.2020, Rec.709 (the sRGB primaries and D65 white), and ProPhoto
  use the W3C CSS Color 4 matrix values. The same reference supplies the D50
  and D65 white points and the Bradford D50-to-D65 transform.
  [W3C conversion reference](https://github.com/w3c/csswg-drafts/blob/5bed33621bd61e5bee7bc963a704d9e942a44358/css-color-4/conversions.js)

The project is GPL-3.0-or-later. See [LICENSE](../LICENSE).
