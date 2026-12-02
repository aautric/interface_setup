"""
Quality and homogeneity of the illumination, from a Prime recording of beads moved across the
field of view (stage moved during a sequence, both channels).

The illumination pattern of the field is fixed and the beads move across it (no bleaching). The
brightness of a bead depends on the illumination where it is. Each bead is followed from frame to
frame, so the same bead is measured at many positions, and its own brightness drops out:
    flux(bead i, frame t) = b_i x F(x, y)
b_i the brightness of bead i, F the illumination (relative, max 1). Least squares in log, log F a 2D
polynomial, b_i removed exactly by subtracting the mean of each bead (robust: outliers clipped);
also a 2D Gaussian fit of F (centre, widths). Check of the no-bleaching assumption: the mean
residual vs time (not fitted).

Steps:
1. Static background: median of the frames (the beads move, the median is the fluorescence of the
   medium, also proportional to the illumination: a second estimate, independent of the beads).
   Dark level: median of the camera pixels outside the two channels.
2. Each frame, each channel (boxes of the newest channels_geometry): beads = peaks of the frame minus
   the static background; flux in a disk of APERTURE px minus the local background (annulus);
   width (second moments). Isolated beads, away from the edges, not defocused (width).
3. Tracks: frame-to-frame shift of the beads (the most common displacement between the beads of
   two frames: all the beads move together), then mutual nearest beads.
4. Model above, per channel, positions in the frame of the channel (channels_geometry: x right,
   y up, um from the channel centre; both channels see the same sample point at the same (x, y)).
5. Results: uniformity (min / max, CV, area above 90 / 80 / 50 %), position of the maximum,
   Gaussian widths, top vs bottom, beads vs background, residual vs time.

Results are kept apart from the raw data: X_illumination_<YYYY_MM_DD_HHMMSS>.json / .npz / .png /
_trajectories.png in ANALYSIS_ROOT, same sub-path as the recording under ACQUISITION_ROOT (e.g.
D:\\BUMBLEBEE_acquisitions\\2026_12_02_test_size_fov\\test2 -> D:\\BUMBLEBEE_analysis\\2026_12_02_test_size_fov\\test2;
a recording elsewhere: <folder>_analysis next to it). The recording itself is only read.
Only numpy, scipy.ndimage and tifffile (no np.linalg: it crashes setup_env).

Command line: python illumination_beads.py <folder> [index] [frame step]
"""

import json
import os
import sys
from datetime import datetime

import numpy as np
from scipy import ndimage

from bfp_analysis import least_squares, solve
from channels_geometry import CHANNELS, to_local
from saving import ACQUISITION_ROOT
from slm_phase_analysis import colormap, open_stack

ANALYSIS_ROOT = r"D:\BUMBLEBEE_analysis"  # results of the analyses, apart from the raw data

PIXEL_UM = 0.0682         # Prime, um per pixel at the sample (channels_geometry)
APERTURE = 5              # px, radius of the disk summed for the flux of a bead
ANNULUS = (8, 11)         # px, local background ring
ISOLATION = 14            # px, beads closer to another one are left out (rings overlap)
EDGE = ANNULUS[1] + 2     # px, beads closer to the channel edge are left out
THRESHOLD_SIGMAS = 6.0    # detection: above this x the noise
MAX_WIDTH = 1.6           # detections wider than this x the median width are left out (defocus)
LINK_RADIUS = 3.0         # px, same bead in the next frame (after the shift of the channel)
MAX_SHIFT = 80            # px, largest move of the beads between two frames looked for
MIN_VOTES = 3             # beads agreeing on the shift (fewer: no link, new tracks)
MIN_TRACK = 3             # detections of a bead (fewer: no information on the illumination)
GRID = (24, 12)           # bins of the illumination map over a channel (x, y)
MIN_PER_BIN = 5           # detections in a bin to show / use it
TIME_BIN = 25             # frames per bin of the residual vs time (check only)
POLY_DEGREE = 4           # smoothing of log F
BACKGROUND_FRAMES = 100   # frames of the median background
LEVELS = (0.9, 0.8, 0.5)  # area of the channel above these fractions of the maximum
INTERP_STEP = 0.2         # um, grid of the map interpolated from the trajectories
INTERP_SIGMA = 0.4        # um, Gaussian kernel of that interpolation (keeps ~1 um structure)
INTERP_MIN_COVER = 0.5    # covered where the smoothed detection count >= this x one isolated detection


# ---------------------------------------------------------------- loading


def load(folder, index=0):
    """(stack, metadata) of acquisition index."""
    with open(os.path.join(folder, f"{index}.json")) as f:
        metadata = json.load(f)
    return open_stack(os.path.join(folder, f"{index}_0.tiff")), metadata


def newest_geometry():
    import aberrations
    return aberrations.newest_channels_geometry()


def box_of(channel):
    """(col0, col1, row0, row1) of a channel of channels_geometry."""
    return (*channel["cols"], *channel["rows"])


# ---------------------------------------------------------------- 1. background


def static_background(stack, n_frames=BACKGROUND_FRAMES, rows_per_block=100):
    """Median over n_frames frames spread over the recording (float32 image)."""
    frames = np.unique(np.linspace(0, len(stack) - 1, min(n_frames, len(stack))).astype(int))
    out = np.zeros(stack.shape[1:], np.float32)
    for r in range(0, stack.shape[1], rows_per_block):
        out[r:r + rows_per_block] = np.median(np.asarray(stack[frames, r:r + rows_per_block]),
                                              axis=0)
    return out


def dark_level(background, channels, metadata=None, margin=15):
    """Camera offset (ADC_OFFSET of the metadata: the area outside the channels gets stray
    light), else the median of the pixels more than margin px outside both channels."""
    offset = (((metadata or {}).get("camera") or {}).get("advanced") or {}).get("ADC_OFFSET")
    if offset is not None:
        return float(offset)
    outside = np.ones(background.shape, bool)
    for name in CHANNELS:
        c0, c1, r0, r1 = box_of(channels[name])
        outside[max(0, int(r0) - margin):int(r1) + margin + 1,
                max(0, int(c0) - margin):int(c1) + margin + 1] = False
    if outside.sum() < 100:
        return float(np.percentile(background, 1))
    return float(np.median(background[outside]))


# ---------------------------------------------------------------- 2. beads of a frame


_YY, _XX = np.mgrid[-ANNULUS[1]:ANNULUS[1] + 1, -ANNULUS[1]:ANNULUS[1] + 1]
_R = np.hypot(_XX, _YY)
_DISK = _R <= APERTURE
_RING = (_R >= ANNULUS[0]) & (_R <= ANNULUS[1])


def measure(signal, x, y):
    """Flux (aperture minus ring median), centroid x, y, width (px) of a bead near (x, y) of the
    background-subtracted image, or None."""
    h = ANNULUS[1]
    for _ in range(2):  # centroid refined twice
        xi, yi = int(round(x)), int(round(y))
        patch = signal[yi - h:yi + h + 1, xi - h:xi + h + 1]
        if patch.shape != _R.shape:
            return None
        local = patch - np.median(patch[_RING])
        w = np.clip(local, 0, None) * _DISK
        if w.sum() <= 0:
            return None
        x, y = xi + (w * _XX).sum() / w.sum(), yi + (w * _YY).sum() / w.sum()
    flux = float(local[_DISK].sum())
    width = float(np.sqrt(0.5 * (w * ((_XX - (x - xi)) ** 2 + (_YY - (y - yi)) ** 2)).sum()
                          / w.sum()))
    return flux, float(x), float(y), width


def find_beads(frame, background, box):
    """[(x, y, flux, width)] (image px) of the beads of a channel box of one frame."""
    c0, c1, r0, r1 = (int(round(v)) for v in box)
    region = np.asarray(frame[r0:r1, c0:c1], np.float32) - background[r0:r1, c0:c1]
    region -= np.median(region)
    noise = 1.4826 * np.median(np.abs(region))
    smooth = ndimage.gaussian_filter(region, 1.2)
    peaks = (smooth == ndimage.maximum_filter(smooth, size=9)) & \
        (smooth > THRESHOLD_SIGMAS * max(noise, 1e-6) / 3)
    rows, cols = np.nonzero(peaks)
    keep = (rows >= EDGE) & (rows < region.shape[0] - EDGE) & \
        (cols >= EDGE) & (cols < region.shape[1] - EDGE)
    rows, cols = rows[keep], cols[keep]
    if len(rows) == 0:
        return []
    found = []
    for row, col in zip(rows, cols):
        if region[row - 1:row + 2, col - 1:col + 2].mean() < THRESHOLD_SIGMAS * noise / 3:
            continue
        m = measure(region, col, row)
        if m is not None and m[0] > 0:
            found.append((m[1] + c0, m[2] + r0, m[0], m[3]))
    if not found:
        return []
    xy = np.array([(f[0], f[1]) for f in found])
    all_xy = np.stack([cols + c0, rows + r0], axis=1).astype(float)  # all the peaks, faint too
    isolated = []
    for f, p in zip(found, xy):
        d = np.hypot(*(all_xy - p).T)
        if np.sum(d < ISOLATION) <= 1:
            isolated.append(f)
    return isolated


# ---------------------------------------------------------------- 3. tracks


def bead_shift(previous, current, max_shift=MAX_SHIFT, min_votes=MIN_VOTES):
    """(dx, dy) px of the beads from one frame to the next: all the beads move together, so the
    most common displacement between a previous and a current bead (2D histogram, 1 px bins,
    3 x 3 px window), refined by the median of the displacements within 2 px of it. None if fewer
    than min_votes beads agree."""
    if len(previous) < min_votes or len(current) < min_votes:
        return None
    p, c = np.asarray(previous)[:, :2], np.asarray(current)[:, :2]
    d = (c[None, :, :] - p[:, None, :]).reshape(-1, 2)
    d = d[(np.abs(d) <= max_shift).all(axis=1)]
    if len(d) < min_votes:
        return None
    edges = np.arange(-max_shift - 0.5, max_shift + 1.5)
    counts, _, _ = np.histogram2d(d[:, 0], d[:, 1], bins=(edges, edges))
    votes = ndimage.uniform_filter(counts, 3, mode="constant") * 9
    i, j = np.unravel_index(int(np.argmax(votes)), votes.shape)
    guess = np.array([i, j], float) - max_shift
    near = np.hypot(*(d - guess).T) <= 2
    if near.sum() < min_votes:
        return None
    return np.median(d[near], axis=0)


def link(previous, current, shift, radius=LINK_RADIUS):
    """Pairs (i_previous, i_current) of mutual nearest beads within radius after the shift."""
    if not len(previous) or not len(current):
        return []
    p = np.asarray(previous)[:, :2] + shift
    c = np.asarray(current)[:, :2]
    d = np.hypot(p[:, None, 0] - c[None, :, 0], p[:, None, 1] - c[None, :, 1])
    best_c, best_p = d.argmin(axis=1), d.argmin(axis=0)
    return [(i, j) for i, j in enumerate(best_c) if best_p[j] == i and d[i, j] <= radius]


def detect_and_track(stack, background, channels, frames, dark=0.0, progress=None):
    """Detections per channel: dict name -> arrays frame, track, x, y (image px), flux, width,
    and medium (one per frame: median of the channel minus dark, the fluorescence of the medium,
    a monitor of the excitation)."""
    say = progress or (lambda text: None)
    out = {}
    for name in CHANNELS:
        box = box_of(channels[name])
        c0, c1, r0, r1 = (int(round(v)) for v in box)
        rows = {"frame": [], "track": [], "x": [], "y": [], "flux": [], "width": []}
        medium = []
        previous, previous_ids, next_id = [], [], 0
        for n, k in enumerate(frames):
            if n % 100 == 0:
                say(f"{name} channel: frame {k} / {frames[-1]}...")
            frame = stack[k]
            medium.append(float(np.median(frame[r0:r1:4, c0:c1:4])) - dark)
            beads = find_beads(frame, background, box)
            ids = [-1] * len(beads)
            shift = bead_shift(previous, beads)
            if shift is not None:
                for i, j in link(previous, beads, shift):
                    ids[j] = previous_ids[i]
            for j in range(len(beads)):
                if ids[j] < 0:
                    ids[j], next_id = next_id, next_id + 1
            for (x, y, flux, width), t in zip(beads, ids):
                for key, value in zip(rows, (k, t, x, y, flux, width)):
                    rows[key].append(value)
            previous, previous_ids = beads, ids
        out[name] = {key: np.array(value) for key, value in rows.items()}
        out[name]["medium"] = np.array(medium)
    return out


# ---------------------------------------------------------------- 4. model


def poly_columns(x, y, degree):
    return [x ** i * y ** (d - i) for d in range(degree + 1) for i in range(d + 1)]


def gaussian_fit(x, y, log_values, weights):
    """2D Gaussian of exp(log_values) (degree-2 fit of the log): centre (x, y), sigmas of the two
    axes (major first) and the angle of the major axis (deg), or None if not a peak."""
    sw = np.sqrt(weights)
    p, _ = least_squares([c * sw for c in poly_columns(x, y, 2)], log_values * sw)
    # columns: 1, y, x, y^2, xy, x^2
    c, py, px, pyy, pxy, pxx = p
    a = np.array([[2 * pxx, pxy], [pxy, 2 * pyy]])  # Hessian of the log
    try:
        center = solve(a, [-px, -py])
    except ValueError:
        return None
    tr, det = a[0, 0] + a[1, 1], a[0, 0] * a[1, 1] - a[0, 1] ** 2
    if not (tr < 0 and det > 0):
        return None  # not a maximum (flat top or saddle)
    disc = np.sqrt(max(tr * tr / 4 - det, 0))
    l1, l2 = tr / 2 + disc, tr / 2 - disc  # l2 the most negative: narrowest axis
    angle = 0.5 * np.degrees(np.arctan2(2 * a[0, 1], a[0, 0] - a[1, 1]))
    return {"center": [float(center[0]), float(center[1])],
            "sigmas": [float(1 / np.sqrt(-l1)), float(1 / np.sqrt(-l2))],
            "major_axis_angle_deg": float(angle)}


def fit_illumination(det, local_um, half_um, frames, rounds=6):
    """log flux = log b_track + log F(x, y), least squares, log F a polynomial (degree
    POLY_DEGREE); the brightness of each bead (track) removed exactly by subtracting the track
    means (the fit only sees the changes of each bead along its path). Robust: residuals beyond
    3 x the robust spread left out, refitted (rounds).
    Bins of the map: the smooth map times the mean residual of the bin (where the polynomial
    misses something). Check: mean residual per time bin (flat if no bleaching / laser drift).
    Returns dict with the grids and the per-detection residuals."""
    x, y = local_um[:, 0], local_um[:, 1]
    ok = det["flux"] > 0
    tracks, counts = np.unique(det["track"][ok], return_counts=True)
    good_tracks = set(tracks[counts >= MIN_TRACK].tolist())
    ok &= np.array([t in good_tracks for t in det["track"]])
    ok &= (np.abs(x) < half_um[0]) & (np.abs(y) < half_um[1])
    x, y, log_flux = x[ok], y[ok], np.log(det["flux"][ok])
    _, track = np.unique(det["track"][ok], return_inverse=True)
    nx, ny = GRID
    ix = np.clip(((x + half_um[0]) / (2 * half_um[0]) * nx).astype(int), 0, nx - 1)
    iy = np.clip(((y + half_um[1]) / (2 * half_um[1]) * ny).astype(int), 0, ny - 1)
    cell = iy * nx + ix
    first = frames[0]
    tbin = ((det["frame"][ok] - first) // TIME_BIN).astype(int)
    n_t = int(tbin.max()) + 1 if len(tbin) else 1
    n_tr = int(track.max()) + 1 if len(track) else 0
    if n_tr < 2:
        raise ValueError("Not enough beads followed over several frames.")

    def group_mean(index, values, weights, n):
        total = np.bincount(index, values * weights, n)
        count = np.bincount(index, weights, n)
        return np.where(count > 0, total / np.where(count > 0, count, 1), 0.0)

    u, v = x / half_um[0], y / half_um[1]
    columns = poly_columns(u, v, POLY_DEGREE)[1:]  # constant: in the bead brightness
    w = np.ones(len(log_flux))
    for _ in range(rounds):
        within = [c - group_mean(track, c, w, n_tr)[track] for c in columns]
        y_within = log_flux - group_mean(track, log_flux, w, n_tr)[track]
        p, _ = least_squares([c * w for c in within], y_within * w)  # w is 0 or 1
        model = sum(pk * c for pk, c in zip(p, columns))
        b = group_mean(track, log_flux - model, w, n_tr)
        residual = log_flux - b[track] - model
        spread = 1.4826 * np.median(np.abs(residual[w > 0]))
        w = (np.abs(residual) < 3 * spread).astype(float)
    time_check = group_mean(tbin, residual, w, n_t)  # ~0 if no bleaching / laser drift
    p_poly = np.concatenate([[0.0], p])

    def smooth(uu, vv):
        return sum(pk * c for pk, c in zip(p_poly, poly_columns(uu, vv, POLY_DEGREE)))

    # bins: smooth value at the bin centre + mean residual of the detections in the bin
    centers_x = (np.arange(nx) + 0.5) / nx * 2 * half_um[0] - half_um[0]
    centers_y = (np.arange(ny) + 0.5) / ny * 2 * half_um[1] - half_um[1]
    gx, gy = np.meshgrid(centers_x, centers_y)
    n_cell = np.bincount(cell, w, nx * ny)
    log_f = smooth(gx.ravel() / half_um[0], gy.ravel() / half_um[1]) + \
        group_mean(cell, residual, w, nx * ny)
    # how far each bead was followed (the information on F comes from these paths)
    def span(values):
        low, high = np.full(n_tr, np.inf), np.full(n_tr, -np.inf)
        np.minimum.at(low, track, values)
        np.maximum.at(high, track, values)
        return high - low

    return {"x_um": x, "y_um": y, "track": track, "cell": cell, "weight": w,
            "frame": det["frame"][ok], "width": det["width"][ok],
            "log_relative": log_flux - b[track],  # flux / brightness of the bead (log)
            "residual": residual, "log_f": log_f, "n_cell": n_cell,
            "used": n_cell >= MIN_PER_BIN, "grid_x_um": centers_x, "grid_y_um": centers_y,
            "smooth": smooth, "time_check": time_check, "n_tracks": n_tr,
            "n_detections": int(len(log_flux)),
            "track_span_um_median": float(np.median(np.hypot(span(x), span(y)))),
            "track_length_median": float(np.median(np.bincount(track)))}


def gaussian_center_um(log_map, xs, ys):
    """Centre (um) of a 2D Gaussian fitted to a map on a regular grid (um), on the log; None if
    the map is not peaked (flat top, saddle)."""
    gx, gy = np.meshgrid(xs, ys)
    finite = np.isfinite(log_map)
    hx, hy = np.abs(xs).max(), np.abs(ys).max()
    fit = gaussian_fit(gx[finite] / hx, gy[finite] / hy, log_map[finite],
                       np.ones(finite.sum()))
    if fit is None:
        return None
    return [fit["center"][0] * hx, fit["center"][1] * hy]


def uniformity(rel, inside):
    """Statistics of a relative map (max 1) over the pixels of inside."""
    values = rel[inside & np.isfinite(rel)]
    stats = {"min_over_max": float(values.min() / values.max()),
             "cv_percent": float(100 * values.std() / values.mean()),
             "mean_over_max": float(values.mean() / values.max())}
    for level in LEVELS:
        stats[f"area_above_{int(level * 100)}_percent"] = float(np.mean(values >= level * values.max()))
    return stats


# ---------------------------------------------------------------- analysis


def analyse(stack, metadata, geometry, frame_step=1, progress=None):
    say = progress or (lambda text: None)
    channels = geometry["channels"]
    say("Median background...")
    background = static_background(stack)
    dark = dark_level(background, channels, metadata)
    frames = list(range(0, len(stack), frame_step))
    detections = detect_and_track(stack, background, channels, frames, dark, say)
    say("Illumination model...")
    result = {"frames_used": len(frames), "frame_step": frame_step, "dark_level": dark,
              "pixel_um": PIXEL_UM, "channels": {}}
    maps = {}
    # the same sample region for both channels: the smaller half sizes, minus the edge margin
    half_um = [min(channels[n]["size_xy"][i] for n in CHANNELS) / 2 * PIXEL_UM - EDGE * PIXEL_UM
               for i in (0, 1)]
    for name in CHANNELS:
        det = dict(detections[name])
        medium = det.pop("medium")
        if len(det["x"]) == 0:
            raise ValueError(f"No bead found in the {name} channel.")
        median_width = float(np.median(det["width"]))
        sharp = det["width"] <= MAX_WIDTH * median_width
        det = {k: v[sharp] for k, v in det.items()}
        local = to_local(name, np.stack([det["x"], det["y"]], axis=1), channels) * PIXEL_UM
        model = fit_illumination(det, local, half_um, frames)
        # smoothed map on a fine grid, max 1 over the channel
        xs = np.linspace(-half_um[0], half_um[0], 4 * GRID[0])
        ys = np.linspace(-half_um[1], half_um[1], 4 * GRID[1])
        fx, fy = np.meshgrid(xs, ys)
        smooth = np.exp(model["smooth"](fx / half_um[0], fy / half_um[1]))
        top = smooth.max()
        smooth /= top
        raw = np.exp(model["log_f"]).reshape(GRID[1], GRID[0]) / top
        raw[~model["used"].reshape(GRID[1], GRID[0])] = np.nan
        peak = np.unravel_index(int(np.argmax(smooth)), smooth.shape)
        # background map of the same region (image -> local grid), dark subtracted, max 1
        back = background_map(background - dark, name, channels, xs, ys)
        back_rel = back / np.nanmax(ndimage.uniform_filter(np.nan_to_num(back), 5))
        bins = raw[np.isfinite(raw)]
        fitted = np.exp(model["smooth"](*np.meshgrid(model["grid_x_um"] / half_um[0],
                                                     model["grid_y_um"] / half_um[1]))) / top
        fitted_bins = fitted[np.isfinite(raw)]
        log_smooth = np.log(np.clip(smooth, 1e-6, None))
        center = gaussian_center_um(log_smooth, xs, ys)
        gauss = None
        if center is not None:  # Gaussian-like: centre, widths along x and y through the maximum
            gauss = {"center_um": center, "sigma_x_um": sigma_along(log_smooth, xs, ys, 0),
                     "sigma_y_um": sigma_along(log_smooth, xs, ys, 1)}
            gauss["fwhm_x_um"] = 2.3548 * gauss["sigma_x_um"]
            gauss["fwhm_y_um"] = 2.3548 * gauss["sigma_y_um"]
        good = model["weight"] > 0
        result["channels"][name] = {
            "detections": int(len(det["x"])), "detections_used": model["n_detections"],
            "beads_followed": model["n_tracks"], "median_width_px": median_width,
            "track_length_median_frames": model["track_length_median"],
            "track_span_median_um": model["track_span_um_median"],
            "uniformity": uniformity(smooth, np.ones(smooth.shape, bool)),
            "maximum_um": [float(xs[peak[1]]), float(ys[peak[0]])],
            "corners_over_max": [float(smooth[i, j]) for i, j in
                                 ((0, 0), (0, -1), (-1, 0), (-1, -1))],
            "gaussian": gauss,
            "bins_minus_smooth_rms_percent": float(100 * np.sqrt(np.mean(
                (bins / fitted_bins - 1) ** 2))) if len(bins) else None,
            "flux_scatter_percent": float(100 * 1.4826 * np.median(np.abs(model["residual"][good]))),
            "outliers_percent": float(100 * (1 - good.mean())),
            "residual_vs_time_percent": [float(100 * (np.exp(v) - 1))
                                         for v in model["time_check"]],
            "background_uniformity": uniformity(back_rel, np.isfinite(back_rel)),
        }
        maps[name] = {"smooth": smooth, "raw": raw, "background": back_rel, "xs": xs, "ys": ys,
                      "n_cell": model["n_cell"].reshape(GRID[1], GRID[0]),
                      "time_check": model["time_check"], "frame_medium": medium,
                      "frames": np.array(frames),
                      # the detections used by the fit (diagnostics)
                      "det_frame": model["frame"], "det_track": model["track"],
                      "det_width": model["width"], "det_residual": model["residual"],
                      "det_weight": model["weight"],
                      "det_relative": np.exp(model["log_relative"]) / top,
                      "x_um": model["x_um"], "y_um": model["y_um"]}
    # top vs bottom (detection: same sample point), beads vs background
    t, b = maps["top"]["smooth"], maps["bottom"]["smooth"]
    ratio = b / t
    result["bottom_over_top"] = {"min": float(ratio.min() / ratio.mean()),
                                 "max": float(ratio.max() / ratio.mean()),
                                 "rms_percent": float(100 * ratio.std() / ratio.mean())}
    for name in CHANNELS:
        m = maps[name]
        r = m["smooth"] / m["background"]
        r = r[np.isfinite(r)]
        result["channels"][name]["beads_over_background"] = {
            "rms_percent": float(100 * r.std() / r.mean()),
            "min": float(r.min() / r.mean()), "max": float(r.max() / r.mean())}
    result["field_um"] = [2 * half_um[0], 2 * half_um[1]]
    return result, maps


def sigma_along(log_map, xs, ys, axis):
    """Gaussian sigma (um) along x (axis 0) or y (1) through the maximum of a log map: from the
    curvature of a parabola fitted within 0.5 of the maximum (log 0.5)."""
    i, j = np.unravel_index(int(np.argmax(log_map)), log_map.shape)
    line, coords = (log_map[i, :], xs) if axis == 0 else (log_map[:, j], ys)
    near = line >= line.max() + np.log(0.5)
    if near.sum() < 3:
        near = np.ones(len(line), bool)
    p, _ = least_squares([np.ones(near.sum()), coords[near], coords[near] ** 2], line[near])
    return float(1 / np.sqrt(-2 * p[2])) if p[2] < 0 else float("inf")


def background_map(background, name, channels, xs, ys):
    """Background image sampled on the local grid (um) of a channel (mean of 3 x 3 px)."""
    from channels_geometry import to_image
    fx, fy = np.meshgrid(xs, ys)
    xy = to_image(name, np.stack([fx, fy], axis=-1) / PIXEL_UM, channels)
    smooth = ndimage.uniform_filter(background, 3)
    cols, rows = np.round(xy[..., 0]).astype(int), np.round(xy[..., 1]).astype(int)
    inside = (rows >= 0) & (rows < background.shape[0]) & (cols >= 0) & (cols < background.shape[1])
    out = np.full(fx.shape, np.nan)
    out[inside] = smooth[rows[inside], cols[inside]]
    return out


# ---------------------------------------------------------------- figure


def save_figure(result, maps, path):
    from PIL import Image, ImageDraw
    tile_w, tile_h = 420, 230
    width, height = 3 * tile_w, 2 * (tile_h + 60) + 300
    picture = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(picture)
    for row, name in enumerate(CHANNELS):
        m, r = maps[name], result["channels"][name]
        y0 = row * (tile_h + 60)
        panels = [("background (medium fluorescence)", m["background"]),
                  ("beads: bins of the model", m["raw"]),
                  ("beads: smoothed, contours 90 / 80 / 50 %", m["smooth"])]
        for col, (title, image) in enumerate(panels):
            x0 = col * tile_w
            rgb = colormap(np.flipud(image), 0.4, 1.0)  # y up
            tile = Image.fromarray(rgb).resize((tile_w - 20, tile_h - 10), Image.NEAREST)
            picture.paste(tile, (x0 + 10, y0 + 45))
            draw.text((x0 + 10, y0 + 5), f"{name} channel - {title}", fill="black")
            if col == 2:
                u = r["uniformity"]
                draw.text((x0 + 10, y0 + 20),
                          f"min/max {u['min_over_max']:.2f}, CV {u['cv_percent']:.1f} %, area >90 % "
                          f"{100 * u['area_above_90_percent']:.0f} %, >80 % "
                          f"{100 * u['area_above_80_percent']:.0f} %", fill="black")
                contour(draw, np.flipud(image), (x0 + 10, y0 + 45), tile.size)
            elif col == 0:
                u = r["background_uniformity"]
                draw.text((x0 + 10, y0 + 20), f"min/max {u['min_over_max']:.2f}, CV "
                          f"{u['cv_percent']:.1f} %", fill="black")
            else:
                draw.text((x0 + 10, y0 + 20), f"{r['beads_followed']} beads, "
                          f"{r['detections_used']} detections; bins - smooth "
                          f"{r['bins_minus_smooth_rms_percent']:.1f} % rms", fill="black")
    draw.text((10, 2 * (tile_h + 60) - 12), f"colour scale 0.4 (dark) to 1 (yellow); x right, "
              f"y up, field {result['field_um'][0]:.0f} x {result['field_um'][1]:.0f} um",
              fill="black")
    # profiles through the maximum, and the residual vs time (check: no bleaching)
    y0 = 2 * (tile_h + 60) + 10
    colors = {"top": (211, 47, 47), "bottom": (25, 118, 210)}
    for col, axis in enumerate(("x", "y")):
        left, top, w, h = col * tile_w + 50, y0 + 20, tile_w - 80, 220
        draw.rectangle([left, top, left + w, top + h], outline="black")
        draw.text((left, top - 18), f"profile along {axis} through the maximum (solid beads, "
                  f"thin background)", fill="black")
        for name in CHANNELS:
            m = maps[name]
            i, j = np.unravel_index(int(np.argmax(m["smooth"])), m["smooth"].shape)
            coords = m["xs"] if axis == "x" else m["ys"]
            for image, line_width in ((m["smooth"], 3), (m["background"], 1)):
                line = image[i, :] if axis == "x" else image[:, j]
                pts = [(left + (c - coords[0]) / (coords[-1] - coords[0]) * w,
                        top + h - (v - 0.4) / 0.65 * h) for c, v in zip(coords, line)
                       if np.isfinite(v)]
                if len(pts) > 1:
                    draw.line(pts, fill=colors[name], width=line_width)
        for level in (0.5, 0.8, 0.9, 1.0):
            yy = top + h - (level - 0.4) / 0.65 * h
            draw.line([left, yy, left + 4, yy], fill="black")
            draw.text((left - 30, yy - 6), f"{level:.1f}", fill="black")
        draw.text((left, top + h + 4), f"{coords[0]:.0f} um", fill="black")
        draw.text((left + w - 40, top + h + 4), f"{coords[-1]:.0f} um", fill="black")
        draw.text((left + w / 2 - 40, top + h + 4), "top red, bottom blue", fill="black")
    left, top, w, h = 2 * tile_w + 50, y0 + 20, tile_w - 80, 220
    draw.rectangle([left, top, left + w, top + h], outline="black")
    draw.text((left, top - 18), f"bead brightness / model vs time (check, bins of {TIME_BIN} "
              f"frames)", fill="black")
    values = np.concatenate([np.exp(maps[n]["time_check"]) for n in CHANNELS])
    lo, hi = min(values.min(), 0.95), max(values.max(), 1.05)
    for name in CHANNELS:
        g = np.exp(maps[name]["time_check"])
        pts = [(left + k / max(len(g) - 1, 1) * w, top + h - (v - lo) / (hi - lo) * h)
               for k, v in enumerate(g)]
        if len(pts) > 1:
            draw.line(pts, fill=colors[name], width=2)
    for level in (lo, 1.0, hi):
        yy = top + h - (level - lo) / (hi - lo) * h
        draw.text((left - 40, yy - 6), f"{level:.2f}", fill="black")
    draw.text((left + w / 2 - 15, top + h + 4), "frame", fill="black")
    picture.save(path)


def save_trajectories(maps, field_um, path, low=0.3, high=1.1):
    """Trajectories of the beads (one line per bead, consecutive frames joined), coloured by the
    flux of the bead relative to its own brightness, on the scale of the illumination map (1 =
    maximum of the map): the illumination seen along the path, each bead normalised."""
    from PIL import Image, ImageDraw
    scale = 14  # px per um
    margin, gap, bar = 30, 40, 70
    w, h = int(field_um[0] * scale), int(field_um[1] * scale)
    picture = Image.new("RGB", (w + 2 * margin, 2 * (h + gap) + margin + bar), "white")
    draw = ImageDraw.Draw(picture)
    for row, name in enumerate(CHANNELS):
        m = maps[name]
        x0, y0 = margin, margin + row * (h + gap)
        draw.rectangle([x0, y0, x0 + w, y0 + h], fill="black", outline="black")
        draw.text((x0, y0 - 18), f"{name} channel: bead trajectories, colour = flux / brightness "
                  f"of the bead (x right, y up, um from the channel centre)", fill="black")
        x, y, track, frame = m["x_um"], m["y_um"], m["det_track"], m["det_frame"]
        rel = m["det_relative"]
        colors = scale_colors(rel, low, high)

        def to_px(xx, yy):
            return x0 + (xx + field_um[0] / 2) * scale, y0 + (field_um[1] / 2 - yy) * scale

        order = np.lexsort((frame, track))
        for a, b in zip(order[:-1], order[1:]):  # segments between consecutive detections
            if track[a] == track[b] and frame[b] - frame[a] <= 3:
                color = tuple(int(c) for c in (colors[a].astype(int) + colors[b]) // 2)
                draw.line([to_px(x[a], y[a]), to_px(x[b], y[b])], fill=color, width=2)
        for k in order:  # the detections
            px, py = to_px(x[k], y[k])
            draw.ellipse([px - 1.5, py - 1.5, px + 1.5, py + 1.5], fill=tuple(int(c) for c in colors[k]))
    # colour bar
    y0 = margin + 2 * (h + gap) - 10
    values = np.linspace(low, high, w)
    strip = np.repeat(scale_colors(values, low, high)[None], 14, axis=0)
    picture.paste(Image.fromarray(strip), (margin, y0))
    for v in (low, 0.5, 0.8, 1.0, high):
        px = margin + (v - low) / (high - low) * w
        draw.line([px, y0 + 14, px, y0 + 20], fill="black")
        draw.text((px - 10, y0 + 22), f"{v:.1f}", fill="black")
    picture.save(path)


def interpolated_map(x, y, values, field_um, step=INTERP_STEP, sigma=INTERP_SIGMA):
    """Map of the illumination interpolated from the detections along the trajectories (no model):
    Gaussian-weighted mean (sigma um) of the values at (x, y) (um, channel frame) on a grid of step um.
    Returns (map, coverage, xs, ys); map NaN where no detection lies within ~2 sigma (coverage =
    smoothed number of detections per grid cell)."""
    nx, ny = int(round(field_um[0] / step)), int(round(field_um[1] / step))
    edges_x = np.linspace(-field_um[0] / 2, field_um[0] / 2, nx + 1)
    edges_y = np.linspace(-field_um[1] / 2, field_um[1] / 2, ny + 1)
    values = np.asarray(values, float)
    ok = np.isfinite(values)
    total, _, _ = np.histogram2d(y[ok], x[ok], bins=(edges_y, edges_x), weights=values[ok])
    count, _, _ = np.histogram2d(y[ok], x[ok], bins=(edges_y, edges_x))
    s = sigma / step
    total, count = ndimage.gaussian_filter(total, s), ndimage.gaussian_filter(count, s)
    peak = 1 / (2 * np.pi * s * s)  # smoothed count of one isolated detection at its centre
    covered = count >= INTERP_MIN_COVER * peak
    image = np.where(covered, total / np.where(count > 0, count, 1), np.nan)
    return image, count, (edges_x[:-1] + edges_x[1:]) / 2, (edges_y[:-1] + edges_y[1:]) / 2


def save_interpolated(maps, field_um, path, low=0.3, high=1.1):
    """THE main figure: per channel, the illumination interpolated from the bead trajectories
    (interpolated_map of flux / brightness of the bead), gray scale, black = no bead passed."""
    from PIL import Image, ImageDraw
    scale = 14
    margin, gap, bar = 30, 60, 70
    w, h = int(field_um[0] * scale), int(field_um[1] * scale)
    picture = Image.new("RGB", (w + 2 * margin, 2 * (h + gap) + margin + bar), "white")
    draw = ImageDraw.Draw(picture)
    for row, name in enumerate(CHANNELS):
        m = maps[name]
        image = m["interpolated"]
        x0, y0 = margin, margin + row * (h + gap)
        tile = Image.fromarray(scale_colors(np.flipud(image), low, high)).resize((w, h), Image.BILINEAR)
        picture.paste(tile, (x0, y0))
        u = m["interpolated_stats"]
        draw.text((x0, y0 - 34), f"{name} channel: illumination interpolated from the bead trajectories "
                  f"(flux / brightness of the bead, Gaussian {INTERP_SIGMA} um), x right, y up", fill="black")
        draw.text((x0, y0 - 18), f"covered {100 * u['covered_fraction']:.0f} % of the field; relative to "
                  f"the 99th percentile: min {u['min_over_max']:.2f}, CV {u['cv_percent']:.1f} %, "
                  f"area > 90 / 80 / 50 %: {100 * u['area_above_90_percent']:.0f} / "
                  f"{100 * u['area_above_80_percent']:.0f} / {100 * u['area_above_50_percent']:.0f} %",
                  fill="black")
    y0 = margin + 2 * (h + gap) - 30
    values = np.linspace(low, high, w)
    picture.paste(Image.fromarray(np.repeat(scale_colors(values, low, high)[None], 14, axis=0)), (margin, y0))
    for v in (low, 0.5, 0.8, 1.0, high):
        px = margin + (v - low) / (high - low) * w
        draw.line([px, y0 + 14, px, y0 + 20], fill="black")
        draw.text((px - 10, y0 + 22), f"{v:.1f}", fill="black")
    draw.text((margin, y0 + 40), "scale: 1 = maximum of the smooth model; black = no bead passed there",
              fill="black")
    picture.save(path)


def interpolated_stats(image):
    """Uniformity of an interpolated map over its covered part, relative to its 99th percentile
    (robust maximum)."""
    covered = np.isfinite(image)
    values = image[covered]
    top = float(np.percentile(values, 99))
    stats = {"covered_fraction": float(covered.mean()), "max_99th_percentile": top,
             "min_over_max": float(np.percentile(values, 1) / top),
             "cv_percent": float(100 * values.std() / values.mean())}
    for level in LEVELS:
        stats[f"area_above_{int(level * 100)}_percent"] = float(np.mean(values >= level * top))
    return stats


def add_interpolation(maps, field_um):
    """Interpolated map + its statistics in maps[name] (from det_relative, x_um, y_um; the outliers
    left out by the robust fit, det_weight 0, are left out here too)."""
    for name in CHANNELS:
        m = maps[name]
        values = np.where(m["det_weight"] > 0, m["det_relative"], np.nan)
        image, cover, xs, ys = interpolated_map(m["x_um"], m["y_um"], values, field_um)
        m.update(interpolated=image, interpolated_cover=cover, interpolated_xs=xs, interpolated_ys=ys,
                 interpolated_stats=interpolated_stats(image))


def scale_colors(values, low, high):
    """RGB (uint8) of values on a linear gray scale, dark gray (low) to white (high), for a black
    background; NaN black."""
    values = np.asarray(values, float)
    t = np.clip((values - low) / (high - low), 0, 1)
    gray = 40 + 215 * np.nan_to_num(t)
    gray[np.isnan(values)] = 0
    return np.repeat(gray[..., None], 3, axis=-1).astype(np.uint8)


def contour(draw, image, origin, size):
    """Contour points of the LEVELS of a map (max 1) drawn on a tile."""
    sy, sx = size[1] / image.shape[0], size[0] / image.shape[1]
    for level, color in zip(LEVELS, ((255, 255, 255), (200, 200, 200), (120, 120, 120))):
        above = image >= level
        edge = above & ~ndimage.binary_erosion(above, border_value=1)
        for i, j in zip(*np.nonzero(edge)):
            x, y = origin[0] + (j + 0.5) * sx, origin[1] + (i + 0.5) * sy
            draw.ellipse([x - 1, y - 1, x + 1, y + 1], fill=color)


# ---------------------------------------------------------------- run


def results_folder(folder):
    """Folder of the results of a recording folder: same sub-path under ANALYSIS_ROOT as under
    ACQUISITION_ROOT, or <folder>_analysis for a recording elsewhere (raw data folders only read)."""
    folder = os.path.abspath(folder)
    root = os.path.abspath(ACQUISITION_ROOT)
    if os.path.normcase(folder).startswith(os.path.normcase(root) + os.sep):
        return os.path.join(ANALYSIS_ROOT, os.path.relpath(folder, root))
    return folder.rstrip("\\/") + "_analysis"


def run(folder, index=0, frame_step=1, progress=print):
    stack, metadata = load(folder, index)
    geometry, geometry_path = newest_geometry()
    result, maps = analyse(stack, metadata, geometry, frame_step, progress)
    add_interpolation(maps, result["field_um"])
    for name in CHANNELS:
        result["channels"][name]["interpolated"] = maps[name].pop("interpolated_stats")
    now = datetime.now()
    out = results_folder(folder)
    os.makedirs(out, exist_ok=True)
    name = os.path.join(out, f"{index}_illumination_{now:%Y_%m_%d_%H%M%S}")
    lasers = metadata.get("devices", {}).get("lasers", {})
    summary = {"type": "illumination_beads", "date": now.isoformat(timespec="seconds"),
               "recording": os.path.join(folder, f"{index}_0.tiff"),
               "channels_geometry": geometry_path,
               "lasers": {k: v for k, v in (lasers.get("lines") or {}).items()
                          if v.get("enabled")},
               "galvos": lasers.get("galvos"), **result,
               "notes": "Illumination relative to its maximum, from beads followed while the stage "
                        "moves (flux = bead x illumination; fixed illumination, no bleaching: "
                        "residual_vs_time_percent checks it). Positions in the frame of "
                        "channels_geometry (um from the channel centre, x right, y up). "
                        "background_*: the same from the median image (medium fluorescence)."}
    np.savez_compressed(name + ".npz", **{f"{n}_{k}": v for n in CHANNELS
                                          for k, v in maps[n].items()})
    with open(name + ".json", "w") as f:
        json.dump(summary, f, indent=2)
    save_figure(result, maps, name + ".png")
    save_trajectories(maps, result["field_um"], name + "_trajectories.png")
    for n in CHANNELS:
        maps[n]["interpolated_stats"] = result["channels"][n]["interpolated"]
    save_interpolated(maps, result["field_um"], interpolated_path(folder, name))
    return name + ".json", summary


def interpolated_path(folder, name):
    """Path of the interpolated map: the name of the results, prefixed by the folder and subfolder
    of the recording (e.g. 2026_12_02_test_size_fov_testnewillu_0_illumination_<date>_interpolated.png),
    so that a copy of it still says where it comes from."""
    folder = os.path.abspath(folder)
    root = os.path.abspath(ACQUISITION_ROOT)
    if os.path.normcase(folder).startswith(os.path.normcase(root) + os.sep):
        parts = os.path.relpath(folder, root).split(os.sep)
    else:
        parts = [os.path.basename(os.path.dirname(folder)), os.path.basename(folder)]
    prefix = "_".join(p for p in parts if p)
    return os.path.join(os.path.dirname(name), f"{prefix}_{os.path.basename(name)}_interpolated.png")


def summary_lines(summary):
    lines = [f"{summary['frames_used']} frames, field {summary['field_um'][0]:.0f} x "
             f"{summary['field_um'][1]:.0f} um (each channel), dark {summary['dark_level']:.1f}"]
    for name in CHANNELS:
        c = summary["channels"][name]
        u, b = c["uniformity"], c["background_uniformity"]
        g = c["gaussian"]
        gauss = (f"Gaussian centre ({g['center_um'][0]:+.1f}, {g['center_um'][1]:+.1f}) um, FWHM "
                 f"{g['fwhm_x_um']:.0f} x {g['fwhm_y_um']:.0f} um" if g else "not Gaussian")
        lines.append(
            f"{name}: {c['beads_followed']} beads, {c['detections_used']} detections "
            f"(scatter {c['flux_scatter_percent']:.1f} %); min/max {u['min_over_max']:.2f}, "
            f"CV {u['cv_percent']:.1f} %, area >90 % {100 * u['area_above_90_percent']:.0f} %, "
            f">80 % {100 * u['area_above_80_percent']:.0f} %, >50 % "
            f"{100 * u['area_above_50_percent']:.0f} %; maximum at ({c['maximum_um'][0]:+.1f}, "
            f"{c['maximum_um'][1]:+.1f}) um; corners {', '.join(f'{v:.2f}' for v in c['corners_over_max'])}; "
            f"{gauss}; background min/max {b['min_over_max']:.2f}; beads / background "
            f"{c['beads_over_background']['rms_percent']:.1f} % rms; residual vs time "
            f"{min(c['residual_vs_time_percent']):+.1f} to {max(c['residual_vs_time_percent']):+.1f} %; "
            f"tracks {c['track_length_median_frames']:.0f} frames, {c['track_span_median_um']:.1f} um "
            f"(medians)")
    t = summary["bottom_over_top"]
    lines.append(f"bottom / top: {t['rms_percent']:.1f} % rms ({t['min']:.2f} to {t['max']:.2f})")
    return lines


if __name__ == "__main__":
    folder = sys.argv[1]
    index = int(sys.argv[2]) if len(sys.argv) > 2 else 0
    step = int(sys.argv[3]) if len(sys.argv) > 3 else 1
    path, summary = run(folder, index, step)
    print("\n".join(summary_lines(summary)))
    print("written:", path)
