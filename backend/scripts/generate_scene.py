"""Generate the deterministic scale scene for the 谱扬 batch calibration run.

The scene is synthetic (the project only stores synthetic features, digests and
voucher numbers) and mirrors the afternoon machine-switch incident:

* 4955 prototype accessions (original 馆藏号) with 64-bit fingerprints and six
  radial landmarks, including 30 same-colour near-neighbour pairs and 12
  reverse-print mirror-collision trap groups;
* two capture machines: CAM-01 (morning/reference, near-identity channel) and
  CAM-02 (afternoon replacement with a per-coordinate landmark affine, a
  systematic 10-bit polarity defect and random bit noise);
* 300 physical discs per machine (600 readings): 298 library discs covering
  all trap/near-neighbour/paint-damage structures plus 2 out-of-library discs;
* calibration kit: two known discs with old (CAM-01) / new (CAM-02) readings
  and one paint-chip sample with damaged landmarks on CAM-02.

Outputs ``scene.json`` (API payloads) and ``truth.json`` (ground truth for the
verification report) into --out.
"""
from __future__ import annotations

import argparse
import json
import random
from hashlib import sha256
from pathlib import Path

import numpy as np

from domain.calibration import mirror_hex

SEED = 20261208
N_PROTOTYPES = 4955
BATCH_SIZE = 300
N_NEAR_PAIRS = 30          # 60 discs, indices 1..60
N_MIRROR_GROUPS = 12       # 24 discs, indices 61..84 (X reverse-printed, Y mirror-neighbour)
N_PAINT_DISCS = 18         # indices 85..102
CAL_A_INDEX = N_PROTOTYPES - 1   # 4954 -> CQ-04954
CAL_B_INDEX = N_PROTOTYPES       # 4955 -> CQ-04955
N_RESTRICTED_RANDOM = 91


def code_for(index: int) -> str:
    return f"CQ-{index:05d}"


def digest_for(code: str) -> str:
    return sha256(f"wangxu-scene-content:{code}".encode()).hexdigest()


def random_hex(rng: random.Random) -> str:
    return f"{rng.getrandbits(64):016x}"


def flip_positions(hex_text: str, positions: list[int]) -> str:
    value = int(hex_text, 16)
    mask = 0
    for bit in positions:
        mask |= 1 << bit
    return f"{value ^ mask:016x}"


def random_bit_positions(rng: random.Random, count: int) -> list[int]:
    return rng.sample(range(64), count)


class Channel:
    """Machine acquisition channel: landmark affine/noise and hash bit noise."""

    def __init__(self, name: str, rng_py: random.Random, rng_np: np.random.Generator,
                 affine_a=None, affine_b=None, defect_bits=None, bit_q=0.0,
                 landmark_sigma=0.01):
        self.name = name
        self.rng_py = rng_py
        self.rng_np = rng_np
        self.affine_a = affine_a
        self.affine_b = affine_b
        self.defect_bits = defect_bits or []
        self.bit_q = bit_q
        self.landmark_sigma = landmark_sigma

    def apply(self, hex_text: str, radii: list[float], *, paint_spikes: int = 0,
              severe_hash_q: float | None = None) -> tuple[str, list[float]]:
        value = int(hex_text, 16)
        defect_set = set(self.defect_bits)
        for bit in self.defect_bits:
            value ^= 1 << bit
        q = self.bit_q if severe_hash_q is None else severe_hash_q
        # Random channel noise hits the ordinary bits; the systematic defect
        # positions are a fixed polarity fault and are not re-randomised.
        for bit in range(64):
            if bit not in defect_set and self.rng_py.random() < q:
                value ^= 1 << bit
        out_hex = f"{value:016x}"

        r = [float(v) for v in radii]
        if self.affine_a is not None:
            r = [self.affine_a[j] * r[j] + self.affine_b[j] for j in range(6)]
        r = [v + float(self.rng_np.normal(0.0, self.landmark_sigma)) for v in r]
        if paint_spikes:
            for j in self.rng_py.sample(range(6), paint_spikes):
                r[j] += self.rng_py.choice([-1, 1]) * self.rng_py.uniform(0.22, 0.40)
        r = [round(min(1.0, max(0.0, v)), 6) for v in r]
        return out_hex, r


def build_scene(out: Path) -> None:
    rng = random.Random(SEED)
    rng_np = np.random.default_rng(SEED + 1)

    # CAM-02 systematic channel parameters (must be recovered by calibration).
    # The hash polarity defect alone pushes raw true-pair scores past 0.20,
    # which is why the unchanged morning pipeline "recognises" almost none.
    cam02_a = [round(float(v), 4) for v in rng_np.uniform(1.08, 1.22, size=6)]
    cam02_b = [round(float(v), 4) for v in rng_np.uniform(-0.10, 0.10, size=6)]
    defect_bits = sorted(rng.sample(range(64), 16))
    cam01 = Channel("CAM-01", random.Random(SEED + 101), np.random.default_rng(SEED + 102),
                    bit_q=0.012, landmark_sigma=0.010)
    cam02 = Channel("CAM-02", random.Random(SEED + 201), np.random.default_rng(SEED + 202),
                    affine_a=cam02_a, affine_b=cam02_b, defect_bits=defect_bits,
                    bit_q=0.08, landmark_sigma=0.010)

    color_centers = rng_np.uniform(0.08, 0.92, size=(12, 6))

    prototypes: list[dict] = []
    truth_design: dict[str, dict] = {}   # code -> canonical design + structure tags

    def add_prototype(index: int, hex_text: str, radii: list[float], title: str,
                      license_: str = "authorised", case: str = "normal") -> dict:
        code = code_for(index)
        row = {
            "code": code,
            "title": title,
            "physical_ring": f"RING-{code}",
            "license": license_,
            "declared_digest": digest_for(code),
            "prototype_hex": hex_text,
            "radial_landmarks": [round(float(v), 6) for v in radii],
        }
        prototypes.append(row)
        truth_design[code] = {"hex": hex_text, "radii": list(row["radial_landmarks"]), "case": case}
        return row

    # --- 30 same-colour near-neighbour pairs (indices 1..60) -----------------
    pair_designs: list[dict] = []
    for p in range(N_NEAR_PAIRS):
        base_idx = 2 * p + 1
        nb_idx = 2 * p + 2
        center = color_centers[p % 12]
        base_r = np.clip(center + rng_np.normal(0, 0.028, size=6), 0.02, 0.98).tolist()
        base_h = random_hex(rng)
        # Tight traps for the first 12 pairs (gap below the 0.055 margin),
        # medium recoverable neighbours for the rest (wide enough that
        # calibrated residual noise cannot collapse the margin).
        k_bits = rng.randint(2, 4) if p < 12 else rng.randint(10, 14)
        nb_h = flip_positions(base_h, random_bit_positions(rng, k_bits))
        jitter_sigma = 0.012 if p < 12 else 0.022
        nb_r = np.clip(np.array(base_r) + rng_np.normal(0, jitter_sigma, size=6), 0.02, 0.98).tolist()
        add_prototype(base_idx, base_h, base_r, f"潮桥同色系列 {p + 1:02d}·母盘 {base_idx}",
                      case="near_pair_base")
        add_prototype(nb_idx, nb_h, nb_r, f"潮桥同色系列 {p + 1:02d}·近邻盘 {nb_idx}",
                      case="near_pair_neighbor")
        pair_designs.append({"base": code_for(base_idx), "neighbor": code_for(nb_idx),
                            "tight": p < 12})

    # --- 12 reverse-print mirror-collision groups (indices 61..84) ------------
    mirror_groups: list[dict] = []
    for g in range(N_MIRROR_GROUPS):
        x_idx = 60 + 2 * g + 1
        y_idx = 60 + 2 * g + 2
        rx = np.clip(color_centers[(g + 3) % 12] + rng_np.normal(0, 0.03, size=6), 0.02, 0.98).tolist()
        hx = random_hex(rng)
        mx_h = mirror_hex(hx)
        mx_r = rx[::-1]
        tight = g < 8
        k_bits = rng.randint(2, 5) if tight else rng.randint(11, 15)
        y_h = flip_positions(mx_h, random_bit_positions(rng, k_bits))
        y_r = np.clip(np.array(mx_r) + rng_np.normal(0, 0.018 if tight else 0.028, size=6), 0.02, 0.98).tolist()
        add_prototype(x_idx, hx, rx, f"潮桥反印样组 {g + 1:02d}·反印盘 {x_idx}",
                      case="mirror_trap_x")
        add_prototype(y_idx, y_h, y_r, f"潮桥反印样组 {g + 1:02d}·同色邻盘 {y_idx}",
                      case="mirror_trap_y")
        mirror_groups.append({"x": code_for(x_idx), "y": code_for(y_idx), "tight": tight})

    # --- 18 paint-chip target discs (indices 85..102) ----------------------
    paint_codes: list[str] = []
    for i in range(N_PAINT_DISCS):
        idx = 85 + i
        h = random_hex(rng)
        r = np.clip(rng_np.uniform(0.05, 0.95, size=6) + rng_np.normal(0, 0.02, size=6), 0.02, 0.98).tolist()
        add_prototype(idx, h, r, f"潮桥掉漆样批 {i + 1:02d}·旧盘 {idx}", case="paint_disc")
        paint_codes.append(code_for(idx))

    # --- remaining ordinary prototypes (103..4953) + calibration discs ------
    for idx in range(103, CAL_A_INDEX):
        h = random_hex(rng)
        if rng.random() < 0.5:
            center = color_centers[rng.randrange(12)]
            r = np.clip(center + rng_np.normal(0, 0.12, size=6), 0.02, 0.98).tolist()
        else:
            r = rng_np.uniform(0.03, 0.97, size=6).tolist()
        add_prototype(idx, h, r, f"潮桥旧盘馆藏 {idx:05d}", case="normal")

    # Moderate landmark spread keeps the calibration affine inside the
    # non-clipped range of the CAM-02 channel, so the fit is well conditioned.
    ka_h, ka_r = random_hex(rng), [0.28, 0.52, 0.71, 0.40, 0.63, 0.35]
    kb_h, kb_r = random_hex(rng), [0.66, 0.34, 0.58, 0.74, 0.27, 0.49]
    add_prototype(CAL_A_INDEX, ka_h, ka_r, "校准已知盘甲·新旧读数对照", license_="authorised",
                  case="calibration_known")
    add_prototype(CAL_B_INDEX, kb_h, kb_r, "校准已知盘乙·新旧读数对照", license_="public_domain",
                  case="calibration_known")

    # --- license distribution: ~2% restricted, force 8 target discs ----------
    all_codes = [p["code"] for p in prototypes]
    restricted = set(rng.sample(all_codes, N_RESTRICTED_RANDOM))
    target_library_codes: list[str] = []
    target_library_codes += [p["code"] for p in prototypes
                             if truth_design[p["code"]]["case"] in
                             ("near_pair_base", "near_pair_neighbor", "mirror_trap_x",
                              "mirror_trap_y", "paint_disc")]
    ordinary_pool = [code_for(i) for i in range(103, CAL_A_INDEX)]
    chosen_ordinary = rng.sample(ordinary_pool, 196)
    target_library_codes += chosen_ordinary
    forced_restricted = rng.sample(chosen_ordinary, 8)
    restricted.update(forced_restricted)
    for row in prototypes:
        if row["code"] in restricted:
            row["license"] = "restricted"

    # --- calibration kit readings --------------------------------------------
    cal_samples: list[dict] = []

    def cal_sample(source_ref, machine, key, kind, obs_hex, obs_radii, *, pair=None,
                   known=None, ref_hex=None, ref_radii=None, note=None):
        cal_samples.append({
            "source_ref": source_ref, "machine_id": machine, "sample_key": key,
            "sample_kind": kind, "pair_key": pair, "known_code": known,
            "label_hex": obs_hex, "radii": [round(float(v), 6) for v in obs_radii],
            "reference_hex": ref_hex,
            "reference_radii": [round(float(v), 6) for v in ref_radii] if ref_radii else None,
            "note": note,
        })

    ka_design = truth_design[code_for(CAL_A_INDEX)]
    kb_design = truth_design[code_for(CAL_B_INDEX)]
    ka_old_h, ka_old_r = cam01.apply(ka_design["hex"], ka_design["radii"])
    ka_new_h, ka_new_r = cam02.apply(ka_design["hex"], ka_design["radii"])
    kb_old_h, kb_old_r = cam01.apply(kb_design["hex"], kb_design["radii"])
    kb_new_h, kb_new_r = cam02.apply(kb_design["hex"], kb_design["radii"])
    cal_sample("SRC-CAL-KA-OLD", "CAM-01", "CAL-KNOWN-A-OLD", "known_old", ka_old_h, ka_old_r,
               pair="PAIR-KNOWN-A", known=code_for(CAL_A_INDEX), note="已知盘甲·上午原机旧读数")
    cal_sample("SRC-CAL-KA-NEW", "CAM-02", "CAL-KNOWN-A-NEW", "known_new", ka_new_h, ka_new_r,
               pair="PAIR-KNOWN-A", known=code_for(CAL_A_INDEX), note="已知盘甲·下午换机新读数")
    cal_sample("SRC-CAL-KB-OLD", "CAM-01", "CAL-KNOWN-B-OLD", "known_old", kb_old_h, kb_old_r,
               pair="PAIR-KNOWN-B", known=code_for(CAL_B_INDEX), note="已知盘乙·上午原机旧读数")
    cal_sample("SRC-CAL-KB-NEW", "CAM-02", "CAL-KNOWN-B-NEW", "known_new", kb_new_h, kb_new_r,
               pair="PAIR-KNOWN-B", known=code_for(CAL_B_INDEX), note="已知盘乙·下午换机新读数")

    # Paint-chip sample disc: known reference design + chipped CAM-02 reading.
    paint_ref_h = random_hex(rng)
    paint_ref_r = rng_np.uniform(0.1, 0.9, size=6).tolist()
    paint_obs_h, paint_obs_r = cam02.apply(paint_ref_h, paint_ref_r, paint_spikes=2)
    cal_sample("SRC-CAL-PAINT-CHIP", "CAM-02", "CAL-PAINT-01", "paint_chip",
               paint_obs_h, paint_obs_r, ref_hex=paint_ref_h, ref_radii=paint_ref_r,
               note="掉漆样盘·漆面缺损导致两个地标跳变")

    # --- the 300 physical discs per machine -----------------------------------
    # Order: structural discs first (84 + 18 = 102), then 196 ordinary,
    # then 2 out-of-library discs -> 300 physical keys.
    physical_plan: list[dict] = []
    for code in target_library_codes:
        design = truth_design[code]
        physical_plan.append({"truth_code": code, "case": design["case"], "outlier": False})
    for i in range(2):
        physical_plan.append({"truth_code": None, "case": "out_of_library", "outlier": True})
    assert len(physical_plan) == BATCH_SIZE, len(physical_plan)

    observations: list[dict] = []
    truth_obs: dict[str, dict] = {}
    physical_truth: list[dict] = []

    for pseq, plan in enumerate(physical_plan, start=1):
        pkey = f"PHYS-{pseq:04d}"
        physical_truth.append({"physical_key": pkey, "truth_code": plan["truth_code"],
                               "case": plan["case"], "outlier": plan["outlier"]})
        if plan["outlier"]:
            true_h = random_hex(rng)
            true_r = rng_np.uniform(0.03, 0.97, size=6).tolist()
            content_sha = sha256(f"outsider:{pkey}".encode()).hexdigest()
            truth_orientation = "face"
        else:
            code = plan["truth_code"]
            design = truth_design[code]
            true_h = design["hex"]
            true_r = list(design["radii"])
            content_sha = digest_for(code)
            truth_orientation = "mirrored" if design["case"] == "mirror_trap_x" else "face"
            if truth_orientation == "mirrored":
                true_h = mirror_hex(true_h)
                true_r = true_r[::-1]

        severe_paint = plan["case"] == "paint_disc" and ((pseq % 3) == 0)  # 6 severe-ish
        for machine, channel in (("CAM-01", cam01), ("CAM-02", cam02)):
            spikes = 2 if (plan["case"] == "paint_disc" and machine == "CAM-02") else 0
            h_q = 0.16 if severe_paint and machine == "CAM-02" else None
            obs_h, obs_r = channel.apply(true_h, true_r, paint_spikes=spikes, severe_hash_q=h_q)
            obs_code = f"OBS-{machine}-{pseq:04d}"
            observations.append({
                "observation_code": obs_code,
                "item_key": f"ITEM-{machine}-{pseq:04d}",
                "physical_key": pkey,
                "machine_id": machine,
                "label_hex": obs_h,
                "radii": obs_r,
                "optical_ref": f"PHOTO-{machine}-{pseq:04d}",
                "damage_flag": plan["case"] == "paint_disc",
                "content_sha": content_sha,
                "payload": {"seq": pseq, "case": plan["case"], "truth_orientation": truth_orientation},
            })
            truth_obs[obs_code] = {
                "physical_key": pkey, "machine_id": machine,
                "truth_code": plan["truth_code"], "truth_orientation": truth_orientation,
                "case": plan["case"], "severe_paint": severe_paint,
            }

    scene = {
        "seed": SEED,
        "devices": [
            {"machine_id": "CAM-01", "display_name": "潮桥影像室·上午采集台（原机）",
             "machine_role": "reference"},
            {"machine_id": "CAM-02", "display_name": "潮桥影像室·下午复拍台（换机）",
             "machine_role": "field"},
        ],
        "prototypes": prototypes,
        "calibration_samples": cal_samples,
        "batches": [
            {"batch_key": "BATCH-PM-CAM01", "title": "下午换台同批旧盘复拍·甲机三百张",
             "machine_id": "CAM-01", "entry_point": "label_intake", "expected_items": BATCH_SIZE},
            {"batch_key": "BATCH-PM-CAM02", "title": "下午换台同批旧盘复拍·乙机三百张",
             "machine_id": "CAM-02", "entry_point": "label_intake", "expected_items": BATCH_SIZE},
        ],
        "observations": observations,
    }
    truth = {
        "seed": SEED,
        "channel_cam02": {"landmark_a": cam02_a, "landmark_b": cam02_b,
                          "defect_bits": defect_bits, "defect_mask_hex": f"{sum(1 << b for b in defect_bits):016x}",
                          "bit_q_random": 0.05},
        "pair_designs": pair_designs,
        "mirror_groups": mirror_groups,
        "physicals": physical_truth,
        "observations": truth_obs,
        "restricted_codes": sorted(restricted),
        "forced_restricted_targets": sorted(forced_restricted),
    }

    out.mkdir(parents=True, exist_ok=True)
    (out / "scene.json").write_text(json.dumps(scene, ensure_ascii=False, separators=(",", ":")),
                                    encoding="utf-8")
    (out / "truth.json").write_text(json.dumps(truth, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"wrote {out/'scene.json'} ({len(prototypes)} prototypes, {len(cal_samples)} cal samples, "
          f"{len(observations)} observations)")
    print(f"wrote {out/'truth.json'} ({len(physical_truth)} physical discs, "
          f"{len(restricted)} restricted prototypes, {len(forced_restricted)} forced targets)")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("/workspace/data/scene"))
    args = parser.parse_args()
    build_scene(args.out)


if __name__ == "__main__":
    main()
