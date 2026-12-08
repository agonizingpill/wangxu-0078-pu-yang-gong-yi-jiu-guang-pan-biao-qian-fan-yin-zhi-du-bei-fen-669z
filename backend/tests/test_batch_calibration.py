"""Tests for the scale calibration engine and the batch/idempotency API."""
from __future__ import annotations

import json
import random
import time

from domain import calibration as C
from domain.label_metric import metric, mirror_hash


# ---------------------------------------------------------------------------
# Pure engine tests (no database)
# ---------------------------------------------------------------------------

def test_mirror_vectorized_matches_reference():
    hexes = [f"{i:016x}" for i in range(20)] + [
        "84f0330fa55a1c72", "deadbeefdeadbeef", "0000000000000007", "f10ca3b465f2de07"]
    u = C.hex_to_u64(hexes)
    got = [f"{int(x):016x}" for x in C.mirror_u64(u)]
    assert got == [C.mirror_hex(h) for h in hexes]
    assert C.mirror_hex("84f0330fa55a1c72") == mirror_hash("84f0330fa55a1c72")


def test_ranking_matches_scalar_contract_and_digest():
    rows = [
        {"code": "A", "prototype_hex": "0000000000000000",
         "radial_landmarks": [0.10, 0.20, 0.30, 0.40, 0.50, 0.60]},
        {"code": "B", "prototype_hex": "0000000000000007",
         "radial_landmarks": [0.11, 0.21, 0.31, 0.41, 0.51, 0.61]},
        {"code": "C", "prototype_hex": "deadbeefdeadbeef",
         "radial_landmarks": [0.70, 0.10, 0.50, 0.20, 0.80, 0.30]},
    ]
    index = C.index_from_rows(rows)
    obs_hex = C.mirror_hex("deadbeefdeadbeef")
    obs_radii = [0.30, 0.80, 0.20, 0.50, 0.10, 0.70]  # reversed C landmarks
    result = C.rank_observations(index, [obs_hex], [obs_radii])[0]
    assert result["best_code"] == "C"
    assert result["best_orientation"] == "mirrored"
    assert result["best_distance"] < 1e-9

    observed = {"label_hex": obs_hex, "radii": obs_radii}
    expected_scalar = metric(observed, C.mirror_hex(rows[2]["prototype_hex"]),
                              rows[2]["radial_landmarks"][::-1])
    assert abs(expected_scalar - result["best_distance"]) < 1e-9

    import hashlib
    inventory = [{"code": r["code"], "prototype_hex": r["prototype_hex"],
                  "radial_landmarks": r["radial_landmarks"]} for r in rows]
    assert index.inventory_digest == hashlib.sha256(
        json.dumps(inventory, sort_keys=True).encode()).hexdigest()


def test_decide_policy_gates_near_neighbours():
    clear = {"best_distance": 0.05, "margin": 0.12, "cross_code_gap": 0.15,
             "best_orientation": "face"}
    assert C.decide(clear) == ("matched", [])

    verdict, reasons = C.decide({**clear, "margin": 0.03})
    assert verdict == "review" and C.REASON_THIN_MARGIN in reasons

    verdict, reasons = C.decide({**clear, "cross_code_gap": 0.04})
    assert verdict == "review" and C.REASON_NEAR_NEIGHBOR in reasons

    verdict, reasons = C.decide({**clear, "best_distance": 0.25})
    assert verdict == "unmatched" and C.REASON_OUTSIDE in reasons

    verdict, reasons = C.decide({**clear, "best_distance": 0.17}, damage_flag=True)
    assert verdict == "review" and C.REASON_PAINT in reasons


def test_fit_calibration_recovers_systematic_mask():
    import numpy as np

    rng = np.random.default_rng(7)
    defect = [3, 17, 42, 63]
    affine_a = [1.15] * 6
    affine_b = [0.05, -0.04, 0.02, -0.06, 0.03, -0.02]
    samples = []
    for k in range(3):
        ref_hex = f"{int(rng.integers(0, 2**64, dtype=np.uint64)):016x}"
        ref_radii = rng.uniform(0.2, 0.8, 6).tolist()
        obs_value = int(ref_hex, 16)
        for bit in defect:
            obs_value ^= 1 << bit
        obs_radii = [
            min(1.0, max(0.0, affine_a[j] * ref_radii[j] + affine_b[j]
                         + float(rng.normal(0, 0.005))))
            for j in range(6)
        ]
        samples.append({"source_ref": f"cal-s{k}", "kind": "known_new",
                        "obs_hex": f"{obs_value:016x}", "obs_radii": obs_radii,
                        "ref_hex": ref_hex, "ref_radii": ref_radii})
    params = C.fit_calibration(samples)
    assert int(params["bit_mask_hex"], 16) == sum(1 << bit for bit in defect)
    assert params["hash_residual_distance"] < 0.02
    assert params["landmark_residual_mae"] < 0.03


def test_engine_scale_throughput():
    rng = random.Random(99)
    rows = [{"code": f"BIG-{i:05d}", "prototype_hex": f"{rng.getrandbits(64):016x}",
             "radial_landmarks": [rng.random() for _ in range(6)]}
            for i in range(3000)]
    index = C.index_from_rows(rows)
    obs_hex = [f"{rng.getrandbits(64):016x}" for _ in range(200)]
    obs_radii = [[rng.random() for _ in range(6)] for _ in range(200)]
    started = time.perf_counter()
    results = C.rank_observations(index, obs_hex, obs_radii)
    elapsed = time.perf_counter() - started
    assert len(results) == 200
    assert all(len(r["candidates"]) == C.TOP_K for r in results)
    assert elapsed < 10.0


def test_empty_index_is_unmatched_not_crash():
    index = C.index_from_rows([])
    results = C.rank_observations(index, ["0000000000000000"], [[0.1] * 6])
    assert results[0]["best_code"] is None
    verdict, reasons = C.decide(results[0])
    assert verdict == "unmatched"


# ---------------------------------------------------------------------------
# API + database flow
# ---------------------------------------------------------------------------

def _proto(code, hex_text, radii, *, ring=None, license_="authorised", digest=None):
    return {
        "code": code, "title": f"测试盘 {code}",
        "physical_ring": ring or f"RING-{code}",
        "license": license_, "declared_digest": digest or "d" * 64,
        "prototype_hex": hex_text, "radial_landmarks": radii,
    }


_SCENE_RNG = random.Random(2026)
TEST_PROTOS = [
    _proto("TST-P-A01", "0000000000000000", [0.10, 0.20, 0.30, 0.40, 0.50, 0.60]),
    _proto("TST-P-A02", "0000000000000007", [0.11, 0.21, 0.31, 0.41, 0.51, 0.61]),
    _proto("TST-P-A03", "deadbeefdeadbeef", [0.70, 0.10, 0.50, 0.20, 0.80, 0.30],
           ring="TST-RING-A03", digest="a" * 64),
    *[_proto(f"TST-P-F{i:02d}", f"{_SCENE_RNG.getrandbits(64):016x}",
             [_SCENE_RNG.random() for _ in range(6)]) for i in range(8)],
]
MIRROR_A03_HEX = C.mirror_hex("deadbeefdeadbeef")
MIRROR_A03_RAD = [0.30, 0.80, 0.20, 0.50, 0.10, 0.70]


def _chunk_items():
    return [
        {"observation_code": "TST-OBS-1", "item_key": "TST-IT-1",
         "physical_key": "TST-PHYS-1", "machine_id": "TST-CAM-1",
         "label_hex": MIRROR_A03_HEX, "radii": MIRROR_A03_RAD,
         "optical_ref": "TST-PHOTO-1"},
        {"observation_code": "TST-OBS-2", "item_key": "TST-IT-2",
         "physical_key": "TST-PHYS-2", "machine_id": "TST-CAM-1",
         "label_hex": "0000000000000000",
         "radii": [0.10, 0.20, 0.30, 0.40, 0.50, 0.60],
         "optical_ref": "TST-PHOTO-2"},
        {"observation_code": "TST-OBS-3", "item_key": "TST-IT-3",
         "physical_key": "TST-PHYS-3", "machine_id": "TST-CAM-1",
         "label_hex": "0123456789abcdef", "radii": [0.9, 0.8, 0.7, 0.6, 0.5, 0.4],
         "optical_ref": "TST-PHOTO-3"},
        {"observation_code": "TST-OBS-4", "item_key": "TST-IT-4",
         "physical_key": "TST-PHYS-4", "machine_id": "TST-CAM-1",
         "label_hex": "0000000000000007",
         "radii": [0.11, 0.21, 0.31, 0.41, 0.51, 0.61],
         "optical_ref": "TST-PHOTO-4"},
    ]


def test_batch_flow_idempotent_review_identity_and_sign_chain(client, tokens):
    admin_h = {"Authorization": f"Bearer {tokens['pytest_admin']}"}
    op_h = {"Authorization": f"Bearer {tokens['pytest_op']}"}
    viewer_h = {"Authorization": f"Bearer {tokens['pytest_viewer']}"}

    assert client.get("/batches").status_code == 401

    response = client.post("/accessions/bulk", headers=admin_h, json={"items": TEST_PROTOS})
    assert response.status_code == 200, response.text
    assert response.json()["inserted"] == len(TEST_PROTOS)
    # Bulk import is natural-key idempotent.
    response = client.post("/accessions/bulk", headers=admin_h, json={"items": TEST_PROTOS[:3]})
    assert response.json()["inserted"] == 0 and response.json()["existing"] == 3

    response = client.post("/devices", headers=op_h, json={
        "machine_id": "TST-CAM-1", "display_name": "测试机一", "machine_role": "field"})
    assert response.status_code == 201, response.text

    for key, code in (("TST-CAL-K1", "TST-P-A01"), ("TST-CAL-K2", "TST-P-A03")):
        proto = next(p for p in TEST_PROTOS if p["code"] == code)
        payload = {"source_ref": f"SRC-{key}", "machine_id": "TST-CAM-1",
                   "sample_key": key, "sample_kind": "known_new", "known_code": code,
                   "label_hex": proto["prototype_hex"], "radii": proto["radial_landmarks"]}
        response = client.post("/calibration-samples", headers=op_h, json=payload)
        assert response.status_code == 201, response.text
        # Retried sample ingestion returns the original row.
        replay = client.post("/calibration-samples", headers=op_h, json=payload)
        assert replay.status_code == 201 and replay.json()["created"] is False

    response = client.post("/devices/TST-CAM-1/calibrate", headers=op_h)
    assert response.status_code == 200, response.text
    assert response.json()["calibration"]["n_samples"] == 2

    batch_body = {"batch_key": "TST-B1", "title": "测试批次一",
                  "machine_id": "TST-CAM-1", "expected_items": 4}
    assert client.post("/batches", headers=op_h, json=batch_body).status_code == 201
    replay_batch = client.post("/batches", headers=op_h, json=batch_body)
    assert replay_batch.status_code == 201 and replay_batch.json()["created"] is False

    items = _chunk_items()
    response = client.post("/batches/TST-B1/observations", headers=op_h, json={"items": items})
    assert response.status_code == 201, response.text
    verdicts = {r["observation_code"]: r["verdict"] for r in response.json()["results"]}
    assert verdicts == {
        "TST-OBS-1": "matched",   # exact mirrored A03 -> reverse print resolves
        "TST-OBS-2": "review",    # A01 vs tight neighbour A02
        "TST-OBS-3": "unmatched", # random out-of-band reading
        "TST-OBS-4": "review",    # A02 vs tight neighbour A01
    }, verdicts

    # Retrying the whole chunk adds neither items nor judgements.
    replay = client.post("/batches/TST-B1/observations", headers=op_h, json={"items": items})
    assert replay.status_code == 201
    assert replay.json()["accepted_count"] == 0
    assert replay.json()["replayed_count"] == 4
    overview = client.get("/calibration/overview", headers=viewer_h).json()
    assert overview["observations"] == 4
    assert overview["matches"] == 4
    assert overview["review_open"] == 3

    review = client.get("/review-queue?status=open&limit=50", headers=viewer_h).json()
    queued = {item["observation_code"]: item for item in review["items"]}
    assert set(queued) == {"TST-OBS-2", "TST-OBS-3", "TST-OBS-4"}
    assert "same_color_near_neighbor" in queued["TST-OBS-2"]["reason_codes"]

    review_id = queued["TST-OBS-2"]["id"]
    resolved = client.post(f"/review-queue/{review_id}/resolve", headers=op_h, json={
        "resolution": "confirmed", "code": "TST-P-A01", "note": "人工核认为同色近邻母盘"})
    assert resolved.status_code == 200, resolved.text
    again = client.post(f"/review-queue/{review_id}/resolve", headers=op_h,
                        json={"resolution": "rejected"})
    assert again.status_code == 409

    # Second machine shoots the same physical disc -> identity must agree.
    assert client.post("/devices", headers=op_h, json={
        "machine_id": "TST-CAM-2", "display_name": "测试机二",
        "machine_role": "reference"}).status_code == 201
    batch2 = {"batch_key": "TST-B2", "title": "测试批次二",
              "machine_id": "TST-CAM-2", "expected_items": 1}
    assert client.post("/batches", headers=op_h, json=batch2).status_code == 201
    item5 = [{
        "observation_code": "TST-OBS-5", "item_key": "TST-IT-5",
        "physical_key": "TST-PHYS-1", "machine_id": "TST-CAM-2",
        "label_hex": MIRROR_A03_HEX, "radii": MIRROR_A03_RAD,
        "optical_ref": "TST-PHOTO-5"}]
    response = client.post("/batches/TST-B2/observations", headers=op_h, json={"items": item5})
    assert response.json()["results"][0]["verdict"] == "matched"
    client.post("/batches/TST-B1/complete", headers=op_h)
    client.post("/batches/TST-B2/complete", headers=op_h)
    identity = client.get("/identity/TST-PHYS-1", headers=viewer_h).json()
    assert identity["identity"]["consensus"] == "agreed"
    assert identity["identity"]["canonical_code"] == "TST-P-A03"

    # Confident judgement bridges into the original evidence chain.
    bridge = client.post("/observations/TST-OBS-1/bridge-evidence", headers=op_h)
    assert bridge.status_code == 201, bridge.text
    witness = client.post("/labels/TST-OBS-1/reverse-proof", headers=op_h, json={
        "physical_ring": "TST-RING-A03", "photo_ref": "TST-RINGPHOTO-1",
        "reverse_checked": True})
    assert witness.status_code == 201, witness.text
    readback_payload = {"code": "TST-RB-1", "observed_sha": "a" * 64,
                        "device_receipt": "TST-RCV-1", "write_blocked": True}
    readback = client.post("/labels/TST-OBS-1/readbacks", headers=op_h, json=readback_payload)
    assert readback.status_code == 201, readback.text
    manifest_payload = {"code": "TST-MAN-1", "readback_code": "TST-RB-1"}
    manifest = client.post("/accessions/TST-P-A03/manifests", headers=admin_h,
                           json=manifest_payload)
    assert manifest.status_code == 201, manifest.text

    # Retried receipt/manifest return the originals; no new sign-off rows.
    rb_retry = client.post("/labels/TST-OBS-1/readbacks", headers=op_h, json=readback_payload)
    assert rb_retry.status_code == 201 and rb_retry.json()["code"] == "TST-RB-1"
    man_retry = client.post("/accessions/TST-P-A03/manifests", headers=admin_h,
                            json=manifest_payload)
    assert man_retry.status_code == 201 and man_retry.json()["code"] == "TST-MAN-1"
    final_overview = client.get("/calibration/overview", headers=viewer_h).json()
    assert final_overview["readbacks"] == 1
    assert final_overview["manifests"] == 1

    # Signed list and original read-only receipt stay queryable; viewer cannot sign.
    assert client.get("/manifests/TST-MAN-1", headers=viewer_h).status_code == 200
    assert client.get("/readbacks/TST-RB-1", headers=viewer_h).status_code == 200
    forbidden = client.post("/accessions/TST-P-A03/manifests", headers=viewer_h,
                            json={"code": "TST-MAN-9", "readback_code": "TST-RB-1"})
    assert forbidden.status_code == 403


def test_worker_process_batch_task_creates_judgement(clean_db):
    from core.db import transaction
    from domain import tasks
    from psycopg.types.json import Jsonb

    with transaction() as conn:
        conn.execute(
            "INSERT INTO capture_devices(machine_id, display_name, machine_role) "
            "VALUES ('TST-JOB-M','job机','field')")
        conn.execute(
            "INSERT INTO disc_accessions(code, title, physical_ring, license, declared_digest, "
            "prototype_hex, radial_landmarks) VALUES "
            "('TST-JOB-P','job盘','TST-JOB-RING','authorised',%s,'0000000000000000',%s)",
            ("f" * 64, Jsonb([0.1, 0.2, 0.3, 0.4, 0.5, 0.6])))
        conn.execute(
            "INSERT INTO ingest_batches(batch_key, title, machine_id, created_by) "
            "VALUES ('TST-JOB-B','job批','TST-JOB-M','pytest_op')")
        conn.execute(
            "INSERT INTO batch_observations(observation_code, batch_key, item_key, machine_id, "
            "physical_key, label_hex, radii, optical_ref, created_by, compare_state) "
            "VALUES ('TST-JOB-O1','TST-JOB-B','TST-JOB-I1','TST-JOB-M','TST-JOB-PH',"
            "'0000000000000000',%s,'TST-JOB-PHOTO','pytest_op','pending')",
            (Jsonb([0.1, 0.2, 0.3, 0.4, 0.5, 0.6]),))
        result = tasks.run(conn, "process_batch", {"batch_key": "TST-JOB-B"})
    assert result["processed"] == 1
    with transaction() as conn:
        match = conn.execute(
            "SELECT verdict, best_code FROM observation_matches WHERE observation_code=%s",
            ("TST-JOB-O1",)).fetchone()
    assert match["verdict"] == "matched"
    assert match["best_code"] == "TST-JOB-P"


def test_worker_perform_one_process_batch_job_jsonb(clean_db):
    """The real worker path must serialise the task result into jobs.result."""
    from core.db import transaction
    from core.queue_worker import perform_one
    from psycopg.types.json import Jsonb

    with transaction() as conn:
        conn.execute(
            "INSERT INTO capture_devices(machine_id, display_name, machine_role) "
            "VALUES ('TST-WM','worker机','field')")
        conn.execute(
            "INSERT INTO disc_accessions(code, title, physical_ring, license, declared_digest, "
            "prototype_hex, radial_landmarks) VALUES "
            "('TST-WP','worker盘','TST-WRING','authorised',%s,'1111111111111111',%s)",
            ("e" * 64, Jsonb([0.2, 0.3, 0.4, 0.5, 0.6, 0.7])))
        conn.execute(
            "INSERT INTO ingest_batches(batch_key, title, machine_id, created_by) "
            "VALUES ('TST-WB','worker批','TST-WM','pytest_op')")
        conn.execute(
            "INSERT INTO batch_observations(observation_code, batch_key, item_key, machine_id, "
            "physical_key, label_hex, radii, optical_ref, created_by, compare_state) "
            "VALUES ('TST-WO1','TST-WB','TST-WI1','TST-WM','TST-WPH',"
            "'1111111111111111',%s,'TST-WPHOTO','pytest_op','pending')",
            (Jsonb([0.2, 0.3, 0.4, 0.5, 0.6, 0.7]),))
        conn.execute(
            "INSERT INTO jobs(kind, payload, status) VALUES ('process_batch', %s, 'queued')",
            (Jsonb({"batch_key": "TST-WB"}),))

    assert perform_one() is True

    with transaction() as conn:
        job = conn.execute("SELECT status, result, error FROM jobs ORDER BY id DESC LIMIT 1").fetchone()
        match = conn.execute(
            "SELECT verdict, best_code FROM observation_matches WHERE observation_code='TST-WO1'").fetchone()
    assert job["status"] == "succeeded", job["error"]
    assert job["result"]["processed"] == 1
    assert match["verdict"] == "matched" and match["best_code"] == "TST-WP"
