"""Admin side of the prepared-region cache: dashboard card data and "Clear cache".

Intended location: qdvc_tileserver/region_admin.py. In admin.py (module level, like the
other admin routes; the existing _guard() already enforces login and the CSRF token):

    from . import region_admin

    @bp.post("/regions/clear")
    def clear_region_cache():
        return region_admin.clear(current_app.extensions["qdvc"].get("regions"))

and in dashboard(), pass ``**region_admin.card_context(current_app.extensions["qdvc"].get("regions"))``
to render_template, then include admin_card.html in dashboard.html.
"""

from __future__ import annotations

from typing import Any, Optional

from flask import flash, redirect, request, url_for


def card_context(cache: Optional[Any]) -> dict:
    if cache is None:
        return {"regions_enabled": False, "region_entries": [], "region_bytes": 0}
    entries = cache.entries()
    return {"regions_enabled": True, "region_entries": entries,
            "region_bytes": sum(e["bytes"] or 0 for e in entries),
            "region_cache_days": cache.cache_days, "region_cache_dir": cache.root}


def clear(cache: Optional[Any]):
    if cache is None:
        flash("Offline regions are switched off.", "error")
    elif request.form.get("confirm") != "yes":
        flash("Tick the box to confirm clearing the region cache.", "error")
    else:
        removed = cache.clear()
        flash("Removed %d prepared region%s. Clients that ask for them again wait while they are "
              "prepared again; downloads already running finish normally."
              % (removed, "" if removed == 1 else "s"), "ok")
    return redirect(url_for("admin.dashboard") + "#regions")
