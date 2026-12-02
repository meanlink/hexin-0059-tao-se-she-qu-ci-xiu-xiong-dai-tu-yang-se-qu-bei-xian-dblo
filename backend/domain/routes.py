from fastapi import APIRouter

from domain import card_routes, material_routes, reserve_routes

router = APIRouter()
router.include_router(material_routes.router)
router.include_router(card_routes.router)
router.include_router(reserve_routes.router)
