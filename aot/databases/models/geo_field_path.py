# coding=utf-8
from aot.utils.timekit import utc_now
from aot.databases import CRUDMixin
from aot.databases import set_uuid
from aot.databases.sqla import db


class GeoFieldPath(CRUDMixin, db.Model):
    """A named work path saved for one plot (drone / autonomous device coverage).

    Design notes:
    - The inputs (params + no-fly exclusions) are the source of truth. The work
      path page recomputes from them on load, so planner fixes apply to saved paths.
    - `path` is a snapshot of what the person looked at when saving. The dashboard
      map widget draws it without running the planner per request.
    - `geometry_hash` is the plot outline fingerprint at save time. When the plot
      is redrawn the path is stale: export is refused (409) and the list/widget say so.
    - Plot delete (mis-entry) deletes these rows with the plot. Ending a plot keeps
      them; succession/copy creates a new plot row and does not inherit them.

    @phase active
    @stability experimental
    @dependency GeoPlot
    """
    __tablename__ = "geo_field_path"
    __table_args__ = {'extend_existing': True}

    id = db.Column(db.Integer, unique=True, primary_key=True)
    unique_id = db.Column(db.String(36), nullable=False, unique=True,
                          default=set_uuid)

    # GeoPlot.unique_id. String reference, same convention as geo_plot_stage_event.
    plot_uuid = db.Column(db.String(36), nullable=False, index=True)

    name = db.Column(db.String(128), nullable=False)
    params = db.Column(db.JSON, nullable=False)
    exclusions = db.Column(db.JSON, nullable=True)
    geometry_hash = db.Column(db.String(32), nullable=False)
    path = db.Column(db.JSON, nullable=True)

    created_at = db.Column(db.DateTime, default=utc_now)
    updated_at = db.Column(db.DateTime, default=utc_now)
    updated_by = db.Column(db.String(64), nullable=True)

    def __repr__(self):
        return ("<GeoFieldPath(plot={s.plot_uuid!r}, name={s.name!r})>"
                .format(s=self))
