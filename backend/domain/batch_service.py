"""Scale batch intake, calibrated comparison, pending review and identity reconciliation.

Every mutating operation is natural-key idempotent:

* ``ingest_batches.batch_key``      -> the same batch is resumed, never duplicated
* ``batch_observations (batch_key, item_key)`` -> a retried item returns its row
* ``observation_matches`` PK        -> each reading is compared/judged at most once
* ``review_queue.observation_code`` -> each ambiguous reading is queued once

Retries therefore never add comparisons, verdicts or sign-offs.
"""
from __future__ import annotations

import json
from typing import Any

from psycopg.types.json import Jsonb

from core.errors import DomainError
from domain import calibration
from domain.catalog import accession as get_accession

VERDICTS = ("matched", "review", "unmatched")


# ---------------------------------------------------------------------------
# Devices and calibration
# ---------------------------------------------------------------------------

def get_device(conn, machine_id: str, *, lock: bool = False) -> dict[str, Any]:
    sql = "SELECT * FROM capture_devices WHERE machine_id=%s"
    if lock:
        sql += " FOR UPDATE"
    row = conn.execute(sql, (machine_id,)).fetchone()
    if row is None:
        raise DomainError(404, f"Capture device {machine_id} is not registered")
    return row


def register_device(conn, form, actor: str) -> tuple[dict[str, Any], bool]:
    existing = conn.execute(
        "SELECT * FROM capture_devices WHERE machine_id=%s", (form.machine_id,)
    ).fetchone()
    if existing is not None:
        return existing, False
    row = conn.execute(
        "INSERT INTO capture_devices(machine_id, display_name, machine_role, calibrated_by) "
        "VALUES (%s,%s,%s,%s) RETURNING *",
        (form.machine_id, form.display_name, form.machine_role, actor),
    ).fetchone()
    return row, True


def add_sample(conn, form, actor: str) -> tuple[dict[str, Any], bool]:
    get_device(conn, form.machine_id)
    existing = conn.execute(
        "SELECT * FROM calibration_samples WHERE source_ref=%s", (form.source_ref,)
    ).fetchone()
    if existing is not None:
        return existing, False
    row = conn.execute(
        "INSERT INTO calibration_samples(source_ref, machine_id, sample_key, sample_kind, pair_key, "
        "known_code, label_hex, radii, reference_hex, reference_radii, note, received_by) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
        (form.source_ref, form.machine_id, form.sample_key, form.sample_kind, form.pair_key,
         form.known_code, form.label_hex, Jsonb(list(form.radii)), form.reference_hex,
         Jsonb(list(form.reference_radii)) if form.reference_radii is not None else None,
         form.note, actor),
    ).fetchone()
    return row, True


def _sample_pairs(conn, machine_id: str) -> list[dict[str, Any]]:
    samples = conn.execute(
        "SELECT * FROM calibration_samples WHERE machine_id=%s ORDER BY id", (machine_id,)
    ).fetchall()
    pairs = []
    for sample in samples:
        if sample["known_code"]:
            proto = conn.execute(
                "SELECT prototype_hex, radial_landmarks FROM disc_accessions WHERE code=%s",
                (sample["known_code"],),
            ).fetchone()
            if proto is None:
                raise DomainError(422, f"Calibration known disc {sample['known_code']} has no prototype")
            ref_hex = proto["prototype_hex"]
            ref_radii = list(proto["radial_landmarks"])
        elif sample["reference_hex"] and sample["reference_radii"] is not None:
            ref_hex = sample["reference_hex"]
            ref_radii = list(sample["reference_radii"])
        else:
            raise DomainError(
                422,
                f"Calibration sample {sample['source_ref']} needs a known_code or reference features",
            )
        pairs.append({
            "source_ref": sample["source_ref"],
            "kind": sample["sample_kind"],
            "obs_hex": sample["label_hex"],
            "obs_radii": list(sample["radii"]),
            "ref_hex": ref_hex,
            "ref_radii": ref_radii,
        })
    return pairs


def calibrate_device(conn, machine_id: str, actor: str) -> dict[str, Any]:
    get_device(conn, machine_id, lock=True)
    pairs = _sample_pairs(conn, machine_id)
    if not pairs:
        raise DomainError(409, f"Machine {machine_id} has no calibration samples")
    params = calibration.fit_calibration(pairs, actor=actor)
    conn.execute(
        "UPDATE capture_devices SET calibration=%s, calibrated_at=now(), calibrated_by=%s "
        "WHERE machine_id=%s",
        (Jsonb(params), actor, machine_id),
    )
    return params


# ---------------------------------------------------------------------------
# Bulk prototype accession (the original-label intake entry at scale)
# ---------------------------------------------------------------------------

def bulk_accessions(conn, items: list) -> dict[str, int]:
    inserted = 0
    existing = 0
    for form in items:
        row = conn.execute(
            "INSERT INTO disc_accessions(code, title, physical_ring, license, declared_digest, "
            "prototype_hex, radial_landmarks) VALUES (%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (code) DO NOTHING RETURNING code",
            (form.code, form.title, form.physical_ring, form.license.value, form.declared_digest,
             form.prototype_hex, Jsonb(list(form.radial_landmarks))),
        ).fetchone()
        if row is None:
            existing += 1
        else:
            inserted += 1
    return {"received": len(items), "inserted": inserted, "existing": existing}


# ---------------------------------------------------------------------------
# Batches and idempotent item intake
# ---------------------------------------------------------------------------

def create_batch(conn, form, actor: str) -> tuple[dict[str, Any], bool]:
    existing = conn.execute(
        "SELECT * FROM ingest_batches WHERE batch_key=%s", (form.batch_key,)
    ).fetchone()
    if existing is not None:
        return existing, False
    get_device(conn, form.machine_id)
    row = conn.execute(
        "INSERT INTO ingest_batches(batch_key, title, machine_id, entry_point, expected_items, "
        "idempotency_key, created_by, status) VALUES (%s,%s,%s,%s,%s,%s,%s,'receiving') "
        "RETURNING *",
        (form.batch_key, form.title, form.machine_id, form.entry_point, form.expected_items,
         form.idempotency_key, actor),
    ).fetchone()
    return row, True


def get_batch(conn, batch_key: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM ingest_batches WHERE batch_key=%s", (batch_key,)).fetchone()
    if row is None:
        raise DomainError(404, "Ingest batch not found")
    return row


def mark_interrupted(conn, batch_key: str, actor: str) -> dict[str, Any]:
    get_batch(conn, batch_key)
    row = conn.execute(
        "UPDATE ingest_batches SET status='interrupted', updated_at=now() WHERE batch_key=%s "
        "RETURNING *",
        (batch_key,),
    ).fetchone()
    return row


def resume_batch(conn, batch_key: str) -> dict[str, Any]:
    batch = get_batch(conn, batch_key)
    keys = [r["item_key"] for r in conn.execute(
        "SELECT item_key FROM batch_observations WHERE batch_key=%s ORDER BY id", (batch_key,)
    ).fetchall()]
    if batch["status"] == "interrupted":
        conn.execute(
            "UPDATE ingest_batches SET status='receiving', updated_at=now() WHERE batch_key=%s",
            (batch_key,),
        )
        batch = get_batch(conn, batch_key)
    return {"batch": batch, "received_item_keys": keys, "received_count": len(keys)}


def _recompute_counters(conn, batch_key: str) -> dict[str, Any]:
    row = conn.execute(
        "UPDATE ingest_batches b SET "
        "received_items=(SELECT count(*) FROM batch_observations o WHERE o.batch_key=b.batch_key), "
        "matched_items=(SELECT count(*) FROM batch_observations o JOIN observation_matches m "
        "  ON m.observation_code=o.observation_code WHERE o.batch_key=b.batch_key AND m.verdict='matched'), "
        "review_items=(SELECT count(*) FROM batch_observations o JOIN observation_matches m "
        "  ON m.observation_code=o.observation_code WHERE o.batch_key=b.batch_key AND m.verdict='review'), "
        "unmatched_items=(SELECT count(*) FROM batch_observations o JOIN observation_matches m "
        "  ON m.observation_code=o.observation_code WHERE o.batch_key=b.batch_key AND m.verdict='unmatched'), "
        "updated_at=now() WHERE b.batch_key=%s RETURNING *",
        (batch_key,),
    ).fetchone()
    return row


def _queue_review(conn, obs: dict[str, Any], match: dict[str, Any], reasons: list[str],
                   extra_reasons: list[str] | None = None) -> None:
    codes = list(reasons)
    if extra_reasons:
        for code in extra_reasons:
            if code not in codes:
                codes.append(code)
    conn.execute(
        "INSERT INTO review_queue(observation_code, batch_key, machine_id, physical_key, "
        "reason_codes, proposed_code, proposed_orientation, best_distance, margin, status) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'open') "
        "ON CONFLICT (observation_code) DO NOTHING",
        (obs["observation_code"], obs["batch_key"], obs["machine_id"], obs["physical_key"],
         Jsonb(codes), match["best_code"], match["best_orientation"],
         match["best_distance"], match["margin"]),
    )


def process_new_observations(conn, obs_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compare and judge observations that do not yet have a match row.

    Safe to call repeatedly: rows with an existing ``observation_matches`` are
    returned untouched and no second comparison is created.
    """
    if not obs_rows:
        return []
    pending = []
    for obs in obs_rows:
        existing_match = conn.execute(
            "SELECT observation_code FROM observation_matches WHERE observation_code=%s",
            (obs["observation_code"],),
        ).fetchone()
        if existing_match is None:
            pending.append(obs)

    results_by_code: dict[str, dict[str, Any]] = {}
    if pending:
        batch_key = pending[0]["batch_key"]
        batch = get_batch(conn, batch_key)
        device = get_device(conn, batch["machine_id"])
        params = device["calibration"] or {}
        index = calibration.load_index(conn)
        digest = calibration.calibration_digest(params, index.inventory_digest)

        ranked = calibration.rank_observations(
            index,
            [o["label_hex"] for o in pending],
            [list(o["radii"]) for o in pending],
            params=params,
        )
        for obs, ranked_row in zip(pending, ranked, strict=True):
            verdict, reasons = calibration.decide(ranked_row, damage_flag=bool(obs["damage_flag"]))
            match_row = conn.execute(
                "INSERT INTO observation_matches(observation_code, engine_version, calibration_digest, "
                "calibrated_hex, calibrated_radii, best_code, best_orientation, best_distance, margin, "
                "cross_code_gap, verdict, reason_codes, candidates) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
                (obs["observation_code"], calibration.ENGINE_VERSION, digest,
                 ranked_row["calibrated_hex"], Jsonb(ranked_row["calibrated_radii"]),
                 ranked_row["best_code"], ranked_row["best_orientation"],
                 float(ranked_row["best_distance"]), float(ranked_row["margin"]),
                 float(ranked_row["cross_code_gap"]) if ranked_row["cross_code_gap"] is not None else None,
                 verdict, Jsonb(reasons), Jsonb(ranked_row["candidates"])),
            ).fetchone()
            conn.execute(
                "UPDATE batch_observations SET compare_state='done', updated_at=now() "
                "WHERE observation_code=%s",
                (obs["observation_code"],),
            )
            if verdict in ("review", "unmatched"):
                _queue_review(conn, obs, match_row, reasons)
            results_by_code[obs["observation_code"]] = {
                "observation_code": obs["observation_code"],
                "verdict": verdict,
                "reasons": reasons,
                "best_code": ranked_row["best_code"],
                "best_orientation": ranked_row["best_orientation"],
                "best_distance": round(float(ranked_row["best_distance"]), 6),
                "margin": round(float(ranked_row["margin"]), 6),
                "cross_code_gap": round(float(ranked_row["cross_code_gap"]), 6)
                if ranked_row["cross_code_gap"] is not None else None,
            }

    # Attach already-existing judgements for replays.
    for obs in obs_rows:
        if obs["observation_code"] not in results_by_code:
            row = conn.execute(
                "SELECT observation_code, verdict, reason_codes, best_code, best_orientation, "
                "best_distance, margin, cross_code_gap FROM observation_matches "
                "WHERE observation_code=%s",
                (obs["observation_code"],),
            ).fetchone()
            if row is not None:
                results_by_code[obs["observation_code"]] = {
                    "observation_code": row["observation_code"],
                    "verdict": row["verdict"],
                    "reasons": list(row["reason_codes"]),
                    "best_code": row["best_code"],
                    "best_orientation": row["best_orientation"],
                    "best_distance": float(row["best_distance"]),
                    "margin": float(row["margin"]),
                    "cross_code_gap": float(row["cross_code_gap"]) if row["cross_code_gap"] is not None else None,
                    "replayed": True,
                }
    return [results_by_code[o["observation_code"]] for o in obs_rows]


def ingest_chunk(conn, batch_key: str, items: list, actor: str) -> dict[str, Any]:
    batch = get_batch(conn, batch_key)
    conn.execute("SELECT batch_key FROM ingest_batches WHERE batch_key=%s FOR UPDATE", (batch_key,))
    if batch["status"] == "closed":
        raise DomainError(409, "Batch is closed; resume it before adding items")

    accepted: list[str] = []
    replayed: list[str] = []
    new_rows: list[dict[str, Any]] = []
    for form in items:
        if form.machine_id != batch["machine_id"]:
            raise DomainError(
                422,
                f"Item machine {form.machine_id} does not match batch machine {batch['machine_id']}",
            )
        existing_item = conn.execute(
            "SELECT * FROM batch_observations WHERE batch_key=%s AND item_key=%s",
            (batch_key, form.item_key),
        ).fetchone()
        if existing_item is not None:
            same = (
                existing_item["observation_code"] == form.observation_code
                and existing_item["machine_id"] == form.machine_id
                and existing_item["physical_key"] == form.physical_key
                and existing_item["label_hex"] == form.label_hex
                and [float(v) for v in existing_item["radii"]] == [float(v) for v in form.radii]
                and existing_item["optical_ref"] == form.optical_ref
                and bool(existing_item["damage_flag"]) == bool(form.damage_flag)
                and (existing_item["content_sha"] or None) == (form.content_sha or None)
            )
            if not same:
                raise DomainError(
                    409,
                    f"Item key {form.item_key} was already received with different content; "
                    "retries must reuse the identical payload",
                )
            replayed.append(form.item_key)
            continue

        try:
            row = conn.execute(
                "INSERT INTO batch_observations(observation_code, batch_key, item_key, machine_id, "
                "physical_key, label_hex, radii, optical_ref, damage_flag, content_sha, payload, created_by) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
                (form.observation_code, batch_key, form.item_key, form.machine_id, form.physical_key,
                 form.label_hex, Jsonb(list(form.radii)), form.optical_ref, form.damage_flag,
                 form.content_sha, Jsonb(form.payload or {}), actor),
            ).fetchone()
        except Exception as exc:  # unique violation on observation_code/optical_ref
            from psycopg.errors import UniqueViolation
            if isinstance(exc, UniqueViolation):
                raise DomainError(409, "Reading identity (observation_code/optical_ref) already exists") from None
            raise
        accepted.append(form.item_key)
        new_rows.append(row)

    results = process_new_observations(conn, new_rows)
    affected_physical = {r["physical_key"] for r in new_rows}
    for physical_key in affected_physical:
        reconcile_physical(conn, physical_key)
    counters = _recompute_counters(conn, batch_key)
    return {
        "batch_key": batch_key,
        "accepted_item_keys": accepted,
        "replayed_item_keys": replayed,
        "accepted_count": len(accepted),
        "replayed_count": len(replayed),
        "results": results,
        "counters": {k: counters[k] for k in (
            "received_items", "matched_items", "review_items", "unmatched_items", "status")},
    }


def process_batch_job(conn, batch_key: str) -> dict[str, Any]:
    """Worker entry: compare every still-pending observation of a batch."""
    get_batch(conn, batch_key)
    pending = conn.execute(
        "SELECT * FROM batch_observations WHERE batch_key=%s AND compare_state='pending' ORDER BY id",
        (batch_key,),
    ).fetchall()
    results = process_new_observations(conn, pending)
    for physical_key in {r["physical_key"] for r in pending}:
        reconcile_physical(conn, physical_key)
    row = _recompute_counters(conn, batch_key)
    # JSON-safe payload for the jobs.result jsonb column (no datetime rows).
    counters = {
        key: row[key] for key in (
            "batch_key", "status", "expected_items", "received_items",
            "matched_items", "review_items", "unmatched_items")
    }
    return {"batch_key": batch_key, "processed": len(results), "counters": counters}


# ---------------------------------------------------------------------------
# Cross-machine physical identity reconciliation
# ---------------------------------------------------------------------------

def reconcile_physical(conn, physical_key: str) -> dict[str, Any]:
    obs_rows = conn.execute(
        "SELECT o.*, m.verdict AS verdict, m.best_code AS best_code, m.best_orientation AS best_orientation, "
        "m.margin AS margin, m.best_distance AS best_distance "
        "FROM batch_observations o LEFT JOIN observation_matches m "
        "ON m.observation_code=o.observation_code WHERE o.physical_key=%s ORDER BY o.machine_id, o.id",
        (physical_key,),
    ).fetchall()

    readings: dict[str, Any] = {}
    matched_codes: set[str] = set()
    has_review = False
    all_matched = bool(obs_rows)
    for obs in obs_rows:
        readings[obs["machine_id"]] = {
            "observation_code": obs["observation_code"],
            "batch_key": obs["batch_key"],
            "verdict": obs["verdict"],
            "best_code": obs["best_code"],
            "best_orientation": obs["best_orientation"],
            "best_distance": float(obs["best_distance"]) if obs["best_distance"] is not None else None,
            "margin": float(obs["margin"]) if obs["margin"] is not None else None,
        }
        if obs["verdict"] == "matched" and obs["best_code"]:
            matched_codes.add(obs["best_code"])
        else:
            all_matched = False
            if obs["verdict"] == "review":
                has_review = True

    if all_matched and len(matched_codes) == 1:
        consensus = "agreed"
        canonical = next(iter(matched_codes))
    elif len(matched_codes) > 1:
        consensus = "conflict"
        canonical = None
        # Any matched reading that disagrees with the others enters 待核.
        for obs in obs_rows:
            if obs["verdict"] == "matched":
                other_codes = matched_codes - {obs["best_code"]}
                if other_codes:
                    match = conn.execute(
                        "SELECT * FROM observation_matches WHERE observation_code=%s",
                        (obs["observation_code"],),
                    ).fetchone()
                    _queue_review(conn, obs, match, [], extra_reasons=[calibration.REASON_CROSS_MACHINE])
    elif len(matched_codes) == 1:
        # One machine is confident; the other is still ambiguous/missing.
        consensus = "pending"
        canonical = next(iter(matched_codes))
    elif has_review:
        # Both machines (or the only readings) are blocked on human review:
        # reverse-print / same-colour neighbours that cannot be separated.
        consensus = "pending"
        canonical = None
    else:
        # No candidate survived the acceptance band on any machine.
        consensus = "unresolved"
        canonical = None

    row = conn.execute(
        "INSERT INTO physical_identity(physical_key, canonical_code, consensus, readings, updated_at) "
        "VALUES (%s,%s,%s,%s,now()) ON CONFLICT (physical_key) DO UPDATE SET "
        "canonical_code=EXCLUDED.canonical_code, consensus=EXCLUDED.consensus, "
        "readings=EXCLUDED.readings, updated_at=now() RETURNING *",
        (physical_key, canonical, consensus, Jsonb(readings)),
    ).fetchone()
    return row


def complete_batch(conn, batch_key: str, actor: str) -> dict[str, Any]:
    get_batch(conn, batch_key)
    keys = [r["physical_key"] for r in conn.execute(
        "SELECT DISTINCT physical_key FROM batch_observations WHERE batch_key=%s", (batch_key,)
    ).fetchall()]
    for key in keys:
        reconcile_physical(conn, key)
    row = conn.execute(
        "UPDATE ingest_batches SET status='complete', completed_at=now(), updated_at=now() "
        "WHERE batch_key=%s RETURNING *",
        (batch_key,),
    ).fetchone()
    _recompute_counters(conn, batch_key)
    return row


# ---------------------------------------------------------------------------
# Query surfaces (precomputed results -> fast 2.5s SLA)
# ---------------------------------------------------------------------------

def list_batches(conn) -> list[dict[str, Any]]:
    return conn.execute(
        "SELECT b.*, d.display_name AS machine_name FROM ingest_batches b "
        "JOIN capture_devices d ON d.machine_id=b.machine_id ORDER BY b.created_at, b.batch_key"
    ).fetchall()


def list_observations(conn, batch_key: str, *, verdict: str | None = None,
                      machine_id: str | None = None, limit: int = 100, offset: int = 0) -> dict[str, Any]:
    get_batch(conn, batch_key)
    where = ["o.batch_key=%s"]
    params: list[Any] = [batch_key]
    if verdict:
        where.append("m.verdict=%s")
        params.append(verdict)
    if machine_id:
        where.append("o.machine_id=%s")
        params.append(machine_id)
    where_sql = " AND ".join(where)
    total = conn.execute(
        f"SELECT count(*) AS n FROM batch_observations o LEFT JOIN observation_matches m "
        f"ON m.observation_code=o.observation_code WHERE {where_sql}", params
    ).fetchone()["n"]
    rows = conn.execute(
        f"SELECT o.observation_code, o.item_key, o.physical_key, o.machine_id, o.label_hex, o.radii, "
        f"o.optical_ref, o.damage_flag, o.compare_state, o.created_at, "
        f"m.verdict, m.best_code, m.best_orientation, m.best_distance, m.margin, m.cross_code_gap, "
        f"m.reason_codes, m.engine_version, m.computed_at, "
        f"(SELECT r.status FROM review_queue r WHERE r.observation_code=o.observation_code) AS review_status "
        f"FROM batch_observations o LEFT JOIN observation_matches m "
        f"ON m.observation_code=o.observation_code WHERE {where_sql} "
        f"ORDER BY o.id LIMIT %s OFFSET %s",
        [*params, limit, offset],
    ).fetchall()
    return {"total": total, "limit": limit, "offset": offset, "items": rows}


def get_observation(conn, observation_code: str) -> dict[str, Any]:
    obs = conn.execute(
        "SELECT * FROM batch_observations WHERE observation_code=%s", (observation_code,)
    ).fetchone()
    if obs is None:
        raise DomainError(404, "Batch observation not found")
    match = conn.execute(
        "SELECT * FROM observation_matches WHERE observation_code=%s", (observation_code,)
    ).fetchone()
    review = conn.execute(
        "SELECT * FROM review_queue WHERE observation_code=%s", (observation_code,)
    ).fetchone()
    identity = conn.execute(
        "SELECT * FROM physical_identity WHERE physical_key=%s", (obs["physical_key"],)
    ).fetchone()
    return {"observation": obs, "match": match, "review": review, "identity": identity}


def get_identity(conn, physical_key: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM physical_identity WHERE physical_key=%s", (physical_key,)
    ).fetchone()
    if row is None:
        raise DomainError(404, "Physical identity not found")
    observations = conn.execute(
        "SELECT o.observation_code, o.batch_key, o.machine_id, o.label_hex, o.damage_flag, "
        "m.verdict, m.best_code, m.best_orientation, m.best_distance, m.margin, m.reason_codes, "
        "r.status AS review_status "
        "FROM batch_observations o LEFT JOIN observation_matches m "
        "ON m.observation_code=o.observation_code "
        "LEFT JOIN review_queue r ON r.observation_code=o.observation_code "
        "WHERE o.physical_key=%s ORDER BY o.machine_id",
        (physical_key,),
    ).fetchall()
    return {"identity": row, "observations": observations}


def list_identities(conn, *, consensus: str | None = None, limit: int = 100, offset: int = 0) -> dict[str, Any]:
    where = ""
    params: list[Any] = []
    if consensus:
        where = "WHERE consensus=%s"
        params.append(consensus)
    total = conn.execute(f"SELECT count(*) AS n FROM physical_identity {where}", params).fetchone()["n"]
    rows = conn.execute(
        f"SELECT * FROM physical_identity {where} ORDER BY physical_key LIMIT %s OFFSET %s",
        [*params, limit, offset],
    ).fetchall()
    return {"total": total, "limit": limit, "offset": offset, "items": rows}


def list_review(conn, *, status: str = "open", reason: str | None = None,
                limit: int = 100, offset: int = 0) -> dict[str, Any]:
    where = []
    params: list[Any] = []
    if status in ("open", "confirmed", "rejected"):
        where.append("r.status=%s")
        params.append(status)
    if reason:
        where.append("r.reason_codes @> %s::jsonb")
        params.append(json.dumps([reason]))
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    total = conn.execute(f"SELECT count(*) AS n FROM review_queue r {where_sql}", params).fetchone()["n"]
    rows = conn.execute(
        f"SELECT r.*, b.title AS batch_title FROM review_queue r "
        f"JOIN ingest_batches b ON b.batch_key=r.batch_key {where_sql} "
        f"ORDER BY r.id LIMIT %s OFFSET %s",
        [*params, limit, offset],
    ).fetchall()
    return {"total": total, "limit": limit, "offset": offset, "items": rows}


def resolve_review(conn, review_id: int, form, actor: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM review_queue WHERE id=%s FOR UPDATE", (review_id,)).fetchone()
    if row is None:
        raise DomainError(404, "Review item not found")
    if row["status"] != "open":
        raise DomainError(409, f"Review item already {row['status']}")
    if form.resolution == "confirmed":
        if not form.code:
            raise DomainError(422, "Confirming a review item requires the verified accession code")
        get_accession(conn, form.code)
        resolution_code = form.code
    else:
        resolution_code = None
    updated = conn.execute(
        "UPDATE review_queue SET status=%s, resolution_code=%s, resolution_note=%s, "
        "resolved_by=%s, resolved_at=now() WHERE id=%s RETURNING *",
        (form.resolution, resolution_code, form.note, actor, review_id),
    ).fetchone()
    if resolution_code and row["physical_key"]:
        conn.execute(
            "UPDATE physical_identity SET canonical_code=%s, updated_at=now() WHERE physical_key=%s",
            (resolution_code, row["physical_key"]),
        )
    return updated


def overview(conn) -> dict[str, Any]:
    def scalar(sql: str, params: tuple = ()) -> int:
        return conn.execute(sql, params).fetchone()["n"]
    return {
        "devices": scalar("SELECT count(*) n FROM capture_devices"),
        "calibrated_devices": scalar(
            "SELECT count(*) n FROM capture_devices WHERE calibrated_at IS NOT NULL"),
        "prototypes": scalar("SELECT count(*) n FROM disc_accessions"),
        "batches": scalar("SELECT count(*) n FROM ingest_batches"),
        "observations": scalar("SELECT count(*) n FROM batch_observations"),
        "matches": scalar("SELECT count(*) n FROM observation_matches"),
        "verdicts": {
            v: scalar("SELECT count(*) n FROM observation_matches WHERE verdict=%s", (v,))
            for v in VERDICTS
        },
        "review_open": scalar("SELECT count(*) n FROM review_queue WHERE status='open'"),
        "review_resolved": scalar("SELECT count(*) n FROM review_queue WHERE status<>'open'"),
        "identity_consensus": {
            c: scalar("SELECT count(*) n FROM physical_identity WHERE consensus=%s", (c,))
            for c in ("agreed", "conflict", "pending", "unresolved")
        },
        "readbacks": scalar("SELECT count(*) n FROM immutable_readbacks"),
        "manifests": scalar("SELECT count(*) n FROM archive_manifests"),
    }


# ---------------------------------------------------------------------------
# Bridge a confident batch judgement into the original evidence chain
# (label_inspections -> label_predictions -> reverse witness -> readback -> manifest)
# ---------------------------------------------------------------------------

def bridge_evidence(conn, observation_code: str, actor: str) -> dict[str, Any]:
    obs = conn.execute(
        "SELECT * FROM batch_observations WHERE observation_code=%s", (observation_code,)
    ).fetchone()
    if obs is None:
        raise DomainError(404, "Batch observation not found")
    match = conn.execute(
        "SELECT * FROM observation_matches WHERE observation_code=%s", (observation_code,)
    ).fetchone()
    if match is None:
        raise DomainError(409, "Observation has no comparison judgement yet")
    if match["verdict"] != "matched":
        raise DomainError(409, "Only auto-matched observations can enter the sign-off evidence chain")

    inspection = conn.execute(
        "INSERT INTO label_inspections(code, accession_code, label_hex, radii, optical_ref, collected_by) "
        "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (code) DO UPDATE SET code=EXCLUDED.code "
        "RETURNING *",
        (observation_code, match["best_code"], obs["label_hex"], Jsonb(list(obs["radii"])),
         obs["optical_ref"], actor),
    ).fetchone()
    conn.execute(
        "INSERT INTO label_predictions(inspection_code, nearest_accession, orientation, score, margin, "
        "candidates, reference_digest) VALUES (%s,%s,%s,%s,%s,%s,%s) "
        "ON CONFLICT (inspection_code) DO UPDATE SET inspection_code=EXCLUDED.inspection_code "
        "RETURNING *",
        (observation_code, match["best_code"], match["best_orientation"], float(match["best_distance"]),
         float(match["margin"]), Jsonb(match["candidates"]), match["calibration_digest"]),
    ).fetchone()
    return inspection
