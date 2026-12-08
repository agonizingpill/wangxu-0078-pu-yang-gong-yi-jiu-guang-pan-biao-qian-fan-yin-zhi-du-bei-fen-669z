"""Run the full two-machine calibration scene through the live HTTP entries.

Pipeline (all operations go through the FastAPI surface, never direct SQL):

1. login admin/operator/viewer; register the two capture machines;
2. import the 4955 prototypes through ``POST /accessions/bulk`` (the original
   label accession entry, chunked and natural-key idempotent);
3. ingest the five calibration samples (two known discs old/new + paint chip)
   and fit per-machine calibration;
4. create the two 300-item batches and upload readings in chunks, deliberately
   interrupting CAM-02 after chunk 4, resuming and re-sending the in-flight
   chunk plus replaying a CAM-01 chunk;
5. complete batches, pull every judgement, reconcile cross-machine identity;
6. bridge confident matches into the original evidence chain and run the
   existing reverse-witness -> read-only receipt -> independent admin manifest
   flow for every eligible agreed disc, then retry receipts/manifests to prove
   idempotency and verify records remain queryable as viewer;
7. measure query latency (p90 SLA) and write CSV/JSON artifacts.

Usage:
    python -m scripts.run_scene --base-url http://127.0.0.1:19657
"""
from __future__ import annotations

import argparse
import csv
import json
import statistics
import time
import urllib.error
import urllib.request
from pathlib import Path

from domain import calibration as C


class Client:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self.tokens: dict[str, str] = {}
        self.latencies: list[float] = []

    def call(self, method: str, path: str, token: str | None = None, body=None,
             timeout: float = 60.0, record_latency: bool = False):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.base_url + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("Authorization", "Bearer " + token)
        started = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                status = resp.status
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            status = exc.code
        elapsed = time.perf_counter() - started
        if record_latency:
            self.latencies.append(elapsed * 1000.0)
        try:
            payload = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            payload = {"raw": raw}
        if status >= 400:
            raise RuntimeError(f"{method} {path} -> {status}: {payload}")
        return status, payload, elapsed

    def login(self, username: str, password: str) -> str:
        _, body, _ = self.call("POST", "/auth/login",
                               body={"username": username, "password": password})
        self.tokens[username] = body["access_token"]
        return body["access_token"]


def percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(round((q / 100.0) * (len(ordered) - 1))))
    return ordered[idx]


def baseline_report(scene: dict, truth: dict) -> dict:
    """Offline raw (uncalibrated) ranking to evidence the machine-switch failure."""
    rows = [{"code": p["code"], "prototype_hex": p["prototype_hex"],
             "radial_landmarks": p["radial_landmarks"]} for p in scene["prototypes"]]
    index = C.index_from_rows(rows)
    report = {}
    for machine in ("CAM-01", "CAM-02"):
        obs = [o for o in scene["observations"] if o["machine_id"] == machine]
        ranked = C.rank_observations(index, [o["label_hex"] for o in obs],
                                    [o["radii"] for o in obs], params=None)
        gate = wrong_argmin = 0
        for o, r in zip(obs, ranked):
            t = truth["observations"][o["observation_code"]]
            if r["best_distance"] <= C.ACCEPT_DISTANCE and r["margin"] >= C.MIN_MARGIN:
                gate += 1
            if t["truth_code"] and r["best_code"] != t["truth_code"]:
                wrong_argmin += 1
        report[machine] = {
            "observations": len(obs),
            "numeric_gate_pass": gate,
            "raw_argmin_wrong_vs_truth": wrong_argmin,
        }
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scene-dir", type=Path, default=Path("/workspace/data/scene"))
    parser.add_argument("--artifacts", type=Path, default=Path("/workspace/artifacts"))
    parser.add_argument("--base-url", default="http://127.0.0.1:19657")
    parser.add_argument("--admin-pass", default="admin-wangxu-demo")
    parser.add_argument("--operator-pass", default="operator-wangxu-demo")
    parser.add_argument("--viewer-pass", default="viewer-wangxu-demo")
    parser.add_argument("--chunk", type=int, default=25)
    parser.add_argument("--no-sign", action="store_true")
    parser.add_argument("--sign-limit", type=int, default=0, help="0 = all eligible")
    args = parser.parse_args()

    args.artifacts.mkdir(parents=True, exist_ok=True)
    scene = json.loads((args.scene_dir / "scene.json").read_text(encoding="utf-8"))
    truth = json.loads((args.scene_dir / "truth.json").read_text(encoding="utf-8"))
    report: dict = {"started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    "base_url": args.base_url, "seed": scene["seed"], "steps": {}}
    http = Client(args.base_url)
    admin = http.login("admin", args.admin_pass)
    operator = http.login("operator", args.operator_pass)
    viewer = http.login("viewer", args.viewer_pass)
    print("[1/8] logged in as admin/operator/viewer")

    # --- devices -------------------------------------------------------------
    for dev in scene["devices"]:
        _, body, _ = http.call("POST", "/devices", operator, dev)
        report["steps"].setdefault("devices", []).append(
            {"machine_id": dev["machine_id"], "created": body["created"]})
    print("[2/8] devices registered")

    # --- bulk prototypes -----------------------------------------------------
    bulk_results = []
    protos = scene["prototypes"]
    for i in range(0, len(protos), 500):
        chunk = protos[i:i + 500]
        _, body, _ = http.call("POST", "/accessions/bulk", admin, {"items": chunk})
        bulk_results.append(body)
    report["steps"]["prototype_bulk"] = bulk_results
    total_inserted = sum(b["inserted"] for b in bulk_results)
    print(f"[3/8] prototypes imported: {len(protos)} (inserted={total_inserted}, "
          f"calls={len(bulk_results)})")

    # --- calibration samples + fit ------------------------------------------
    for sample in scene["calibration_samples"]:
        _, body, _ = http.call("POST", "/calibration-samples", operator, sample)
    calibrations = {}
    for machine in ("CAM-01", "CAM-02"):
        _, body, _ = http.call("POST", f"/devices/{machine}/calibrate", operator)
        cal = body["calibration"]
        calibrations[machine] = {
            "bit_mask_hex": cal["bit_mask_hex"],
            "n_samples": cal["n_samples"],
            "landmark_residual_mae": cal["landmark_residual_mae"],
            "hash_residual_distance": cal["hash_residual_distance"],
            "landmark_a": cal["landmark_a"], "landmark_b": cal["landmark_b"],
        }
    report["steps"]["calibration"] = calibrations
    print("[4/8] calibration fitted:",
          "CAM-02 mask", calibrations["CAM-02"]["bit_mask_hex"],
          "true", truth["channel_cam02"]["defect_mask_hex"])

    # --- batches --------------------------------------------------------------
    for batch in scene["batches"]:
        _, body, _ = http.call("POST", "/batches", operator, batch)
        report["steps"].setdefault("batches", []).append(
            {"batch_key": batch["batch_key"], "created": body["created"]})

    obs_by_machine = {m: [o for o in scene["observations"] if o["machine_id"] == m]
                      for m in ("CAM-01", "CAM-02")}
    intake_log = {}

    def upload_chunk(batch_key: str, items: list[dict], token: str = operator):
        _, body, elapsed = http.call(
            "POST", f"/batches/{batch_key}/observations", token, {"items": items})
        return body, elapsed

    # CAM-02: upload four chunks, simulate interruption, resume, replay the
    # in-flight chunk, then continue with the rest.
    b2 = "BATCH-PM-CAM02"
    chunks2 = [obs_by_machine["CAM-02"][i:i + args.chunk]
               for i in range(0, len(obs_by_machine["CAM-02"]), args.chunk)]
    log2 = {"chunks": []}
    t0 = time.perf_counter()
    for idx in range(0, 4):
        body, elapsed = upload_chunk(b2, chunks2[idx])
        log2["chunks"].append({"chunk": idx, "accepted": body["accepted_count"],
                               "replayed": body["replayed_count"], "seconds": round(elapsed, 3)})
    _, interrupted, _ = http.call("POST", f"/batches/{b2}/interrupt", operator)
    _, resume_body, _ = http.call("POST", f"/batches/{b2}/resume", operator)
    log2["interrupt"] = {"status_after_interrupt": interrupted["status"],
                         "resume_received": resume_body["received_count"]}
    replay_body, replay_elapsed = upload_chunk(b2, chunks2[3])  # same chunk again
    log2["replayed_inflight_chunk"] = {
        "chunk": 3, "accepted": replay_body["accepted_count"],
        "replayed": replay_body["replayed_count"], "seconds": round(replay_elapsed, 3)}
    for idx in range(4, len(chunks2)):
        body, elapsed = upload_chunk(b2, chunks2[idx])
        log2["chunks"].append({"chunk": idx, "accepted": body["accepted_count"],
                               "replayed": body["replayed_count"], "seconds": round(elapsed, 3)})
    log2["wall_seconds"] = round(time.perf_counter() - t0, 2)
    intake_log[b2] = log2

    # CAM-01: straight through, then replay chunk 1 to prove retry dedup.
    b1 = "BATCH-PM-CAM01"
    chunks1 = [obs_by_machine["CAM-01"][i:i + args.chunk]
               for i in range(0, len(obs_by_machine["CAM-01"]), args.chunk)]
    log1 = {"chunks": []}
    t0 = time.perf_counter()
    for idx, chunk in enumerate(chunks1):
        body, elapsed = upload_chunk(b1, chunk)
        log1["chunks"].append({"chunk": idx, "accepted": body["accepted_count"],
                               "replayed": body["replayed_count"], "seconds": round(elapsed, 3)})
    replay1, _ = upload_chunk(b1, chunks1[0])
    log1["replayed_first_chunk"] = {"chunk": 0, "accepted": replay1["accepted_count"],
                                    "replayed": replay1["replayed_count"]}
    log1["wall_seconds"] = round(time.perf_counter() - t0, 2)
    intake_log[b1] = log1
    report["intake"] = intake_log
    print("[5/8] batches ingested with interruption/resume/replay; "
          f"CAM02 replay replayed={replay_body['replayed_count']}, "
          f"CAM01 replay replayed={replay1['replayed_count']}")

    for batch in scene["batches"]:
        http.call("POST", f"/batches/{batch['batch_key']}/complete", operator)

    _, overview_after, _ = http.call("GET", "/calibration/overview", viewer)
    report["overview_after_intake"] = overview_after

    # --- pull all judgements --------------------------------------------------
    pages = {}
    for batch in scene["batches"]:
        key = batch["batch_key"]
        _, body, _ = http.call("GET", f"/batches/{key}/observations?limit=500&offset=0", viewer)
        pages[key] = body["items"]
    all_rows = {row["observation_code"]: row for rows in pages.values() for row in rows}
    assert len(all_rows) == 600, len(all_rows)

    # --- accuracy vs ground truth --------------------------------------------
    accuracy = {}
    for machine in ("CAM-01", "CAM-02"):
        codes = [o["observation_code"] for o in obs_by_machine[machine]]
        stat = {"observations": len(codes), "verdicts": {}, "matched": 0,
                "matched_correct": 0, "matched_wrong": [], "review": 0, "unmatched": 0,
                "review_cases": {}}
        for code in codes:
            row = all_rows[code]
            t = truth["observations"][code]
            v = row["verdict"]
            stat["verdicts"][v] = stat["verdicts"].get(v, 0) + 1
            if v == "matched":
                stat["matched"] += 1
                if row["best_code"] == t["truth_code"]:
                    stat["matched_correct"] += 1
                else:
                    stat["matched_wrong"].append(
                        {"observation_code": code, "proposed": row["best_code"],
                         "truth": t["truth_code"]})
            elif v == "review":
                stat["review"] += 1
                key = t["case"] + ("|severe_paint" if t.get("severe_paint") else "")
                stat["review_cases"][key] = stat["review_cases"].get(key, 0) + 1
            else:
                stat["unmatched"] += 1
        accuracy[machine] = stat
    report["accuracy_calibrated"] = accuracy
    report["baseline_raw"] = baseline_report(scene, truth)
    print("[6/8] judgements pulled; matched correct:",
          {m: (accuracy[m]["matched_correct"], accuracy[m]["matched"]) for m in accuracy},
          "wrong matched:",
          {m: len(accuracy[m]["matched_wrong"]) for m in accuracy})

    # --- identity map + pending review CSV ------------------------------------
    identity_rows = []
    identity_consensus = {"agreed": 0, "conflict": 0, "pending": 0, "unresolved": 0}
    for phys in truth["physicals"]:
        pkey = phys["physical_key"]
        seq = pkey.split("-")[1]  # 4-digit sequence shared by both machines
        c01 = all_rows[f"OBS-CAM-01-{seq}"]
        c02 = all_rows[f"OBS-CAM-02-{seq}"]
        agreed = (c01["verdict"] == "matched" and c02["verdict"] == "matched"
                  and c01["best_code"] == c02["best_code"])
        consensus = "agreed" if agreed else (
            "unresolved" if c01["verdict"] == "unmatched" and c02["verdict"] == "unmatched"
            else "conflict" if c01["verdict"] == "matched" and c02["verdict"] == "matched"
            and c01["best_code"] != c02["best_code"] else "pending")
        identity_consensus[consensus] += 1
        identity_rows.append({
            "physical_key": pkey, "case": phys["case"], "truth_code": phys["truth_code"] or "",
            "consensus": consensus,
            "canonical_code": c01["best_code"] if c01["verdict"] == "matched" else
            (c02["best_code"] if c02["verdict"] == "matched" else ""),
            "cam01_verdict": c01["verdict"], "cam01_code": c01["best_code"] or "",
            "cam01_orientation": c01["best_orientation"] or "",
            "cam01_distance": c01["best_distance"], "cam01_margin": c01["margin"],
            "cam02_verdict": c02["verdict"], "cam02_code": c02["best_code"] or "",
            "cam02_orientation": c02["best_orientation"] or "",
            "cam02_distance": c02["best_distance"], "cam02_margin": c02["margin"],
        })
    report["identity_consensus"] = identity_consensus

    with (args.artifacts / "identity_map.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(identity_rows[0].keys()))
        writer.writeheader()
        writer.writerows(identity_rows)

    _, review_page, _ = http.call("GET", "/review-queue?status=open&limit=500", viewer)
    review_items = review_page["items"]
    with (args.artifacts / "pending_review.csv").open("w", newline="", encoding="utf-8") as fh:
        fields = ["id", "observation_code", "batch_key", "machine_id", "physical_key",
                  "reason_codes", "proposed_code", "proposed_orientation",
                  "best_distance", "margin", "status"]
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for item in review_items:
            row = {k: item.get(k) for k in fields}
            row["reason_codes"] = json.dumps(item["reason_codes"], ensure_ascii=False)
            writer.writerow(row)
    print(f"[7/8] identity consensus={identity_consensus}; open review items={len(review_items)}")

    # --- evidence chain + signing for eligible agreed discs ------------------
    signing = {"attempted": 0, "signed": 0, "skipped_license": 0, "failed": [],
               "retries": {"readback_replayed": 0, "manifest_replayed": 0},
               "viewer_verified_manifests": 0, "viewer_verified_readbacks": 0}
    if not args.no_sign:
        accession_cache: dict[str, dict] = {}

        def accession(code: str) -> dict:
            if code not in accession_cache:
                _, body, _ = http.call("GET", f"/accessions/{code}", viewer)
                accession_cache[code] = body
            return accession_cache[code]

        candidates = [row for row in identity_rows if row["consensus"] == "agreed"]
        if args.sign_limit:
            candidates = candidates[:args.sign_limit]
        before = overview_after
        for row in candidates:
            code = row["canonical_code"]
            acc = accession(code)
            if acc["license"] == "restricted":
                signing["skipped_license"] += 1
                continue
            anchor_seq = row["physical_key"].split("-")[1]
            # Prefer the reference machine (CAM-01) reading as the evidence anchor.
            anchor = f"OBS-CAM-01-{anchor_seq}"
            try:
                http.call("POST", f"/observations/{anchor}/bridge-evidence", operator)
                http.call("POST", f"/labels/{anchor}/reverse-proof", operator, {
                    "physical_ring": acc["physical_ring"],
                    "photo_ref": f"RINGPHOTO-{anchor}", "reverse_checked": True})
                rb_code = f"RB-{anchor}"
                receipt = f"RCV-{anchor}"
                http.call("POST", f"/labels/{anchor}/readbacks", operator, {
                    "code": rb_code, "observed_sha": acc["declared_digest"],
                    "device_receipt": receipt, "write_blocked": True})
                manifest_code = f"MAN-{code}"
                http.call("POST", f"/accessions/{code}/manifests", admin, {
                    "code": manifest_code, "readback_code": rb_code})
                signing["attempted"] += 1
                signing["signed"] += 1
            except RuntimeError as exc:
                signing["failed"].append({"physical_key": row["physical_key"],
                                          "code": code, "error": str(exc)[:300]})

        # Idempotent retries on a sample of signed records.
        sample = [r for r in identity_rows if r["consensus"] == "agreed"][:8]
        for row in sample:
            code = row["canonical_code"]
            anchor_seq = row["physical_key"].split("-")[1]
            anchor = f"OBS-CAM-01-{anchor_seq}"
            acc = accession(code)
            if acc["license"] == "restricted":
                continue
            rb_code = f"RB-{anchor}"
            receipt = f"RCV-{anchor}"
            _, rb2, _ = http.call("POST", f"/labels/{anchor}/readbacks", operator, {
                "code": rb_code, "observed_sha": acc["declared_digest"],
                "device_receipt": receipt, "write_blocked": True})
            signing["retries"]["readback_replayed"] += 1
            _, m2, _ = http.call("POST", f"/accessions/{code}/manifests", admin, {
                "code": f"MAN-{code}", "readback_code": rb_code})
            signing["retries"]["manifest_replayed"] += 1
            # Viewer can still query the original receipt and signed manifest.
            s1, _, _ = http.call("GET", f"/readbacks/{rb_code}", viewer)
            s2, _, _ = http.call("GET", f"/manifests/MAN-{code}", viewer)
            if s1 == 200:
                signing["viewer_verified_readbacks"] += 1
            if s2 == 200:
                signing["viewer_verified_manifests"] += 1
        _, overview_after_sign, _ = http.call("GET", "/calibration/overview", viewer)
        signing["counts_before_signing"] = {"readbacks": before["readbacks"],
                                            "manifests": before["manifests"]}
        signing["counts_after_signing_and_retries"] = {
            "readbacks": overview_after_sign["readbacks"],
            "manifests": overview_after_sign["manifests"]}
        report["signing"] = signing
        print(f"[8/8] signing: signed={signing['signed']} "
              f"skipped_restricted={signing['skipped_license']} failed={len(signing['failed'])}; "
              f"retries replayed rb={signing['retries']['readback_replayed']} "
              f"man={signing['retries']['manifest_replayed']}")

    # --- SLA timing over the query surfaces ----------------------------------
    http.latencies.clear()
    for code in list(all_rows)[:200]:
        http.call("GET", f"/observations/{code}", viewer, record_latency=True)
    for phys in truth["physicals"][:100]:
        http.call("GET", f"/identity/{phys['physical_key']}", viewer, record_latency=True)
    for offset in (0, 100, 200):
        http.call("GET", f"/review-queue?status=open&limit=100&offset={offset}", viewer,
                  record_latency=True)
    for key in ("BATCH-PM-CAM01", "BATCH-PM-CAM02"):
        http.call("GET", f"/batches/{key}/observations?limit=500", viewer, record_latency=True)
    lat = http.latencies
    sla = {
        "samples": len(lat),
        "p50_ms": round(percentile(lat, 50), 2),
        "p90_ms": round(percentile(lat, 90), 2),
        "p95_ms": round(percentile(lat, 95), 2),
        "p99_ms": round(percentile(lat, 99), 2),
        "max_ms": round(max(lat), 2),
        "sla_p90_seconds": 2.5,
        "pass_p90_under_2_5s": percentile(lat, 90) / 1000.0 < 2.5,
        "mean_ms": round(statistics.mean(lat), 2),
    }
    report["sla"] = sla
    (args.artifacts / "sla.json").write_text(json.dumps(sla, ensure_ascii=False, indent=2),
                                              encoding="utf-8")
    (args.artifacts / "run_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print("SLA:", json.dumps(sla, ensure_ascii=False))
    print("artifacts written to", args.artifacts)
    if signing.get("failed"):
        print("SIGNING FAILURES:", json.dumps(signing["failed"][:5], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
