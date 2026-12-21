"""
`GET /hq/colors` — the palette the client offers when picking a profile colour.

The device requested this during profile creation and got a 501, which is why
the colour picker had nothing to show. No capture of the response exists, so the
shape here is inferred from how the client uses colours elsewhere (a bare hex
string on `category.color`) and the palette is taken from the pastel values
observed in the device UI.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from ..auth import current_frame
from ..jsonapi import document, resource
from ..models import Frame

router = APIRouter(prefix="/hq")

# Sampled from the device UI's profile swatches.
PALETTE = [
    "#0E4C63", "#1B7EC4", "#4FC3D9", "#7FD4E8", "#A8DDD5",
    "#8E5FA8", "#C9A6E0", "#1F7A6B", "#2E8B57", "#A8D96B",
    "#E8A33D", "#F0B37E", "#E2725B", "#DE85A2", "#F3B0C4",
]


@router.get("/colors")
async def list_colors(frame: Frame = Depends(current_frame)):
    return document([
        resource("color", i + 1, {"hex": hex_, "position": i})
        for i, hex_ in enumerate(PALETTE)
    ])
