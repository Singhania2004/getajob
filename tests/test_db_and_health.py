from sqlalchemy import inspect

from getajob.core.db import AppMeta, make_engine, make_session_factory, migrate
from getajob.core.health import check_health


def test_health_before_init_is_degraded(settings):
    report = check_health(settings)
    assert report["status"] == "degraded"
    assert report["database"]["reachable"] is True
    assert report["database"]["migrated"] is False


def test_migrate_creates_schema_and_is_idempotent(settings):
    migrate(settings)
    migrate(settings)  # second run is a no-op
    engine = make_engine(settings)
    assert {"alembic_version", "app_meta"} <= set(inspect(engine).get_table_names())

    with make_session_factory(engine)() as session:
        session.add(AppMeta(key="k", value="v"))
        session.commit()
        assert session.get(AppMeta, "k").value == "v"
    engine.dispose()

    report = check_health(settings)
    assert report["status"] == "ok"
    assert report["data_dir"] == str(settings.data_dir)
