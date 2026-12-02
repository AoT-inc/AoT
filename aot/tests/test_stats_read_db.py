# coding=utf-8
"""_read_db against a real (temporary) sqlite schema."""
import sqlalchemy

from aot import config
from aot.databases.sqla import db
from aot.utils import stats


def test_read_db_on_real_schema(tmp_path, monkeypatch):
    import aot.databases.models  # noqa: F401  (register tables)
    uri = 'sqlite:///' + str(tmp_path / 'a.db')
    monkeypatch.setattr(config, 'AOT_DB_PATH', uri)
    engine = sqlalchemy.create_engine(uri)
    db.metadata.create_all(engine)
    with engine.begin() as c:
        c.execute(sqlalchemy.text(
            "INSERT INTO misc (id, timezone, stats_opt_out) VALUES (1,'Asia/Seoul',0)"))
    raw = stats._read_db(True)
    assert raw['timezone'] == 'Asia/Seoul'
    assert raw['counts']['inputs'] == {'total': 0, 'active': 0}
    assert raw['mcp_calls'] == {} and raw['failed_jobs'] == 0
    assert raw['stats_opt_out'] is False
