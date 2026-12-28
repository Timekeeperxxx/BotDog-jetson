from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from backend.api.routes import nav as nav_routes
from backend.auth.schemas import AuthUserInternal
from backend.repositories.json_store import atomic_write_json, read_json
from backend.schemas import NavTaskDefinitionDTO
from backend.services_nav_tasks import NavTaskError, save_nav_task
from backend.services_nav_waypoints import create_waypoint


ASCII_PCD_TEMPLATE = """# .PCD v0.7 - Point Cloud Data file format
VERSION 0.7
FIELDS x y z
SIZE 4 4 4
TYPE F F F
COUNT 1 1 1
WIDTH {width}
HEIGHT 1
VIEWPOINT 0 0 0 1 0 0 0
POINTS {width}
DATA ascii
{points}
"""


def write_ascii_pcd(path: Path, points: list[tuple[float, float, float]]) -> None:
    content = ASCII_PCD_TEMPLATE.format(
        width=len(points),
        points="\n".join(f"{x} {y} {z}" for x, y, z in points),
    )
    path.write_text(content, encoding="utf-8")


def test_nav_task_schema_accepts_posture_control_step():
    task = NavTaskDefinitionDTO(
        id="task_posture",
        name="姿态任务",
        mapId="Scene1",
        mapName="Scene1",
        createdAt="2026-05-11T10:00:00.000Z",
        steps=[
            {"type": "posture_control", "posture": "stand"},
        ],
    )

    assert task.steps[0].type == "posture_control"
    assert task.steps[0].posture == "stand"
    assert task.steps[0].waypointId is None


def test_nav_task_schema_accepts_auto_track_control_step():
    task = NavTaskDefinitionDTO(
        id="task_auto_track",
        name="跟踪联动任务",
        mapId="Scene1",
        mapName="Scene1",
        createdAt="2026-05-11T10:00:00.000Z",
        steps=[
            {"type": "auto_track_control", "enabled": True},
            {"type": "auto_track_control", "enabled": False},
        ],
    )

    assert task.steps[0].type == "auto_track_control"
    assert task.steps[0].enabled is True
    assert task.steps[1].enabled is False


@pytest.mark.parametrize("options, expected_loop", [({}, False), ({"loop": True}, True)])
def test_nav_execute_task_materializes_runtime_json(monkeypatch, tmp_path, options, expected_loop):
    from backend.services_nav_localization import save_current_scene

    scene_root = tmp_path / "MAPS"
    task_root = tmp_path / "tasks"
    waypoint_root = tmp_path / "waypoints"
    runtime_root = tmp_path / "runtime"
    scene_root.mkdir()

    scene_id = "Scene1_实验室一楼"
    scene_path = scene_root / scene_id
    scene_path.mkdir()
    write_ascii_pcd(scene_path / "map.pcd", [(0.0, 0.0, 0.0)])
    write_ascii_pcd(scene_path / "ground.pcd", [(1.0, 2.0, 3.0)])
    write_ascii_pcd(scene_path / "terrain_base_footprint_fill.pcd", [(1.0, 2.0, 3.0)])

    monkeypatch.setattr("backend.services_pcd_maps.settings.SCENE_MAP_ROOT", str(scene_root))
    monkeypatch.setattr("backend.services_nav_tasks.settings.NAV_TASK_STORE_DIR", str(task_root))
    monkeypatch.setattr("backend.services_nav_waypoints.settings.NAV_WAYPOINT_STORE_DIR", str(waypoint_root))
    monkeypatch.setattr("backend.services_nav_localization.settings.NAV_RUNTIME_DIR", str(runtime_root))
    monkeypatch.setattr("backend.services_nav_task_runtime.settings.NAV_RUNTIME_DIR", str(runtime_root))
    scene = save_current_scene(scene_id)
    atomic_write_json(runtime_root / "navigation_ready.json", {**scene, "ready": True, "stage": "running"})
    monkeypatch.setattr(
        "backend.services_nav_localization.start_cmd_vel_script",
        lambda: {"success": True, "running": True, "pid": 1234},
    )
    monkeypatch.setattr(
        "backend.services_nav_localization.wait_navigation_runtime_ready",
        lambda: {"navigation_ready": True},
    )
    nav_status_updates = []

    def fake_update_navigation_status(payload: dict[str, object]) -> dict[str, object]:
        nav_status_updates.append(payload)
        return payload

    monkeypatch.setattr("backend.services_nav_state.update_navigation_status", fake_update_navigation_status)
    monkeypatch.setattr(
        "backend.services_nav_state.get_nav_state",
        lambda: {
            "robot_pose": {
                "x": 0.0,
                "y": 0.0,
                "z": 0.0,
                "yaw": 0.0,
                "frame_id": "map",
                "source": "test",
                "timestamp": 1.0,
            },
            "localization_status": {"status": "ok", "message": "定位正常"},
        },
    )

    waypoint = create_waypoint(
        scene_id,
        {
            "name": "巡检点1",
            "x": 1.0,
            "y": 2.0,
            "z": -0.83,
            "yaw": 1.57,
            "frame_id": "map",
        },
    )

    task = {
        "id": "task_001",
        "name": "场景任务",
        "mapId": scene_id,
        "sceneId": scene_id,
        "mapName": scene_id,
        "createdAt": "2026-05-11T10:00:00.000Z",
        "steps": [
            {
                "type": "navigate_waypoint",
                "waypointId": waypoint["id"],
            },
            {
                "type": "posture_control",
                "posture": "stand",
            },
            {
                "type": "auto_track_control",
                "enabled": True,
            },
            {
                "type": "auto_track_control",
                "enabled": False,
            },
        ],
    }
    save_nav_task(task)

    class DummyBridge:
        def publish_navigation_start(self, enabled: bool = True) -> dict[str, object]:
            assert enabled is True
            return {"success": True, "topic": "/nav_start", "data": True}

        def publish_navigation_task_start(self, enabled: bool = True) -> dict[str, object]:
            assert enabled is True
            return {"success": True, "topic": "/nav_task_start", "data": True}

    async def fake_audit_log(*args, **kwargs):
        return None

    monkeypatch.setattr(nav_routes, "get_ros_nav_bridge", lambda: DummyBridge())
    monkeypatch.setattr(nav_routes, "safe_write_audit_log", fake_audit_log)

    result = asyncio.run(
        nav_routes.nav_execute_task(
            "task_001",
            user=AuthUserInternal(id=1, username="admin", role="operator", token_version=1),
            db=object(),
            **options,
        )
    )

    assert result["success"] is True
    assert result["nav_start"]["topic"] == "/nav_start"
    assert result["task_start"]["topic"] == "/nav_task_start"
    assert result["runtime_file"].endswith("current_task.json")
    assert Path(result["runtime_file"]).exists()
    assert nav_status_updates[-1]["status"] == "navigating"
    assert nav_status_updates[-1]["task_id"] == "task_001"

    runtime = read_json(Path(result["runtime_file"]), {})
    assert runtime["task_id"] == "task_001"
    assert runtime["loop"] is expected_loop
    assert runtime["scene_id"] == scene_id
    assert runtime["steps"] == [
        {
            "type": "navigate_waypoint",
            "waypoint_id": waypoint["id"],
            "waypoint_name": waypoint["name"],
            "x": waypoint["x"],
            "y": waypoint["y"],
            "z": waypoint["z"],
            "ground_z": waypoint["z"],
            "planner_goal_z": waypoint["z"],
            "planner_goal_z_offset_m": 0.0,
            "yaw": waypoint["yaw"],
            "frame_id": waypoint["frame_id"],
        },
        {
            "type": "posture_control",
            "posture": "stand",
        },
        {
            "type": "auto_track_control",
            "enabled": True,
        },
        {
            "type": "auto_track_control",
            "enabled": False,
        },
    ]


def test_save_nav_task_rejects_unknown_step(monkeypatch, tmp_path):
    monkeypatch.setattr("backend.services_nav_tasks.settings.NAV_TASK_STORE_DIR", str(tmp_path / "tasks"))

    with pytest.raises(NavTaskError, match="不支持的任务步骤类型"):
        save_nav_task(
            {
                "id": "task_unknown_step",
                "name": "未知步骤任务",
                "mapId": "Scene1",
                "sceneId": "Scene1",
                "mapName": "Scene1",
                "createdAt": "2026-05-11T10:00:00.000Z",
                "steps": [
                    {"type": "wait_seconds", "seconds": 5},
                ],
            }
        )


def test_save_nav_task_rejects_invalid_posture(monkeypatch, tmp_path):
    monkeypatch.setattr("backend.services_nav_tasks.settings.NAV_TASK_STORE_DIR", str(tmp_path / "tasks"))

    with pytest.raises(NavTaskError, match="posture_control 步骤 posture 必须是 stand 或 crouch"):
        save_nav_task(
            {
                "id": "task_bad_posture",
                "name": "错误姿态任务",
                "mapId": "Scene1",
                "sceneId": "Scene1",
                "mapName": "Scene1",
                "createdAt": "2026-05-11T10:00:00.000Z",
                "steps": [
                    {"type": "posture_control", "posture": "sit"},
                ],
            }
        )


@pytest.mark.parametrize("enabled", [None, "true", 1])
def test_save_nav_task_rejects_invalid_auto_track_control(monkeypatch, tmp_path, enabled):
    monkeypatch.setattr("backend.services_nav_tasks.settings.NAV_TASK_STORE_DIR", str(tmp_path / "tasks"))

    with pytest.raises(NavTaskError, match="auto_track_control 步骤 enabled 必须是布尔值"):
        save_nav_task(
            {
                "id": "task_bad_auto_track",
                "name": "错误跟踪联动任务",
                "mapId": "Scene1",
                "sceneId": "Scene1",
                "mapName": "Scene1",
                "createdAt": "2026-05-11T10:00:00.000Z",
                "steps": [
                    {"type": "auto_track_control", "enabled": enabled},
                ],
            }
        )


def test_nav_execute_task_missing_waypoint_returns_404(monkeypatch, tmp_path):
    scene_root = tmp_path / "MAPS"
    task_root = tmp_path / "tasks"
    waypoint_root = tmp_path / "waypoints"
    runtime_root = tmp_path / "runtime"
    scene_root.mkdir()

    scene_id = "Scene2_测试"
    scene_path = scene_root / scene_id
    scene_path.mkdir()
    write_ascii_pcd(scene_path / "map.pcd", [(0.0, 0.0, 0.0)])
    write_ascii_pcd(scene_path / "ground.pcd", [(1.0, 2.0, 3.0)])
    write_ascii_pcd(scene_path / "terrain_base_footprint_fill.pcd", [(1.0, 2.0, 3.0)])

    monkeypatch.setattr("backend.services_pcd_maps.settings.SCENE_MAP_ROOT", str(scene_root))
    monkeypatch.setattr("backend.services_nav_tasks.settings.NAV_TASK_STORE_DIR", str(task_root))
    monkeypatch.setattr("backend.services_nav_waypoints.settings.NAV_WAYPOINT_STORE_DIR", str(waypoint_root))
    monkeypatch.setattr("backend.services_nav_localization.settings.NAV_RUNTIME_DIR", str(runtime_root))
    monkeypatch.setattr("backend.services_nav_task_runtime.settings.NAV_RUNTIME_DIR", str(runtime_root))
    monkeypatch.setattr(
        "backend.services_nav_localization.start_cmd_vel_script",
        lambda: {"success": True, "running": True, "pid": 1234},
    )
    monkeypatch.setattr(
        "backend.services_nav_localization.wait_navigation_runtime_ready",
        lambda: {"navigation_ready": True},
    )

    save_nav_task(
        {
            "id": "task_002",
            "name": "缺少点位任务",
            "mapId": scene_id,
            "sceneId": scene_id,
            "mapName": scene_id,
            "createdAt": "2026-05-11T10:00:00.000Z",
            "steps": [
                {"type": "navigate_waypoint", "waypointId": "wp_missing"},
            ],
        }
    )

    class DummyBridge:
        def publish_navigation_start(self, enabled: bool = True) -> dict[str, object]:
            return {"success": True, "topic": "/nav_start", "data": True}

    async def fake_audit_log(*args, **kwargs):
        return None

    monkeypatch.setattr(nav_routes, "get_ros_nav_bridge", lambda: DummyBridge())
    monkeypatch.setattr(nav_routes, "safe_write_audit_log", fake_audit_log)

    with pytest.raises(nav_routes.HTTPException) as exc_info:
        asyncio.run(
            nav_routes.nav_execute_task(
                "task_002",
                user=AuthUserInternal(id=1, username="admin", role="operator", token_version=1),
                db=object(),
            )
        )

    assert exc_info.value.status_code == 404


def test_nav_execute_task_unknown_step_returns_400(monkeypatch, tmp_path):
    scene_root = tmp_path / "MAPS"
    task_root = tmp_path / "tasks"
    waypoint_root = tmp_path / "waypoints"
    runtime_root = tmp_path / "runtime"
    scene_root.mkdir()

    scene_id = "Scene3_未知步骤"
    scene_path = scene_root / scene_id
    scene_path.mkdir()
    write_ascii_pcd(scene_path / "map.pcd", [(0.0, 0.0, 0.0)])
    write_ascii_pcd(scene_path / "ground.pcd", [(1.0, 2.0, 3.0)])

    monkeypatch.setattr("backend.services_pcd_maps.settings.SCENE_MAP_ROOT", str(scene_root))
    monkeypatch.setattr("backend.services_nav_tasks.settings.NAV_TASK_STORE_DIR", str(task_root))
    monkeypatch.setattr("backend.services_nav_waypoints.settings.NAV_WAYPOINT_STORE_DIR", str(waypoint_root))
    monkeypatch.setattr("backend.services_nav_localization.settings.NAV_RUNTIME_DIR", str(runtime_root))
    monkeypatch.setattr("backend.services_nav_task_runtime.settings.NAV_RUNTIME_DIR", str(runtime_root))

    atomic_write_json(
        task_root / "workflows.json",
        [
            {
                "id": "task_unknown_step",
                "name": "未知步骤任务",
                "mapId": scene_id,
                "sceneId": scene_id,
                "mapName": scene_id,
                "createdAt": "2026-05-11T10:00:00.000Z",
                "steps": [
                    {"type": "wait_seconds", "seconds": 5},
                ],
            }
        ],
    )

    class DummyBridge:
        def publish_navigation_start(self, enabled: bool = True) -> dict[str, object]:
            return {"success": True, "topic": "/nav_start", "data": enabled}

    async def fake_audit_log(*args, **kwargs):
        return None

    monkeypatch.setattr(nav_routes, "get_ros_nav_bridge", lambda: DummyBridge())
    monkeypatch.setattr(nav_routes, "safe_write_audit_log", fake_audit_log)

    with pytest.raises(nav_routes.HTTPException) as exc_info:
        asyncio.run(
            nav_routes.nav_execute_task(
                "task_unknown_step",
                user=AuthUserInternal(id=1, username="admin", role="operator", token_version=1),
                db=object(),
            )
        )

    assert exc_info.value.status_code == 400
    assert "不支持的任务步骤类型" in str(exc_info.value.detail)
