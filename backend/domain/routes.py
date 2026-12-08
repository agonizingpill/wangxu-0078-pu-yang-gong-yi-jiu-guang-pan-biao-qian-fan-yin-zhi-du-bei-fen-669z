"""Mount the optical inspection and immutable archive routes."""
from fastapi import APIRouter
from domain import archive_routes, batch_routes, optical_routes

router = APIRouter()
router.include_router(optical_routes.router)
router.include_router(archive_routes.router)
router.include_router(batch_routes.router)
