from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.cameras.service import CameraService
from app.health import registry


def test_component_health_never_raises(monkeypatch):
    def boom():
        raise RuntimeError("probe exploded")

    monkeypatch.setitem(registry.PROBES, "database", boom)
    health = registry.component_health()
    assert health["database"]["status"] == "degraded"
    # The row is public: it names the kind of failure, not the exception's text.
    assert health["database"]["detail"] == "probe failed: RuntimeError"
    assert set(health) == set(registry.PROBES)


@pytest.mark.parametrize(
    "statuses, expected",
    [
        ({"ok", "mock", "off"}, "ready"),
        ({"ok", "degraded"}, "degraded"),
        ({"ok", "down", "degraded"}, "not_ready"),
    ],
)
def test_overall_status(statuses, expected):
    components = {f"c{i}": {"status": s} for i, s in enumerate(sorted(statuses))}
    assert registry.overall_status(components) == expected


def test_database_probe_down_is_cached(monkeypatch):
    calls = []

    def probe():
        calls.append(1)
        return registry._component("down", "unreachable: OSError")

    monkeypatch.setattr(registry, "_database_probe", probe)
    monkeypatch.setattr(registry, "_db_cache", (float("-inf"), {}))
    first = registry._database()
    second = registry._database()
    assert first["status"] == "down" and second is first
    assert len(calls) == 1


def test_camera_listing_does_not_treat_driver_registration_as_live():
    cameras = CameraService()
    cameras.register_camera(1, "camera.test")
    cameras._drivers[1] = object()

    listed = cameras.list_cameras()[0]

    assert listed["connected"] is False
    assert listed["reachable"] is False
    assert listed["connection_detail"] == "not checked"


@pytest.mark.asyncio
async def test_camera_probe_reuses_recent_live_result():
    cameras = CameraService()
    cameras.register_camera(1, "camera.test")
    driver = SimpleNamespace(
        probe_connection=AsyncMock(return_value={
            "connected": True,
            "reachable": True,
            "method": "visca",
            "detail": "VISCA position inquiry succeeded",
        })
    )
    cameras._drivers[1] = driver

    first = await cameras.probe_cameras()
    second = await cameras.probe_cameras()

    driver.probe_connection.assert_awaited_once()
    assert first[0]["connected"] is True
    assert second[0]["connected"] is True


@pytest.mark.asyncio
async def test_async_health_replaces_cached_camera_status_with_live_probe(monkeypatch):
    class CameraService:
        def list_cameras(self):
            return [{
                "camera_id": 1,
                "name": "Camera 1",
                "host": "camera.test",
                "connected": True,
                "reachable": True,
                "connection_detail": "previous probe succeeded",
            }]

        async def probe_cameras(self):
            return [{
                "camera_id": 1,
                "name": "Camera 1",
                "host": "camera.test",
                "connected": False,
                "reachable": False,
                "connection_detail": "camera probe failed (TimeoutError)",
                "connection_method": None,
            }]

    monkeypatch.setattr(registry, "component_health", lambda: {"cameras": {"status": "ok"}})
    monkeypatch.setattr("app.cameras.service.camera_service", CameraService())

    health = await registry.component_health_async()

    assert health["cameras"]["status"] == "down"
    assert health["cameras"]["cameras"][0]["connected"] is False


async def test_a_failed_camera_probe_row_names_the_failure_not_its_text(monkeypatch):
    from app.cameras.service import camera_service

    async def boom():
        raise RuntimeError("cannot reach 192.0.2.40:1259")

    monkeypatch.setattr(registry, "component_health", lambda: {})
    monkeypatch.setattr(camera_service, "probe_cameras", boom)

    components = await registry.component_health_async()

    assert components["cameras"]["detail"] == "probe failed: RuntimeError"


def test_database_and_ollama_rows_carry_no_address(monkeypatch):
    from app.agents.ollama_discovery import ollama_locator

    monkeypatch.setattr(registry.settings, "enable_ai_director", True)
    monkeypatch.setattr(
        ollama_locator,
        "status",
        lambda: {"enabled": True, "host": "192.0.2.50", "base_url": "http://192.0.2.50:11434", "source": "mdns"},
    )

    assert registry._ollama() == {"status": "ok", "detail": "configured (mdns)"}

    import app.database.connection as connection

    def refuse():
        raise RuntimeError("could not connect to db.internal.example")

    monkeypatch.setattr(connection, "_engine", SimpleNamespace(connect=refuse))
    assert registry._database_probe() == {"status": "down", "detail": "unreachable: RuntimeError"}
