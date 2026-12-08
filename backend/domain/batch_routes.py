"""HTTP entry points for the two-machine, 600-reading calibration run.

These routes sit beside the original accession / label / read-back / manifest
entries and persist the same evidence tables where sign-off is concerned.
"""
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from core.access import allow
from core.db import transaction
from domain import batch_service
from domain.catalog import AccessionInput, Hash64, Hash16, Radius, Ref

router = APIRouter(tags=["Batch calibration"])


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------

class DeviceInput(BaseModel):
    machine_id: Ref
    display_name: str = Field(min_length=2, max_length=80)
    machine_role: str = Field(pattern="^(reference|field)$")


class CalibrationSampleInput(BaseModel):
    source_ref: Ref
    machine_id: Ref
    sample_key: Ref
    sample_kind: str = Field(pattern="^(known_old|known_new|paint_chip)$")
    pair_key: Ref | None = None
    known_code: Ref | None = None
    label_hex: Hash16
    radii: list[Radius] = Field(min_length=6, max_length=6)
    reference_hex: Hash16 | None = None
    reference_radii: list[Radius] | None = Field(default=None, min_length=6, max_length=6)
    note: str | None = Field(default=None, max_length=200)


class BatchCreateInput(BaseModel):
    batch_key: Ref
    title: str = Field(min_length=3, max_length=120)
    machine_id: Ref
    entry_point: str = Field(default="label_intake", pattern="^(label_intake|read_only_receipt|mixed)$")
    expected_items: int = Field(default=0, ge=0, le=100000)
    idempotency_key: str | None = Field(default=None, min_length=4, max_length=120)


class ObservationItemInput(BaseModel):
    observation_code: Ref
    item_key: Ref
    physical_key: Ref
    machine_id: Ref
    label_hex: Hash16
    radii: list[Radius] = Field(min_length=6, max_length=6)
    optical_ref: Ref
    damage_flag: bool = False
    content_sha: Hash64 | None = None
    payload: dict = Field(default_factory=dict)


class ObservationChunkInput(BaseModel):
    items: list[ObservationItemInput] = Field(min_length=1, max_length=1000)


class BulkAccessionInput(BaseModel):
    items: list[AccessionInput] = Field(min_length=1, max_length=1000)


class ReviewResolveInput(BaseModel):
    resolution: str = Field(pattern="^(confirmed|rejected)$")
    code: Ref | None = None
    note: str | None = Field(default=None, max_length=300)


# ---------------------------------------------------------------------------
# Devices and calibration
# ---------------------------------------------------------------------------

@router.post("/devices", status_code=201)
def register_device(form: DeviceInput, actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        device, created = batch_service.register_device(conn, form, actor["username"])
        return {"device": device, "created": created}


@router.get("/devices")
def list_devices(_actor=Depends(allow())):
    with transaction() as conn:
        return conn.execute(
            "SELECT machine_id, display_name, machine_role, calibration, calibrated_at, "
            "calibrated_by, created_at FROM capture_devices ORDER BY machine_id"
        ).fetchall()


@router.get("/devices/{machine_id}")
def get_device(machine_id: str, _actor=Depends(allow())):
    with transaction() as conn:
        return batch_service.get_device(conn, machine_id)


@router.post("/calibration-samples", status_code=201)
def add_sample(form: CalibrationSampleInput, actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        sample, created = batch_service.add_sample(conn, form, actor["username"])
        return {"sample": sample, "created": created}


@router.get("/calibration-samples")
def list_samples(machine_id: str | None = None, _actor=Depends(allow())):
    with transaction() as conn:
        if machine_id:
            return conn.execute(
                "SELECT * FROM calibration_samples WHERE machine_id=%s ORDER BY id", (machine_id,)
            ).fetchall()
        return conn.execute("SELECT * FROM calibration_samples ORDER BY id").fetchall()


@router.post("/devices/{machine_id}/calibrate")
def calibrate(machine_id: str, actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return {"machine_id": machine_id, "calibration": batch_service.calibrate_device(
            conn, machine_id, actor["username"])}


@router.get("/devices/{machine_id}/calibration")
def calibration_of(machine_id: str, _actor=Depends(allow())):
    with transaction() as conn:
        device = batch_service.get_device(conn, machine_id)
        return {"machine_id": machine_id, "calibrated_at": device["calibrated_at"],
                "calibration": device["calibration"]}


# ---------------------------------------------------------------------------
# Bulk prototype intake
# ---------------------------------------------------------------------------

@router.post("/accessions/bulk")
def bulk_accessions(form: BulkAccessionInput, actor=Depends(allow("admin"))):
    with transaction() as conn:
        return batch_service.bulk_accessions(conn, form.items)


# ---------------------------------------------------------------------------
# Batches and resumable idempotent intake
# ---------------------------------------------------------------------------

@router.post("/batches", status_code=201)
def create_batch(form: BatchCreateInput, actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        batch, created = batch_service.create_batch(conn, form, actor["username"])
        return {"batch": batch, "created": created}


@router.get("/batches")
def list_batches(_actor=Depends(allow())):
    with transaction() as conn:
        return batch_service.list_batches(conn)


@router.get("/batches/{batch_key}")
def get_batch(batch_key: str, _actor=Depends(allow())):
    with transaction() as conn:
        return batch_service.get_batch(conn, batch_key)


@router.post("/batches/{batch_key}/observations", status_code=201)
def upload_observations(batch_key: str, form: ObservationChunkInput,
                        actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return batch_service.ingest_chunk(conn, batch_key, form.items, actor["username"])


@router.post("/batches/{batch_key}/interrupt")
def interrupt_batch(batch_key: str, actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return batch_service.mark_interrupted(conn, batch_key, actor["username"])


@router.post("/batches/{batch_key}/resume")
def resume_batch(batch_key: str, _actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return batch_service.resume_batch(conn, batch_key)


@router.post("/batches/{batch_key}/complete")
def complete_batch(batch_key: str, actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return batch_service.complete_batch(conn, batch_key, actor["username"])


@router.post("/batches/{batch_key}/process")
def process_batch(batch_key: str, actor=Depends(allow("operator", "admin"))):
    from core.jobs import enqueue
    with transaction() as conn:
        batch_service.get_batch(conn, batch_key)
        job = enqueue(conn, "process_batch", {"batch_key": batch_key})
        return {"job": job}


@router.get("/batches/{batch_key}/observations")
def batch_observations(batch_key: str, verdict: str | None = None, machine_id: str | None = None,
                       limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
                       _actor=Depends(allow())):
    with transaction() as conn:
        return batch_service.list_observations(
            conn, batch_key, verdict=verdict, machine_id=machine_id, limit=limit, offset=offset)


# ---------------------------------------------------------------------------
# Result and identity queries (precomputed, indexed)
# ---------------------------------------------------------------------------

@router.get("/observations/{observation_code}")
def observation_detail(observation_code: str, _actor=Depends(allow())):
    with transaction() as conn:
        return batch_service.get_observation(conn, observation_code)


@router.post("/observations/{observation_code}/bridge-evidence", status_code=201)
def bridge(observation_code: str, actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        inspection = batch_service.bridge_evidence(conn, observation_code, actor["username"])
        return {"inspection_code": inspection["code"], "accession_code": inspection["accession_code"]}


@router.get("/identity/{physical_key}")
def identity_detail(physical_key: str, _actor=Depends(allow())):
    with transaction() as conn:
        return batch_service.get_identity(conn, physical_key)


@router.get("/identity")
def list_identity(consensus: str | None = None, limit: int = Query(100, ge=1, le=500),
                  offset: int = Query(0, ge=0), _actor=Depends(allow())):
    with transaction() as conn:
        return batch_service.list_identities(conn, consensus=consensus, limit=limit, offset=offset)


# ---------------------------------------------------------------------------
# Pending-review queue
# ---------------------------------------------------------------------------

@router.get("/review-queue")
def review_queue(status: str = "open", reason: str | None = None,
                 limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
                 _actor=Depends(allow())):
    with transaction() as conn:
        return batch_service.list_review(conn, status=status, reason=reason, limit=limit, offset=offset)


@router.post("/review-queue/{review_id}/resolve")
def resolve_review(review_id: int, form: ReviewResolveInput,
                   actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return batch_service.resolve_review(conn, review_id, form, actor["username"])


@router.get("/calibration/overview")
def overview(_actor=Depends(allow())):
    with transaction() as conn:
        return batch_service.overview(conn)
