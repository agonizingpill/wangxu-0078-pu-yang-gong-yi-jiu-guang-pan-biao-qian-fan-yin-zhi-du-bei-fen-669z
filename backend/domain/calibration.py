"""Scale optical calibration engine.

The canonical comparison contract from ``domain.label_metric`` is preserved:

* 64-bit Hamming distance (bit_count / 64) weight 0.65
* six radial landmarks mean absolute difference weight 0.35
* every prototype is compared in ``face`` and ``mirrored`` orientation
  (mirror = reverse the eight bits inside each hex byte; landmarks reversed)
* accept only distance <= 0.20 and best/runner-up gap >= 0.055

The batch layer adds per-machine calibration learned from paired old/new
readings and a paint-chip control sample: a robust affine correction for the
six landmarks plus a systematic bit-polarity mask for the fingerprint channel.
Judgements are precomputed and persisted so query paths stay fast.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Iterable, Sequence

import numpy as np

ENGINE_VERSION = "calib-1.0.0"
ACCEPT_DISTANCE = 0.20
MIN_MARGIN = 0.055
TOP_K = 8

# Reason codes surfaced in the pending-review queue.
REASON_OUTSIDE = "outside_accept_distance"
REASON_THIN_MARGIN = "thin_top_margin"
REASON_NEAR_NEIGHBOR = "same_color_near_neighbor"
REASON_MIRROR_COLLISION = "mirror_reverse_print_collision"
REASON_PAINT = "paint_chip_damage"
REASON_CROSS_MACHINE = "cross_machine_identity_conflict"

_REV8 = np.array([int(f"{b:08b}"[::-1], 2) for b in range(256)], dtype=np.uint8)
_POP8 = np.array([b.bit_count() for b in range(256)], dtype=np.uint8)


# ---------------------------------------------------------------------------
# Feature transforms (kept bit-for-bit compatible with label_metric.mirror_hash)
# ---------------------------------------------------------------------------

def mirror_hex(text: str) -> str:
    """Mirror a 64-bit fingerprint by reversing bits inside every hex byte."""
    bits = f"{int(text, 16):064b}"
    mirrored = "".join(bits[index:index + 8][::-1] for index in range(0, 64, 8))
    return f"{int(mirrored, 2):016x}"


def mirror_u64(values: np.ndarray) -> np.ndarray:
    """Vectorised form of :func:`mirror_hex` for uint64 arrays."""
    arr = np.asarray(values, dtype=np.uint64)
    raw = np.ascontiguousarray(arr.view(np.uint8)).reshape(arr.shape + (8,))
    reversed_bytes = np.ascontiguousarray(_REV8[raw])
    return reversed_bytes.view(np.uint64).reshape(arr.shape)


def hex_to_u64(hexes: Sequence[str]) -> np.ndarray:
    return np.array([int(h, 16) for h in hexes], dtype=np.uint64)


def identity_params() -> dict[str, Any]:
    return {
        "version": ENGINE_VERSION,
        "landmark_a": [1.0] * 6,
        "landmark_b": [0.0] * 6,
        "bit_mask_hex": "0000000000000000",
        "bit_flip_rates": [0.0] * 64,
        "hash_noise_rate": 0.0,
        "samples_used": [],
        "n_samples": 0,
        "landmark_residual_mae": 0.0,
        "hash_residual_distance": 0.0,
        "method": "identity",
    }


def normalize_params(params: dict[str, Any] | None) -> dict[str, Any]:
    if not params:
        return identity_params()
    base = identity_params()
    base.update(params)
    base.setdefault("landmark_a", [1.0] * 6)
    base.setdefault("landmark_b", [0.0] * 6)
    base.setdefault("bit_mask_hex", "0000000000000000")
    return base


def correct_hex(label_hex: str, params: dict[str, Any] | None) -> str:
    p = normalize_params(params)
    corrected = int(label_hex, 16) ^ int(p["bit_mask_hex"], 16)
    return f"{corrected:016x}"


def correct_radii(radii: Sequence[float], params: dict[str, Any] | None) -> list[float]:
    p = normalize_params(params)
    a = p["landmark_a"]
    b = p["landmark_b"]
    return [min(1.0, max(0.0, float(a[j]) * float(radii[j]) + float(b[j]))) for j in range(6)]


def apply_params(label_hex: str, radii: Sequence[float], params: dict[str, Any] | None):
    return correct_hex(label_hex, params), np.array(correct_radii(radii, params), dtype=np.float64)


def calibration_digest(params: dict[str, Any] | None, inventory_digest: str) -> str:
    p = normalize_params(params)
    canonical = json.dumps(p, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return sha256((inventory_digest + canonical).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Prototype index
# ---------------------------------------------------------------------------

@dataclass
class PrototypeIndex:
    codes: list[str]
    hex_u: np.ndarray          # (N,) canonical face fingerprints
    rad: np.ndarray            # (N, 6) canonical face landmarks
    hex_mirror_u: np.ndarray  # (N,) mirrored fingerprints
    rad_mirror: np.ndarray      # (N, 6) reversed landmarks
    inventory_digest: str

    @property
    def size(self) -> int:
        return len(self.codes)


def index_from_rows(rows: Iterable[dict[str, Any]]) -> PrototypeIndex:
    """Build the index from ``SELECT code, prototype_hex, radial_landmarks ... ORDER BY code``."""
    rows = list(rows)
    codes = [row["code"] for row in rows]
    hexes = [row["prototype_hex"] for row in rows]
    if rows:
        rad = np.array([[float(v) for v in row["radial_landmarks"]] for row in rows],
                       dtype=np.float64)
    else:
        rad = np.zeros((0, 6), dtype=np.float64)
    hex_u = hex_to_u64(hexes)
    inventory = [
        {"code": row["code"], "prototype_hex": row["prototype_hex"],
         "radial_landmarks": list(row["radial_landmarks"])}
        for row in rows
    ]
    digest = sha256(json.dumps(inventory, sort_keys=True).encode()).hexdigest()
    return PrototypeIndex(
        codes=codes,
        hex_u=hex_u,
        rad=rad,
        hex_mirror_u=mirror_u64(hex_u),
        rad_mirror=rad[:, ::-1].copy(),
        inventory_digest=digest,
    )


def load_index(conn) -> PrototypeIndex:
    rows = conn.execute(
        "SELECT code, prototype_hex, radial_landmarks FROM disc_accessions ORDER BY code"
    ).fetchall()
    return index_from_rows(rows)


# ---------------------------------------------------------------------------
# Calibration fitting
# ---------------------------------------------------------------------------

def _huber_weights(resid: np.ndarray, iterations: int = 25) -> np.ndarray:
    w = np.ones_like(resid)
    for _ in range(iterations):
        center = float(np.median(resid))
        scale = 1.4826 * float(np.median(np.abs(resid - center))) + 1e-6
        new_w = np.where(np.abs(resid - center) <= 1.345 * scale, 1.0,
                         (1.345 * scale) / np.maximum(np.abs(resid - center), 1e-12))
        if float(np.max(np.abs(new_w - w))) < 1e-4:
            return new_w
        w = new_w
    return w


def fit_calibration(samples: Sequence[dict[str, Any]], actor: str | None = None) -> dict[str, Any]:
    """Fit machine correction from paired observations.

    Each sample needs ``obs_hex``/``obs_radii`` (as read by the machine) and
    ``ref_hex``/``ref_radii`` (known canonical prototype or sample reference).
    Landmark channels get a robust per-coordinate affine map
    ``ref_j ~= a_j * obs_j + b_j`` with a weak ridge toward identity so two
    known discs still yield stable parameters; the paint-chip control is
    down-weighted on damaged coordinates. Fingerprint bits that disagree in
    every calibration pair are treated as a systematic polarity mask.
    """
    if not samples:
        return identity_params()

    obs_hex = hex_to_u64([s["obs_hex"] for s in samples])
    ref_hex = hex_to_u64([s["ref_hex"] for s in samples])
    obs_rad = np.array([[float(v) for v in s["obs_radii"]] for s in samples], dtype=np.float64)
    ref_rad = np.array([[float(v) for v in s["ref_radii"]] for s in samples], dtype=np.float64)

    a = [1.0] * 6
    b = [0.0] * 6
    ridge = 0.01
    for j in range(6):
        x = obs_rad[:, j]
        y = ref_rad[:, j]
        coef = np.array([1.0, 0.0])
        for _ in range(20):
            resid = y - (coef[0] * x + coef[1])
            w = _huber_weights(resid)
            aw = x * np.sqrt(w)
            bw = np.sqrt(w)
            yw = y * np.sqrt(w)
            # Weak ridge pulling (a, b) toward (1, 0).
            design = np.vstack([
                np.stack([aw, bw], axis=1),
                np.diag([np.sqrt(ridge), np.sqrt(ridge)]),
            ])
            target = np.concatenate([yw, [np.sqrt(ridge), 0.0]])
            new_coef, *_ = np.linalg.lstsq(design, target, rcond=None)
            if float(np.max(np.abs(new_coef - coef))) < 1e-6:
                coef = new_coef
                break
            coef = new_coef
        a[j] = float(coef[0])
        b[j] = float(coef[1])

    diff = obs_hex ^ ref_hex
    # Per-bit disagreement rates using integer bit positions (bit 0 = LSB).
    flip_rates = []
    mask_bits: list[int] = []
    n = len(samples)
    for bit in range(64):
        rate = float(((diff >> np.uint64(bit)) & np.uint64(1)).sum() / n)
        flip_rates.append(rate)
        if rate >= 0.8:  # systematic channel defect present in (almost) every pair
            mask_bits.append(bit)
    mask_hex = f"{sum(1 << bit for bit in mask_bits):016x}"
    noise_rates = [r for i, r in enumerate(flip_rates) if i not in mask_bits]
    hash_noise = float(sum(noise_rates) / len(noise_rates)) if noise_rates else 0.0

    # Training residuals after applying the fitted correction.
    corrected_hex = obs_hex ^ int(mask_hex, 16)
    hash_resid = float(_popcount_matrix(corrected_hex[:, None] ^ ref_hex[:, None]).mean() / 64.0)
    corrected_rad = np.stack([
        np.clip(np.array([a[j] * obs_rad[i, j] + b[j] for j in range(6)]), 0.0, 1.0)
        for i in range(n)
    ])
    landmark_mae = float(np.abs(corrected_rad - ref_rad).mean())

    return {
        "version": ENGINE_VERSION,
        "landmark_a": [round(v, 6) for v in a],
        "landmark_b": [round(v, 6) for v in b],
        "bit_mask_hex": mask_hex,
        "bit_mask_bits": mask_bits,
        "bit_flip_rates": [round(r, 4) for r in flip_rates],
        "hash_noise_rate": round(hash_noise, 4),
        "samples_used": [s.get("source_ref") for s in samples],
        "sample_kinds": [s.get("kind") for s in samples],
        "n_samples": n,
        "landmark_residual_mae": round(landmark_mae, 6),
        "hash_residual_distance": round(hash_resid, 6),
        "method": "robust-affine-landmarks+systematic-bit-mask",
        "fitted_by": actor,
    }


# ---------------------------------------------------------------------------
# Ranking and verdict
# ---------------------------------------------------------------------------

def _popcount_matrix(xor_u: np.ndarray) -> np.ndarray:
    raw = np.ascontiguousarray(xor_u.view(np.uint8)).reshape(xor_u.shape + (8,))
    return _POP8[raw].sum(axis=2, dtype=np.int32)


def rank_observations(
    index: PrototypeIndex,
    obs_hexes: Sequence[str],
    obs_radii: Sequence[Sequence[float]],
    params: dict[str, Any] | None = None,
    top_k: int = TOP_K,
) -> list[dict[str, Any]]:
    """Rank every observation against all prototypes in both orientations.

    Returns one result dict per observation with ``candidates`` (top ``top_k``),
    ``best``, ``margin`` (best vs second overall, matching label_metric),
    ``cross_code_gap`` (best candidate of a different accession) and the
    calibrated features used.
    """
    params = normalize_params(params)
    m = len(obs_hexes)
    obs_hex_u = hex_to_u64([correct_hex(h, params) for h in obs_hexes])
    obs_rad = np.array([correct_radii(r, params) for r in obs_radii], dtype=np.float64)

    if index.size == 0:
        return [{
            "calibrated_hex": f"{int(obs_hex_u[i]):016x}",
            "calibrated_radii": [round(float(v), 6) for v in obs_rad[i]],
            "best_code": None, "best_orientation": None,
            "best_distance": 1.0, "margin": 0.0, "cross_code_gap": None, "candidates": [],
        } for i in range(m)]

    # Hamming components (M, N) per orientation.
    h_face = _popcount_matrix(obs_hex_u[:, None] ^ index.hex_u[None, :]) / 64.0
    h_mir = _popcount_matrix(obs_hex_u[:, None] ^ index.hex_mirror_u[None, :]) / 64.0
    # Landmark components.
    l_face = np.abs(obs_rad[:, None, :] - index.rad[None, :, :]).sum(axis=2) / 6.0
    l_mir = np.abs(obs_rad[:, None, :] - index.rad_mirror[None, :, :]).sum(axis=2) / 6.0

    s_face = 0.65 * h_face + 0.35 * l_face
    s_mir = 0.65 * h_mir + 0.35 * l_mir
    scores = np.concatenate([s_face, s_mir], axis=1)  # (M, 2N)
    n = index.size
    code_index = np.arange(n)
    orient_index = np.concatenate([np.zeros(n, dtype=np.int8), np.ones(n, dtype=np.int8)])
    code_col = np.concatenate([code_index, code_index])

    results: list[dict[str, Any]] = []
    for i in range(m):
        # Primary sort distance; tie-break code then orientation (face first),
        # exactly like the pure-Python ranking in domain.label_metric.
        order = np.lexsort((orient_index, code_col, scores[i]))
        top_idx = order[: max(top_k, 2)]
        candidates = []
        for j in top_idx:
            j = int(j)
            ci = int(code_col[j])
            orientation = "face" if int(orient_index[j]) == 0 else "mirrored"
            candidates.append({
                "code": index.codes[ci],
                "orientation": orientation,
                "distance": round(float(scores[i, j]), 10),
            })
        best_j = int(order[0])
        second_j = int(order[1])
        best_ci = int(code_col[best_j])
        best = candidates[0]
        margin = float(scores[i, second_j] - scores[i, best_j])
        cross_gap: float | None = None
        for j in order[1:]:
            j = int(j)
            if int(code_col[j]) != best_ci:
                cross_gap = float(scores[i, j] - scores[i, best_j])
                break
        results.append({
            "calibrated_hex": f"{int(obs_hex_u[i]):016x}",
            "calibrated_radii": [round(float(v), 6) for v in obs_rad[i]],
            "best_code": index.codes[best_ci],
            "best_orientation": best["orientation"],
            "best_distance": float(scores[i, best_j]),
            "margin": margin,
            "cross_code_gap": cross_gap,
            "candidates": candidates[:top_k],
        })
    return results


def decide(result: dict[str, Any], damage_flag: bool = False) -> tuple[str, list[str]]:
    """Apply the safety policy.

    Auto-match only when the documented acceptance band and both margins hold.
    Anything ambiguous is ``review`` (pending verification); out-of-band is
    ``unmatched``. Near-neighbour pressure is never a signing basis.
    """
    d1 = float(result["best_distance"])
    margin = float(result["margin"])
    cross_gap = result.get("cross_code_gap")
    reasons: list[str] = []

    if d1 > ACCEPT_DISTANCE + 1e-12:
        return "unmatched", [REASON_OUTSIDE]

    verdict = "matched"
    if margin < MIN_MARGIN - 1e-12:
        verdict = "review"
        reasons.append(REASON_THIN_MARGIN)
    if cross_gap is not None and cross_gap < MIN_MARGIN - 1e-12:
        verdict = "review"
        reasons.append(REASON_NEAR_NEIGHBOR)
    # A mirrored best that collides with a close face neighbour is the
    # reverse-print / same-colour confusion the archive team must eyeball.
    if result["best_orientation"] == "mirrored" and cross_gap is not None and cross_gap < MIN_MARGIN * 1.5:
        if REASON_MIRROR_COLLISION not in reasons:
            reasons.append(REASON_MIRROR_COLLISION)
        if cross_gap < MIN_MARGIN - 1e-12 or margin < MIN_MARGIN - 1e-12:
            verdict = "review"
    if damage_flag:
        reasons.append(REASON_PAINT)
        # Severe paint loss that leaves the best score near the band edge is
        # not safe to auto-sign even if the numeric gate barely passes.
        if d1 > 0.15:
            verdict = "review"
            if REASON_THIN_MARGIN not in reasons:
                reasons.append(REASON_THIN_MARGIN)
    return verdict, reasons
