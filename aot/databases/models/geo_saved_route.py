# coding=utf-8
"""지도 경로 즐겨찾기 — 사람이 지도에 만든 길(또는 AI 가 그린 길)을 이름 붙여 담아 둔 것.

- 들르는 곳을 차례대로(이름·위도·경도)와 이동 방법(`car`·`walk`)만 담는다. 길의 선(geometry)은 담지 않고
  꺼낼 때 다시 구한다(도로가 바뀌어도 옛 선이 남지 않는다, 사용자 결정 2026-12-17).
- 보이는 범위는 장소 즐겨찾기(`geo_favorite`)와 같다: `shared` 가 거짓이면 담은 사람(`created_by`)만 보고 고친다.
- 담기·고치기·목록은 `aot_flask/geo/geo_saved_routes.py` 한 곳이다.

@phase active
@stability experimental
"""
import time

from aot.databases.sqla import db
from aot.databases import CRUDMixin


class GeoSavedRoute(CRUDMixin, db.Model):
    __tablename__ = 'geo_saved_route'
    __table_args__ = {'extend_existing': True}

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    name = db.Column(db.String(80), nullable=False)
    points = db.Column(db.Text, nullable=False)                     # JSON [{name, lat, lng}, ...] 들르는 차례
    mode = db.Column(db.String(16), nullable=False, default='car')  # car | walk
    created_by = db.Column(db.String(64), nullable=True)            # 담은 사용자 이름
    shared = db.Column(db.Boolean, nullable=False, default=True)    # 거짓이면 담은 사람만 본다
    sort_order = db.Column(db.Float, nullable=False, default=0.0)   # 작을수록 위. 담을 때 맨 아래(최대+1)
    created_at = db.Column(db.Float, nullable=False, default=time.time)
