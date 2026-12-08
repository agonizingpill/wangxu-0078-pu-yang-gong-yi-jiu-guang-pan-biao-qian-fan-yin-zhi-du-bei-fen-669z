"""Calculate label nearest neighbours in the durable worker."""
from core.errors import DomainError
from domain import batch_service
from domain.inspections import calculate


def run(conn, kind, payload):
    if kind == "orient_disc_label":
        return calculate(conn, payload["code"])
    if kind == "process_batch":
        return batch_service.process_batch_job(conn, payload["batch_key"])
    raise DomainError(422, "Unknown archive label worker task")
