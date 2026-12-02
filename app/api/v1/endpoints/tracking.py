"""Open and click tracking for outreach emails.
A 1x1 pixel fires on open; links redirect through here to record clicks."""
import base64

from fastapi import APIRouter
from fastapi.responses import RedirectResponse, Response

from app.db.supabase import get_supabase

router = APIRouter()

# 1×1 transparent GIF
_PIXEL = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")
# bounced only outranks delivered: a real open before an NDR arrives still wins
_PRIORITY = {"delivered": 1, "bounced": 2, "opened": 3, "clicked": 4}


def _upgrade(contact_id: str, status: str) -> None:
    try:
        db = get_supabase()
        row = db.table("prospect_contacts").select("mail_status").eq("id", contact_id).maybe_single().execute()
        if not row or not row.data:
            return
        current = (row.data.get("mail_status") or "")
        if _PRIORITY.get(status, 0) > _PRIORITY.get(current, 0):
            db.table("prospect_contacts").update({"mail_status": status}).eq("id", contact_id).execute()
    except Exception:
        pass  # never break email rendering over a tracking failure


@router.get("/track/open/{contact_id}", include_in_schema=False)
def track_open(contact_id: str):
    _upgrade(contact_id, "opened")
    return Response(content=_PIXEL, media_type="image/gif",
                    headers={"Cache-Control": "no-store, no-cache"})


@router.get("/track/click/{contact_id}", include_in_schema=False)
def track_click(contact_id: str, u: str = ""):
    _upgrade(contact_id, "clicked")
    if u.startswith(("http://", "https://")):
        return RedirectResponse(url=u, status_code=302)
    return Response(status_code=204)
