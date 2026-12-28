"""导航巡逻 / PCD 点云地图路由。

从 backend/main.py 拆分出的 /api/v1/nav/* 接口，
路径、response_model、请求参数、返回字段与原始实现完全一致。
"""

import asyncio
from contextlib import contextmanager

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ...auth.dependencies import require_operator
from ...auth.schemas import AuthUserInternal
from ...auth.service import safe_write_audit_log
from ...config import settings
from ...database import get_db
from ...schemas import (
    LocalizationPoseDTO,
    LocalizationPoseSetRequest,
    LocalizationRestartResponse,
    LocalizationStopResponse,
    MappingControlRequest,
    MappingControlResponse,
    NavStateResponse,
    NavTaskExecuteResponse,
    NavTaskListResponse,
    NavTaskUpsertRequest,
    NavTaskStopResponse,
    NavWaypointGoToResponse,
    RosbagRecordingControlRequest,
    RosbagRecordingResponse,
)
from ...nav_bridge_state import get_ros_nav_bridge
from ...services_nav_state import advance_navigation_generation, is_current_navigation_generation
from .nav_auto_track_helpers import (
    apply_auto_track_workflow_control as _apply_auto_track_workflow_control,
    cancel_pending_auto_track_resume as _cancel_pending_auto_track_resume,
    ensure_auto_track_enabled_for_navigation as _ensure_auto_track_enabled_for_navigation,
    release_navigation_control as _release_navigation_control,
    request_navigation_control as _request_navigation_control,
    task_has_auto_track_control as _task_has_auto_track_control,
)
from .nav_pcd_routes import (
    nav_create_waypoint,
    nav_delete_pcd_scene,
    nav_delete_waypoint,
    nav_get_pcd_metadata,
    nav_get_pcd_preview,
    nav_get_pcd_scene_metadata,
    nav_get_pcd_scene_preview,
    nav_list_pcd_maps,
    nav_list_pcd_scenes,
    nav_list_waypoints,
    nav_select_pcd_scene,
    router as pcd_router,
    scene_publish_lock,
)

router = APIRouter(prefix="/api/v1/nav", tags=["nav"])
router.include_router(pcd_router)
_sensor_session_lock = asyncio.Lock()
_navigation_start_lock = asyncio.Lock()
_last_stop_generation = 0
_go_to_waypoint_inflight: dict[int, tuple[str, str]] = {}


def _stop_pending_navigation() -> None:
    global _last_stop_generation
    _last_stop_generation = advance_navigation_generation()


def _ensure_navigation_scene(scene_id: str, *, allow_starting: bool = False) -> None:
    from ...services_nav_localization import assert_navigation_scene

    try:
        assert_navigation_scene(scene_id, allow_starting=allow_starting)
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _check_pending_navigation(generation: int, scene_id: str) -> None:
    if not is_current_navigation_generation(generation):
        raise HTTPException(status_code=409, detail="导航请求已被更新的请求替换、定位已重置或已停止")
    _ensure_navigation_scene(scene_id)


@contextmanager
def _resume_for_launch(goal_bridge=None):
    """Keep an existing soft stop if the new command is interrupted before handoff."""
    from ...services_nav_localization_process import (
        get_cmd_vel_estop_status, resume_navigation_soft_stop, set_cmd_vel_estop,
    )

    resumed = resume_navigation_soft_stop()
    try:
        if resumed and goal_bridge is not None:
            goal_bridge.arm_soft_stop_resume()
        yield
    except (HTTPException, RuntimeError, ValueError, OSError, asyncio.CancelledError):
        if resumed and get_cmd_vel_estop_status()["reason"] == "nav_soft_stop_resume":
            set_cmd_vel_estop(True, "nav_e_stop")
            if goal_bridge is not None:
                try:
                    goal_bridge.publish_navigation_stop()
                except RuntimeError:
                    pass
        raise


class NavAutoTrackModeRequest(BaseModel):
    enabled: bool


def _clear_e_stop_for_localization_restart() -> dict[str, object]:
    """重启导航定位前解除所有会持续拦截运动指令的急停状态。"""
    from ...control_arbiter import get_control_arbiter
    from ...services_nav_localization import set_cmd_vel_estop
    from ...state_machine_state import get_state_machine
    from ...tracking_types import ControlOwner

    cmd_vel_estop = set_cmd_vel_estop(False, "nav_localization_restart")

    state_machine = get_state_machine()
    if state_machine is not None:
        state_machine.reset_emergency_stop()

    arbiter = get_control_arbiter()
    if arbiter is not None:
        arbiter.release_control(ControlOwner.E_STOP)

    return cmd_vel_estop


@router.get("/auto-track-mode")
async def nav_get_auto_track_mode(user: AuthUserInternal = Depends(require_operator)):
    from ...auto_track_service import get_auto_track_service

    auto_track = get_auto_track_service()
    auto_track_status = auto_track.get_status() if auto_track is not None else None
    enabled = bool(settings.NAV_AUTO_TRACK_DURING_NAV_ENABLED and settings.NAV_AUTO_TRACK_AUTO_ENABLE)
    return {
        "success": True,
        "enabled": enabled,
        "auto_track_enabled": bool(auto_track_status.get("enabled")) if auto_track_status else False,
        "auto_track_state": auto_track_status.get("state") if auto_track_status else None,
        "message": "导航自动跟踪已开启" if enabled else "导航自动跟踪已关闭",
    }


@router.post("/auto-track-mode")
async def nav_set_auto_track_mode(
    body: NavAutoTrackModeRequest,
    user: AuthUserInternal = Depends(require_operator),
    db=Depends(get_db),
):
    from ...auto_track_service import get_auto_track_service
    from ...control_arbiter import get_control_arbiter
    from ...guard_mission_service import get_guard_mission_service

    settings.NAV_AUTO_TRACK_DURING_NAV_ENABLED = bool(body.enabled)
    settings.NAV_AUTO_TRACK_AUTO_ENABLE = bool(body.enabled)
    try:
        from ...services_config import get_config_service

        config_service = get_config_service()
        value = "true" if body.enabled else "false"
        await config_service.update_config(
            db,
            "nav_auto_track_during_nav_enabled",
            value,
            changed_by=user.username,
            reason="nav_auto_track_mode_button",
        )
        await config_service.update_config(
            db,
            "nav_auto_track_auto_enable",
            value,
            changed_by=user.username,
            reason="nav_auto_track_mode_button",
        )
    except Exception:
        # 旧数据库未初始化新配置项时不阻断运行时开关，下一次启动会补齐默认项。
        pass

    auto_track = get_auto_track_service()
    if auto_track is not None:
        if body.enabled:
            arbiter = get_control_arbiter()
            if arbiter is not None:
                arbiter.release_manual_override()
            guard_mission = get_guard_mission_service()
            if guard_mission is not None and guard_mission.enabled:
                guard_mission.enabled = False
            from ...fence_detection_service import enable_auto_tracking

            await enable_auto_tracking(for_navigation=True)
        elif not body.enabled:
            from ...fence_detection_service import disable_auto_tracking

            await disable_auto_tracking()

    await safe_write_audit_log(
        db,
        level="INFO" if body.enabled else "WARN",
        module="BACKEND",
        message=(
            f"用户={user.username} 角色={user.role} 操作=nav.auto_track_mode "
            f"目标=nav 结果=success enabled={body.enabled}"
        ),
    )
    auto_track_status = auto_track.get_status() if auto_track is not None else None
    return {
        "success": True,
        "enabled": bool(body.enabled),
        "auto_track_enabled": bool(auto_track_status.get("enabled")) if auto_track_status else False,
        "auto_track_state": auto_track_status.get("state") if auto_track_status else None,
        "message": "导航自动跟踪已开启" if body.enabled else "导航自动跟踪已关闭",
    }


def _ensure_localization_ready_for_navigation() -> None:
    from ...services_nav_state import get_nav_state

    state = get_nav_state()
    pose = state.get("robot_pose")
    localization = state.get("localization_status") or {}
    if pose is None or localization.get("status") != "ok":
        message = localization.get("message") or "定位未就绪"
        raise HTTPException(status_code=409, detail=f"定位未就绪，禁止启动导航: {message}")


async def _ensure_navigation_runtime_ready() -> None:
    from ...services_nav_localization import wait_navigation_runtime_ready

    try:
        await asyncio.to_thread(wait_navigation_runtime_ready)
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/tasks", response_model=NavTaskListResponse)
async def nav_list_tasks():
    from ...services_nav_tasks import NavTaskError, list_nav_tasks

    try:
        return list_nav_tasks()
    except NavTaskError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.put("/tasks/{task_id}")
async def nav_upsert_task(
    task_id: str,
    body: NavTaskUpsertRequest,
    user: AuthUserInternal = Depends(require_operator),
    db=Depends(get_db),
):
    from ...services_nav_tasks import NavTaskError, save_nav_task

    if task_id != body.task.id:
        raise HTTPException(status_code=400, detail="路径 task_id 与请求体 task.id 不一致")

    try:
        result = save_nav_task(body.task.model_dump())
    except NavTaskError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    await safe_write_audit_log(
        db,
        level="INFO",
        module="BACKEND",
        message=(
            f"用户={user.username} 角色={user.role} 操作=nav.task.upsert "
            f"目标={task_id} 结果=success"
        ),
    )
    return result


@router.post("/tasks/{task_id}/execute", response_model=NavTaskExecuteResponse)
async def nav_execute_task(
    task_id: str,
    user: AuthUserInternal = Depends(require_operator),
    db=Depends(get_db),
    loop: bool = False,
):
    from ...services_nav_state import update_navigation_status
    from ...services_nav_tasks import NavTaskError, get_nav_task
    from ...services_nav_task_runtime import build_nav_task_runtime, write_nav_task_runtime
    from ...services_nav_localization import start_cmd_vel_script, stop_cmd_vel_script

    bridge = get_ros_nav_bridge()
    if bridge is None:
        raise HTTPException(status_code=503, detail="ROS2 导航桥未初始化")

    try:
        task = get_nav_task(task_id)
        runtime_task = build_nav_task_runtime(task, loop=loop)
        scene_id = runtime_task["scene_id"]
        _ensure_navigation_scene(scene_id, allow_starting=True)
        _ensure_localization_ready_for_navigation()
        generation = advance_navigation_generation()
        await _ensure_navigation_runtime_ready()
        async with _navigation_start_lock:
            _check_pending_navigation(generation, scene_id)
            with _resume_for_launch():
                cmd_vel_result = await asyncio.to_thread(start_cmd_vel_script)
                _check_pending_navigation(generation, scene_id)
                auto_track_result = await _ensure_auto_track_enabled_for_navigation(task)
                async with scene_publish_lock:
                    _check_pending_navigation(generation, scene_id)
                    _ensure_localization_ready_for_navigation()
                    # Only the accepted task may replace the file read on /nav_task_start.
                    runtime_result = write_nav_task_runtime(runtime_task)
                    _request_navigation_control()
                    try:
                        nav_start_result = bridge.publish_navigation_start(True)
                        task_start_result = bridge.publish_navigation_task_start(True)
                    except RuntimeError:
                        try:
                            bridge.publish_navigation_start(False)
                        except RuntimeError:
                            pass
                        _release_navigation_control()
                        await asyncio.to_thread(stop_cmd_vel_script)
                        raise
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"导航点不存在: {exc}")
    except NavTaskError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))

    update_navigation_status(
        {
            "status": "navigating",
            "target_waypoint_id": None,
            "target_name": task.get("name"),
            "task_id": task_id,
            "message": "已发布导航启动信号并生成任务运行时文件",
        }
    )
    await safe_write_audit_log(
        db,
        level="INFO",
        module="BACKEND",
        message=(
            f"用户={user.username} 角色={user.role} 操作=nav.task.execute "
            f"目标={task_id} 结果=success topic={nav_start_result['topic']} "
            f"task_start_topic={task_start_result['topic']} loop={loop} "
            f"cmd_vel_pid={cmd_vel_result.get('pid')} "
            f"auto_track_requested={auto_track_result.get('requested')} "
            f"auto_track_enabled={auto_track_result.get('enabled')}"
        ),
    )
    return {
        "success": True,
        "task_id": task_id,
        "topic": nav_start_result["topic"],
        "data": nav_start_result["data"],
        "nav_start": nav_start_result,
        "task_start": task_start_result,
        "cmd_vel": cmd_vel_result,
        "message": "已发布导航启动信号并生成任务运行时文件",
        "runtime_file": runtime_result["runtime_file"],
        "runtime_task": runtime_result["runtime_task"],
        "auto_track": auto_track_result,
    }


@router.post("/tasks/{task_id}/stop", response_model=NavTaskStopResponse)
async def nav_stop_task(
    task_id: str,
    user: AuthUserInternal = Depends(require_operator),
    db=Depends(get_db),
):
    from ...services_nav_state import clear_global_path, update_navigation_status
    from ...services_nav_tasks import NavTaskError, get_nav_task
    from ...services_nav_localization import stop_cmd_vel_script

    bridge = get_ros_nav_bridge()
    if bridge is None:
        raise HTTPException(status_code=503, detail="ROS2 导航桥未初始化")

    try:
        task = get_nav_task(task_id)
        _stop_pending_navigation()
        _cancel_pending_auto_track_resume("nav_task_stop")
        if _task_has_auto_track_control(task):
            await _apply_auto_track_workflow_control(False)
        try:
            task_stop_result = bridge.publish_navigation_task_start(False)
        except RuntimeError:
            task_stop_result = None
        nav_start_stop_result = bridge.publish_navigation_start(False)
        ros_stop_result = bridge.publish_navigation_stop()
        _release_navigation_control()
        cmd_vel_stop_result = await asyncio.to_thread(stop_cmd_vel_script)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except NavTaskError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))

    clear_global_path()
    update_navigation_status(
        {
            "status": "idle",
            "target_waypoint_id": None,
            "target_name": None,
            "task_id": None,
            "message": "已发布导航停止信号",
        }
    )
    await safe_write_audit_log(
        db,
        level="INFO",
        module="BACKEND",
        message=(
            f"用户={user.username} 角色={user.role} 操作=nav.task.stop "
            f"目标={task_id} 结果=success topic={nav_start_stop_result['topic']} "
            f"data={nav_start_stop_result['data']} ros_stop_topic={ros_stop_result['topic']} "
            f"cmd_vel_pid={cmd_vel_stop_result.get('pid')}"
        ),
    )
    return {
        "success": True,
        "task_id": task_id,
        "topic": nav_start_stop_result["topic"],
        "data": nav_start_stop_result["data"],
        "nav_start": nav_start_stop_result,
        "nav_stop": ros_stop_result,
        "task_start": task_stop_result,
        "cmd_vel_stop": cmd_vel_stop_result,
        "message": "已发布导航停止信号",
    }


@router.delete("/tasks/{task_id}")
async def nav_delete_task(
    task_id: str,
    user: AuthUserInternal = Depends(require_operator),
    db=Depends(get_db),
):
    from ...services_nav_tasks import NavTaskError, delete_nav_task

    try:
        result = delete_nav_task(task_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except NavTaskError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    await safe_write_audit_log(
        db,
        level="WARN",
        module="BACKEND",
        message=(
            f"用户={user.username} 角色={user.role} 操作=nav.task.delete "
            f"目标={task_id} 结果=success"
        ),
    )
    return result


@router.get("/state", response_model=NavStateResponse)
async def nav_get_state():
    from ...services_nav_state import get_nav_state

    return get_nav_state()


@router.post("/localization/set-pose", response_model=LocalizationPoseDTO)
async def nav_set_localization_pose(
    body: LocalizationPoseSetRequest,
    user: AuthUserInternal = Depends(require_operator),
    db=Depends(get_db),
):
    from ...services_nav_localization import save_localization_pose
    from ...services_nav_state import reset_localization_tracking, update_localization_status
    from ...services_pcd_maps import PcdMapError
    from ...lidar_mount import base_pose_to_lidar_initial_position

    bridge = get_ros_nav_bridge()
    if bridge is None:
        raise HTTPException(status_code=503, detail="ROS2 导航桥未初始化")

    def save_and_publish_pose():
        pose = save_localization_pose(body.model_dump())
        lidar_x, lidar_y, lidar_z = base_pose_to_lidar_initial_position(
            x=pose["x"],
            y=pose["y"],
            z=pose["z"],
            roll=pose["roll"],
            pitch=pose["pitch"],
            yaw=pose["yaw"],
        )
        from ...services_nav_diagnostics import diagnostics
        from ...services_nav_localization import _restart_log_path
        diagnostics.begin(_restart_log_path(), body.map_id)
        initial_pose_result = bridge.publish_initial_pose(
            x=lidar_x,
            y=lidar_y,
            z=lidar_z,
            roll=pose["roll"],
            pitch=pose["pitch"],
            yaw=pose["yaw"],
            frame_id=pose["frame_id"],
        )
        message = "[接收层] 已发布初始位姿，等待定位节点接收；实时进度见定位诊断"

        update_localization_status(
            {
                "status": "initializing",
                "frame_id": pose["frame_id"],
                "source": initial_pose_result["topic"],
                "message": message,
            }
        )
        return pose

    try:
        async with scene_publish_lock:
            # The awaiting_initialpose marker already identifies the loaded map.
            _ensure_navigation_scene(body.map_id)
            reset_localization_tracking("已发送重定位请求，等待 TF 恢复")
            pose = await asyncio.to_thread(save_and_publish_pose)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"场景不存在或缺少 ground.pcd: {body.map_id}")
    except (PcdMapError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))

    await safe_write_audit_log(
        db,
        level="INFO",
        module="BACKEND",
        message=(
            f"用户={user.username} 角色={user.role} 操作=nav.localization.set_pose "
            f"目标={body.map_id} 结果=success"
        ),
    )
    return pose


@router.post("/localization/restart", response_model=LocalizationRestartResponse)
async def nav_restart_localization(
    user: AuthUserInternal = Depends(require_operator),
    db=Depends(get_db),
    scene_id: str | None = None,
):
    from ...services_nav_localization import load_current_scene, restart_navigation_localization
    from ...services_nav_state import reset_localization_tracking, set_navigation_idle
    from ...services_nav_task_runtime import clear_nav_task_runtime
    from ...services_radar_health import check_livox_network_preflight

    previous_stop = _last_stop_generation
    try:
        # 先做无副作用的物理链路检查。雷达未连接时不能先清任务、解除急停
        # 或重置定位状态，否则一次失败的重启请求会破坏当前运行状态。
        radar_preflight = await asyncio.to_thread(check_livox_network_preflight)
        if not radar_preflight.get("ok"):
            raise RuntimeError(str(radar_preflight.get("message") or "雷达连接异常"))
        # Finish any queued selection before taking the restart snapshot.
        # Do not hold the scene lock while the ROS processes start.
        async with scene_publish_lock:
            if previous_stop != _last_stop_generation:
                raise HTTPException(status_code=409, detail="已收到停止指令，取消本次定位重启")
            scene = load_current_scene(strict=False)
            if scene_id is not None and scene_id != scene["scene_id"]:
                raise HTTPException(
                    status_code=409,
                    detail=f"页面场景 {scene_id} 与当前场景 {scene['scene_id']} 不一致，请重新选择地图",
                )
            _cancel_pending_auto_track_resume("nav_localization_restart")
            cmd_vel_estop = _clear_e_stop_for_localization_restart()
            _release_navigation_control()
            clear_nav_task_runtime()
            set_navigation_idle("导航定位已重启，等待新目标")
            reset_localization_tracking("正在重启导航定位，等待 initialpose")
        result = await asyncio.to_thread(restart_navigation_localization, scene)
    except HTTPException:
        raise
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    await safe_write_audit_log(
        db,
        level="INFO",
        module="BACKEND",
        message=(
            f"用户={user.username} 角色={user.role} 操作=nav.localization.restart "
            f"结果=success pid={result['pid']} "
            f"自动解除急停={not bool(cmd_vel_estop.get('active'))}"
        ),
    )
    return result


@router.post("/localization/stop", response_model=LocalizationStopResponse)
async def nav_stop_localization(
    user: AuthUserInternal = Depends(require_operator),
    db=Depends(get_db),
):
    """Soft-stop motion, then stop navigation and TF localization processes."""
    from ...control_service import get_control_service
    from ...services_nav_localization import (
        set_cmd_vel_estop,
        stop_cmd_vel_script,
        stop_navigation_processes,
    )
    from ...services_nav_state import (
        clear_global_path,
        clear_robot_pose,
        set_navigation_idle,
        update_localization_status,
    )
    from ...services_nav_task_runtime import clear_nav_task_runtime

    _stop_pending_navigation()
    _cancel_pending_auto_track_resume("nav_localization_stop")
    cmd_vel_estop = set_cmd_vel_estop(True, "nav_localization_stop")
    nav_stop_result: dict[str, object] | None = None

    bridge = get_ros_nav_bridge()
    if bridge is not None:
        try:
            try:
                bridge.publish_navigation_task_start(False)
            except RuntimeError:
                pass
            bridge.publish_navigation_start(False)
            nav_stop_result = bridge.publish_navigation_stop()
            bridge.publish_zero_cmd_vel(publish_count=20, interval_s=0.02)
        except RuntimeError as exc:
            nav_stop_result = {"success": False, "message": str(exc)}

    control_service = get_control_service()
    if control_service is not None:
        try:
            await control_service.send_navigation_velocity(0.0, 0.0, 0.0)
        except Exception:
            # The persistent cmd_vel clamp remains the authoritative safety
            # barrier even if the optional hardware adapter is unavailable.
            pass

    _release_navigation_control()
    cmd_vel_stop = await asyncio.to_thread(stop_cmd_vel_script)
    processes = await asyncio.to_thread(stop_navigation_processes)
    clear_nav_task_runtime()
    clear_global_path()
    clear_robot_pose()
    set_navigation_idle("导航和 TF 定位已停止")
    update_localization_status(
        {
            "status": "stopped",
            "frame_id": settings.ROS_NAV_FRAME_ID,
            "source": None,
            "message": "导航和 TF 定位已停止",
        }
    )

    await safe_write_audit_log(
        db,
        level="WARN",
        module="BACKEND",
        message=(
            f"用户={user.username} 角色={user.role} 操作=nav.localization.stop "
            f"目标=nav_tf 结果=success pids={processes.get('pids', [])} "
            "velocity_clamped=true"
        ),
    )
    return {
        "success": True,
        "running": False,
        "processes": processes,
        "cmd_vel_stop": cmd_vel_stop,
        "cmd_vel_estop": cmd_vel_estop,
        "nav_stop": nav_stop_result,
        "message": "导航和 TF 定位已停止；重新使用前请点击重启导航定位",
    }


@router.get("/localization/initialpose-ready")
async def nav_wait_initialpose_ready(
    offset: int = 0,
    timeout_s: float = 45.0,
    user: AuthUserInternal = Depends(require_operator),
):
    from ...services_nav_localization import get_relocation_process_status, wait_for_initialpose_log

    bridge = get_ros_nav_bridge()
    if bridge is None:
        raise HTTPException(status_code=503, detail="ROS2 导航桥未初始化")

    timeout = min(max(timeout_s, 1.0), 90.0)
    result = await asyncio.to_thread(wait_for_initialpose_log, offset, timeout)
    if not result["ready"]:
        raise HTTPException(status_code=504, detail=result["message"])
    relocation_status = await asyncio.to_thread(get_relocation_process_status)
    result["relocation_pid"] = relocation_status["pid"]
    result["relocation_running"] = relocation_status["running"]
    if not relocation_status["running"]:
        raise HTTPException(status_code=503, detail=relocation_status["message"])
    try:
        subscriber_result = await asyncio.to_thread(
            bridge.wait_for_initial_pose_subscribers,
            min(max(timeout_s, 1.0), 10.0),
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    if not subscriber_result["ready"]:
        raise HTTPException(status_code=504, detail=subscriber_result["message"])
    result["initialpose_subscriber_count"] = subscriber_result["subscriber_count"]
    result["initialpose_graph_subscriber_count"] = subscriber_result["graph_count"]
    result["initialpose_matched_subscriber_count"] = subscriber_result["matched_count"]
    result["initialpose_backend_publisher_count"] = subscriber_result.get("backend_publisher_count", 0)
    result["initialpose_topic"] = subscriber_result["topic"]
    result["message"] = f"{result['message']}；{subscriber_result['message']}"
    return result


@router.get("/localization/diagnostics")
async def nav_localization_diagnostics(user: AuthUserInternal = Depends(require_operator)):
    from ...services_nav_diagnostics import diagnostics
    from ...services_nav_localization import _restart_log_path, assert_navigation_runtime_ready

    def inspect():
        with diagnostics.lock:
            diagnostics.read(_restart_log_path())
            try:
                assert_navigation_runtime_ready()
                return diagnostics.snapshot(ready=True)
            except (RuntimeError, FileNotFoundError, ValueError) as exc:
                return diagnostics.snapshot(health_error=str(exc))

    return await asyncio.to_thread(inspect)


@router.get("/localization/navigation-ready")
async def nav_wait_navigation_ready(
    timeout_s: float = 45.0,
    user: AuthUserInternal = Depends(require_operator),
):
    from ...services_nav_localization import wait_navigation_runtime_ready

    # 大场景首次构建 global planner 静态图时允许等待最多 10 分钟。
    timeout = min(max(timeout_s, 1.0), 600.0)
    try:
        result = await asyncio.to_thread(wait_navigation_runtime_ready, timeout, 0.5)
    except RuntimeError as exc:
        raise HTTPException(status_code=504, detail=str(exc))

    result["ready"] = True
    result["message"] = "导航控制链路已恢复，导航和任务可用"
    return result


@router.post("/mapping/set-enabled", response_model=MappingControlResponse)
async def nav_set_mapping_enabled(
    body: MappingControlRequest,
    user: AuthUserInternal = Depends(require_operator),
    db=Depends(get_db),
):
    async with _sensor_session_lock:
        return await _nav_set_mapping_enabled_locked(body, user, db)


async def _nav_set_mapping_enabled_locked(
    body: MappingControlRequest,
    user: AuthUserInternal,
    db,
):
    from ...services_mapping import MappingError, get_mapping_service
    from ...services_rosbag_recording import get_rosbag_recording_service

    mapping_service = get_mapping_service()
    recording_service = get_rosbag_recording_service()

    try:
        stopped_recording = await asyncio.to_thread(
            recording_service.stop_before_mapping_transition,
            reason="mapping_start" if body.enabled else "mapping_stop",
        )
        if body.enabled:
            if body.scene_name is None:
                raise MappingError("请输入场景名称")
            from ...services_radar_health import check_livox_network_preflight

            try:
                # 空闲状态下 Livox 驱动不会常驻，/livox/lidar 此时不存在是正常的。
                # 建图前只能做无驱动依赖的物理链路预检；真实点云由建图脚本
                # 启动驱动后再校验，不能在驱动启动前要求 topic 已存在。
                radar_health = await asyncio.to_thread(check_livox_network_preflight)
            except Exception as exc:
                raise MappingError(f"雷达健康检查失败，已阻止启动建图：{exc}") from exc
            if not radar_health["ok"]:
                raise MappingError(f"建图未启动：{radar_health['message']}")

            _stop_pending_navigation()
            _cancel_pending_auto_track_resume("nav_mapping_start")
            _release_navigation_control()
            result = await asyncio.to_thread(mapping_service.start, body.scene_name)
            if stopped_recording is not None:
                result["message"] = f"已先停止录包；{result.get('message') or '建图已启动'}"
            await safe_write_audit_log(
                db,
                level="INFO",
                module="BACKEND",
                message=(
                    f"用户={user.username} 角色={user.role} 操作=nav.mapping.start "
                    f"场景={result['scene_name']} 目录={result['map_dir']} 结果=success pid={result['pid']}"
                ),
            )
            return result

        result = await asyncio.to_thread(mapping_service.stop, wait=False)
        if stopped_recording is not None:
            result["message"] = f"已先停止录包；{result.get('message') or '正在停止建图并保存地图'}"
        await safe_write_audit_log(
            db,
            level="INFO",
            module="BACKEND",
            message=(
                f"用户={user.username} 角色={user.role} 操作=nav.mapping.stop "
                f"场景={result['scene_name'] or '-'} 目录={result['map_dir'] or '-'} 结果=success"
            ),
        )
        return result
    except MappingError as exc:
        raise HTTPException(status_code=409 if "进行中" in str(exc) else 400, detail=str(exc))


@router.get("/mapping/status", response_model=MappingControlResponse)
async def nav_get_mapping_status(
    user: AuthUserInternal = Depends(require_operator),
):
    from ...services_mapping import get_mapping_service

    status = await asyncio.to_thread(get_mapping_service().get_status)
    running = bool(status.get("running"))
    saving = bool(status.get("saving"))
    return {
        "success": True,
        "enabled": running,
        "running": running,
        "saving": saving,
        "saved": bool(status.get("saved")),
        "scene_name": status.get("scene_name"),
        "map_dir": status.get("map_dir"),
        "pid": status.get("pid"),
        "started_at": status.get("started_at"),
        "save_started_at": status.get("save_started_at"),
        "save_elapsed_seconds": status.get("save_elapsed_seconds"),
        "save_worker_alive": status.get("save_worker_alive"),
        "save_progress": status.get("save_progress"),
        "height_refinement_state": status.get("height_refinement_state"),
        "height_refinement_reason": status.get("height_refinement_reason"),
        "map_pcd_candidates": status.get("map_pcd_candidates") or [],
        "ground_pcd_candidates": status.get("ground_pcd_candidates") or [],
        "pcd_files": status.get("pcd_files") or [],
        "origin_waypoint": status.get("origin_waypoint"),
        "origin_waypoint_error": status.get("origin_waypoint_error"),
        "message": status.get("message") or (
            "地图正在保存" if saving else "建图正在运行" if running else "建图未运行"
        ),
    }


@router.post("/rosbag/set-enabled", response_model=RosbagRecordingResponse)
async def nav_set_rosbag_recording_enabled(
    body: RosbagRecordingControlRequest,
    user: AuthUserInternal = Depends(require_operator),
    db=Depends(get_db),
):
    from ...services_mapping import get_mapping_service
    from ...services_rosbag_recording import RosbagRecordingError, get_rosbag_recording_service

    async with _sensor_session_lock:
        mapping_status = await asyncio.to_thread(get_mapping_service().get_status)
        mapping_running = bool(mapping_status.get("running"))
        mapping_saving = bool(mapping_status.get("saving"))
        recording_service = get_rosbag_recording_service()
        try:
            if body.enabled:
                if mapping_saving:
                    raise RosbagRecordingError("地图正在保存，暂不能开始录包")
                result = await asyncio.to_thread(recording_service.start, mapping_active=mapping_running)
                operation = "start"
            else:
                result = await asyncio.to_thread(recording_service.stop, reason="user")
                operation = "stop"
        except RosbagRecordingError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

        await safe_write_audit_log(
            db,
            level="INFO",
            module="BACKEND",
            message=(
                f"用户={user.username} 角色={user.role} 操作=nav.rosbag.{operation} "
                f"目录={result.get('output_dir') or '-'} 雷达模式={result.get('lidar_mode') or '-'} "
                f"结果=success"
            ),
        )
        return result


@router.get("/rosbag/status", response_model=RosbagRecordingResponse)
async def nav_get_rosbag_recording_status(
    user: AuthUserInternal = Depends(require_operator),
):
    from ...services_rosbag_recording import get_rosbag_recording_service

    del user
    return await asyncio.to_thread(get_rosbag_recording_service().get_status)


@router.post("/pcd-maps/{map_id}/waypoints/{waypoint_id}")
@router.post("/pcd-maps/{map_id}/waypoints/{waypoint_id}/go-to", response_model=NavWaypointGoToResponse)
async def nav_go_to_waypoint(
    map_id: str,
    waypoint_id: str,
    user: AuthUserInternal = Depends(require_operator),
    db=Depends(get_db),
):
    from ...control_service import get_control_service
    from ...services_nav_waypoints import get_waypoint
    from ...services_pcd_maps import PcdMapError
    from ...services_nav_localization import start_cmd_vel_script, stop_cmd_vel_script

    bridge = get_ros_nav_bridge()
    if bridge is None:
        raise HTTPException(status_code=503, detail="ROS2 导航桥未初始化")

    try:
        waypoint = get_waypoint(map_id, waypoint_id)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"场景不存在或缺少 ground.pcd: {map_id}")
    except KeyError:
        raise HTTPException(status_code=404, detail=f"导航点不存在: {waypoint_id}")
    except PcdMapError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    _ensure_navigation_scene(map_id, allow_starting=True)
    _ensure_localization_ready_for_navigation()
    request_generation = advance_navigation_generation()
    _go_to_waypoint_inflight[request_generation] = (map_id, waypoint_id)
    try:
        try:
            await _ensure_navigation_runtime_ready()
            async with _navigation_start_lock:
                _check_pending_navigation(request_generation, map_id)
                # Cancel the old inspection task only once the replacement is valid.
                _cancel_pending_auto_track_resume("nav_go_to")
                try:
                    stop_task_result = bridge.publish_navigation_task_start(False)
                except RuntimeError:
                    stop_task_result = None

                control_service = get_control_service()
                if control_service is None:
                    raise RuntimeError("控制服务未就绪")
                motion_prepare_result = await control_service.prepare_navigation_motion()
                _check_pending_navigation(request_generation, map_id)
                try:
                    with _resume_for_launch(bridge):
                        cmd_vel_result = await asyncio.to_thread(start_cmd_vel_script)
                        async with scene_publish_lock:
                            _check_pending_navigation(request_generation, map_id)
                            _ensure_localization_ready_for_navigation()
                            _request_navigation_control()
                            goal_result = await asyncio.to_thread(bridge.publish_goal_xyz_yaw, waypoint)
                except (RuntimeError, ValueError):
                    _release_navigation_control()
                    await asyncio.to_thread(stop_cmd_vel_script)
                    raise
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        await safe_write_audit_log(
            db,
            level="INFO",
            module="BACKEND",
            message=(
                f"用户={user.username} 角色={user.role} 操作=nav.go_to "
                f"目标={waypoint_id} map={map_id} 结果=success "
                f"clicked_point_topic={goal_result['xyz_topic']} yaw_topic={goal_result['yaw_topic']} "
                f"stop_task_topic={stop_task_result['topic'] if stop_task_result else 'unavailable'} "
                f"goal_z={float(goal_result['z']):.3f} "
                f"nav_start=not_published cmd_vel_pid={cmd_vel_result.get('pid')}"
            ),
        )
        return {
            "success": True,
            "topic": goal_result["xyz_topic"],
            "waypoint_id": waypoint["id"],
            "xyz_topic": goal_result["xyz_topic"],
            "yaw_topic": goal_result["yaw_topic"],
            "goal": goal_result,
            "stop_task": stop_task_result,
            "cmd_vel": cmd_vel_result,
            "motion_prepare": motion_prepare_result,
            "message": "新单点目标已替换旧目标，正在规划路径",
        }
    finally:
        _go_to_waypoint_inflight.pop(request_generation, None)


@router.post("/e-stop")
async def nav_emergency_stop(
    user: AuthUserInternal = Depends(require_operator),
    db=Depends(get_db),
):
    from ...control_service import get_control_service
    from ...services_nav_localization import set_cmd_vel_estop
    from ...services_nav_state import clear_global_path, set_navigation_idle
    control_service = get_control_service()

    try:
        _stop_pending_navigation()
        _cancel_pending_auto_track_resume("nav_e_stop")
        cmd_vel_estop_result = set_cmd_vel_estop(True, "nav_e_stop")
        cmd_vel_zero_result = None
        bridge = get_ros_nav_bridge()
        if bridge is not None:
            try:
                try:
                    bridge.publish_navigation_task_start(False)
                except RuntimeError:
                    pass
                bridge.publish_navigation_start(False)
                ros_stop_result = bridge.publish_navigation_stop()
                cmd_vel_zero_result = bridge.publish_zero_cmd_vel(publish_count=20, interval_s=0.02)
            except RuntimeError as exc:
                ros_stop_result = {
                    "success": False,
                    "message": str(exc),
                }
                cmd_vel_zero_result = {
                    "success": False,
                    "message": str(exc),
                }
        else:
            ros_stop_result = {
                "success": False,
                "message": "ROS2 导航桥未初始化",
            }
        _release_navigation_control()
        control_zero_sent = None
        if control_service is not None:
            control_zero_sent = await control_service.send_navigation_velocity(0.0, 0.0, 0.0)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))

    clear_global_path()
    set_navigation_idle("导航已软停：速度已归零，导航定位进程保持运行")
    await safe_write_audit_log(
        db,
        level="WARN",
        module="BACKEND",
        message=(
            f"用户={user.username} 角色={user.role} 操作=nav.e_stop 目标=nav 结果=success "
            f"soft_stop=true control_zero_sent={control_zero_sent} "
            f"cmd_vel_estop={cmd_vel_estop_result.get('active') if isinstance(cmd_vel_estop_result, dict) else 'N/A'} "
            "navigation_processes_preserved=true"
        ),
    )
    return {
        "success": True,
        "message": "导航已软停：全速度为 0，导航定位进程保持运行",
        "topic": cmd_vel_zero_result.get("topic") if isinstance(cmd_vel_zero_result, dict) else None,
        "control_zero": {
            "sent": control_zero_sent,
            "linear": {"x": 0.0, "y": 0.0, "z": 0.0},
            "angular": {"x": 0.0, "y": 0.0, "z": 0.0},
        },
        "cmd_vel_estop": cmd_vel_estop_result,
        "cmd_vel_zero": cmd_vel_zero_result,
        "nav_stop": ros_stop_result,
        "navigation_processes_preserved": True,
    }
