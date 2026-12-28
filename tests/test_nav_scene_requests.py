"""Scene-bound commands and non-blocking startup. All ROS outputs are in-memory."""
import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from backend import control_service, services_nav_localization as loc, services_nav_state as state
from backend import services_nav_tasks as tasks, services_nav_waypoints as waypoints
from backend.api.routes import nav, nav_pcd_routes
from backend.repositories.json_store import atomic_write_json

A, B = "Scene1_A", "Scene2_B"
USER = SimpleNamespace(username="test", role="operator")


@pytest.fixture
def session(monkeypatch, tmp_path):
    for name in ("NAV_RUNTIME_DIR", "NAV_LOCALIZATION_STORE_DIR", "NAV_TASK_STORE_DIR",
                 "NAV_WAYPOINT_STORE_DIR", "SCENE_MAP_ROOT"):
        monkeypatch.setattr(loc.settings, name, str(tmp_path / name))
    for scene_id in (A, B):
        d = tmp_path / "SCENE_MAP_ROOT" / scene_id
        d.mkdir(parents=True)
        for f in ("map.pcd", "ground.pcd", "footprint_fill.pcd"):
            (d / f).write_text("FIELDS x y z\nPOINTS 1\nDATA ascii\n0 0 0\n")
        tasks.save_nav_task(dict(id=scene_id, name="task", mapId=scene_id, mapName=scene_id,
                                 createdAt="2026-01-01", steps=[dict(type="navigate_waypoint", waypointId="wp")]))
    def point(scene_id, waypoint_id):
        return dict(id=waypoint_id, map_id=scene_id, x=1., y=2., z=0., yaw=0., frame_id="map")
    monkeypatch.setattr(waypoints, "get_waypoint", point)
    monkeypatch.setattr("backend.services_nav_task_runtime.get_waypoint", point)
    monkeypatch.setattr("backend.services_nav_task_runtime.list_waypoints", lambda s: {"items": [point(s, "wp")]})
    scene = loc.save_current_scene(A)
    marker = tmp_path / "NAV_RUNTIME_DIR" / "navigation_ready.json"
    atomic_write_json(marker, dict(scene, ready=True, stage="running"))
    task_file = marker.with_name("current_task.json")
    task_file.write_text('{"task_id":"previous"}')
    bridge = Mock()
    bridge.publish_navigation_start.return_value = {"topic": "/nav_start", "data": True}
    bridge.publish_navigation_task_start.return_value = {"topic": "/nav_task_start", "data": True}
    bridge.publish_goal_xyz_yaw.return_value = {"xyz_topic": "/clicked_point", "yaw_topic": "/goal_yaw", "z": 0.}
    bridge.publish_initial_pose.return_value = {"topic": "/initialpose"}
    service = SimpleNamespace(prepare_navigation_motion=AsyncMock(return_value={}),
                              send_navigation_velocity=AsyncMock(return_value=True), is_e_stop_active=lambda: False)
    monkeypatch.setattr(nav, "get_ros_nav_bridge", lambda: bridge)
    monkeypatch.setattr(control_service, "get_control_service", lambda: service)
    monkeypatch.setattr(state, "_navigation_generation", 0)
    monkeypatch.setattr(nav, "_last_stop_generation", 0)
    monkeypatch.setattr(nav, "_navigation_start_lock", asyncio.Lock())
    lock = asyncio.Lock()
    monkeypatch.setattr(nav, "scene_publish_lock", lock)
    monkeypatch.setattr(nav_pcd_routes, "scene_publish_lock", lock)
    monkeypatch.setattr(nav, "safe_write_audit_log", AsyncMock())
    monkeypatch.setattr(nav_pcd_routes, "safe_write_audit_log", AsyncMock())
    monkeypatch.setattr(nav_pcd_routes, "cancel_pending_auto_track_resume", Mock())
    monkeypatch.setattr(nav, "_ensure_auto_track_enabled_for_navigation", AsyncMock(return_value={}))
    monkeypatch.setattr(nav, "_request_navigation_control", Mock())
    monkeypatch.setattr(nav, "_release_navigation_control", Mock())
    monkeypatch.setattr(nav, "_cancel_pending_auto_track_resume", Mock())
    monkeypatch.setattr(state, "get_nav_state", lambda: {"robot_pose": {"x": 0}, "localization_status": {"status": "ok"}})
    monkeypatch.setattr(state, "reset_localization_tracking", Mock(wraps=state.reset_localization_tracking))
    for method in ("update_navigation_status", "update_localization_status", "clear_robot_pose",
                   "clear_global_path", "set_navigation_idle"):
        monkeypatch.setattr(state, method, Mock())
    monkeypatch.setattr(loc, "start_cmd_vel_script", Mock(return_value={"pid": 0}))
    monkeypatch.setattr(loc, "stop_cmd_vel_script", Mock(return_value={}))
    monkeypatch.setattr(loc, "wait_navigation_runtime_ready", Mock(return_value={"navigation_ready": True}))
    return SimpleNamespace(bridge=bridge, marker=marker, scene=scene, task_file=task_file)


def command(kind, scene):
    if kind == "pose":
        return nav.nav_set_localization_pose(nav.LocalizationPoseSetRequest(map_id=scene, x=0, y=0), USER, None)
    if kind == "task":
        return nav.nav_execute_task(scene, USER, None)
    return nav.nav_go_to_waypoint(scene, "wp", USER, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["pose", "goal", "task"])
@pytest.mark.parametrize("changed_selection", [False, True])
async def test_different_page_or_running_map_rejected_before_side_effects(session, kind, changed_selection):
    if changed_selection:
        loc.save_current_scene(B)  # A is still running.
    with pytest.raises(HTTPException) as error:
        await command(kind, B)
    assert error.value.status_code == 409
    assert A in error.value.detail and B in error.value.detail
    assert not session.bridge.method_calls
    assert session.task_file.read_text() == '{"task_id":"previous"}'
    loc.wait_navigation_runtime_ready.assert_not_called()
    loc.start_cmd_vel_script.assert_not_called()
    state.reset_localization_tracking.assert_not_called()
    nav._request_navigation_control.assert_not_called()


@pytest.mark.asyncio
async def test_awaiting_initialpose_accepts_the_loaded_map(session, monkeypatch):
    atomic_write_json(session.marker, dict(session.scene, ready=True, stage="awaiting_initialpose"))
    monkeypatch.setattr(loc, "save_localization_pose", lambda p: dict(p, x=0., y=0., z=0., roll=0., pitch=0., yaw=0., frame_id="map"))
    monkeypatch.setattr("backend.services_nav_diagnostics.diagnostics.begin", Mock())
    await command("pose", A)
    session.bridge.publish_initial_pose.assert_called_once()
    loc.wait_navigation_runtime_ready.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["goal", "task"])
@pytest.mark.parametrize("delay", ["wait_navigation_runtime_ready", "start_cmd_vel_script"])
@pytest.mark.parametrize("interruption", ["select", "stop", "back_to_a", "new_pose", "lost_pose"])
async def test_interrupted_wait_cannot_publish(session, monkeypatch, kind, delay, interruption):
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    def wait():
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(2), "worker blocked the event loop"
        return {}

    monkeypatch.setattr(loc, delay, wait)
    pending = asyncio.create_task(command(kind, A))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        assert not pending.done()
        assert (await nav.nav_get_state())["robot_pose"] is not None
        if interruption == "select":
            loc.save_current_scene(B)
        elif interruption == "back_to_a":
            await nav.nav_select_pcd_scene(B, USER, None)
            await nav.nav_select_pcd_scene(A, USER, None)
        elif interruption == "new_pose":
            monkeypatch.setattr(loc, "save_localization_pose", lambda p: dict(p, z=0., roll=0., pitch=0., yaw=0., frame_id="map"))
            monkeypatch.setattr("backend.services_nav_diagnostics.diagnostics.begin", Mock())
            await command("pose", A)
        elif interruption == "lost_pose":
            monkeypatch.setattr(state, "get_nav_state", lambda: {"robot_pose": None})
        else:
            await nav.nav_emergency_stop(user=USER, db=None)
    finally:
        release.set()
    with pytest.raises(HTTPException) as error:
        await pending
    assert error.value.status_code == 409
    if interruption == "back_to_a":
        assert not session.task_file.exists()
    else:
        assert session.task_file.read_text() == '{"task_id":"previous"}'
    assert not session.bridge.publish_goal_xyz_yaw.called
    for method in (session.bridge.publish_navigation_start, session.bridge.publish_navigation_task_start):
        assert all(call.args == (False,) for call in method.call_args_list)
    nav._request_navigation_control.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["goal", "task"])
async def test_reselect_same_scene_keeps_pending_command(session, monkeypatch, kind):
    async def reselect():
        await nav.nav_select_pcd_scene(A, USER, None)

    monkeypatch.setattr(nav, "_ensure_navigation_runtime_ready", reselect)
    result = await command(kind, A)
    assert result["success"]
    state.reset_localization_tracking.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("requested", [None, B])
async def test_restart_follows_queued_selection_even_for_legacy_clients(session, monkeypatch, requested):
    monkeypatch.setattr("backend.services_radar_health.check_livox_network_preflight", lambda: {"ok": True})
    monkeypatch.setattr(nav, "_clear_e_stop_for_localization_restart", lambda: {"active": False})

    def restart(scene):
        assert not nav.scene_publish_lock.locked()
        return {"pid": 42, "scene_id": scene["scene_id"]}

    monkeypatch.setattr(loc, "restart_navigation_localization", restart)
    async with nav.scene_publish_lock:
        selection = asyncio.create_task(nav.nav_select_pcd_scene(B, USER, None))
        await asyncio.sleep(0)
        restarting = asyncio.create_task(nav.nav_restart_localization(USER, None, scene_id=requested))
        await asyncio.sleep(0)
    await selection
    assert (await restarting)["scene_id"] == B


@pytest.mark.asyncio
async def test_restart_stale_page_cannot_clear_current_task_or_stop(session, monkeypatch):
    monkeypatch.setattr("backend.services_radar_health.check_livox_network_preflight", lambda: {"ok": True})
    monkeypatch.setattr(nav, "_clear_e_stop_for_localization_restart", Mock())
    monkeypatch.setattr(loc, "restart_navigation_localization", Mock())
    with pytest.raises(HTTPException) as exc:
        await nav.nav_restart_localization(USER, None, scene_id=B)
    assert exc.value.status_code == 409
    assert session.task_file.read_text() == '{"task_id":"previous"}'
    state.reset_localization_tracking.assert_not_called()
    nav._clear_e_stop_for_localization_restart.assert_not_called()
    loc.restart_navigation_localization.assert_not_called()


@pytest.mark.asyncio
async def test_stop_cancels_queued_restart_but_allows_a_later_restart(session, monkeypatch):
    monkeypatch.setattr("backend.services_radar_health.check_livox_network_preflight", lambda: {"ok": True})
    monkeypatch.setattr(nav, "_clear_e_stop_for_localization_restart", Mock(return_value={"active": False}))
    monkeypatch.setattr(loc, "restart_navigation_localization", Mock(return_value={"pid": 42}))
    async with nav.scene_publish_lock:
        pending = asyncio.create_task(nav.nav_restart_localization(USER, None, scene_id=A))
        await asyncio.sleep(0)
        await nav.nav_emergency_stop(USER, None)
    with pytest.raises(HTTPException) as exc:
        await pending
    assert exc.value.status_code == 409
    nav._clear_e_stop_for_localization_restart.assert_not_called()
    loc.restart_navigation_localization.assert_not_called()
    assert (await nav.nav_restart_localization(USER, None, scene_id=A))["pid"] == 42
    nav._clear_e_stop_for_localization_restart.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["goal", "task"])
async def test_scene_change_during_a_soft_stop_resume_keeps_stop_latched(session, monkeypatch, kind):
    loc.set_cmd_vel_estop(True, "nav_e_stop")
    def start():
        assert loc.get_cmd_vel_estop_status()["active"] is False
        loc.save_current_scene(B)
        return {"pid": 10}
    monkeypatch.setattr(loc, "start_cmd_vel_script", start)
    with pytest.raises(HTTPException) as error:
        await command(kind, A)
    assert error.value.status_code == 409
    assert loc.get_cmd_vel_estop_status()["active"] is True
    nav._request_navigation_control.assert_not_called()
