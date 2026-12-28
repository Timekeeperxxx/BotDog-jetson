import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  createWaypoint,
  createFence,
  deleteFence,
  deleteWaypoint,
  goToWaypoint,
  listWaypoints,
  listFences,
  setFenceEnabled,
  deletePcdScene,
  checkRadarHealth,
  getNavAutoTrackMode,
  getRosbagRecordingStatus,
  restartNavigationLocalization,
  setLocalizationPose,
  setNavAutoTrackMode,
  setRosbagRecordingEnabled,
  stopNavigationLocalization,
  triggerNavSoftStop,
  waitInitialposeReady,
} from '../api/pcdMapApi'
import { detectWebGLSupport } from '../components/pcd/webglSupport'
import { NO_HEIGHT_CLIP, type HeightClip } from '../components/pcd/PointCloudHeightClip'
import { useRobotControl } from '../hooks/useRobotControl'
import { useKeyboardRobotControl } from '../hooks/useKeyboardRobotControl'
import { useFenceDetection } from '../hooks/useFenceDetection'
import { useBotDogWebSocket } from '../hooks/useBotDogWebSocket'
import { useNavWebSocket } from '../hooks/useNavWebSocket'
import { useMappingCloudWebSocket } from '../hooks/useMappingCloudWebSocket'
import { hasAuthSession, hasRole, useAuthState } from '../stores/authStore'
import type {
  LocalizationPosePayload,
  NavWaypoint,
  NavFence,
  PcdSceneItem,
  RosbagRecordingResponse,
} from '../types/pcdMap'
import { validateWaypointName } from '../utils/navWaypointValidation'
import { MIN_MAPPING_RUNTIME_SECONDS, useNavMappingControls } from './nav/useNavMappingControls'
import { useNavPointCloudViewModel } from './nav/useNavPointCloudViewModel'
import { useLocalizationDiagnostics } from './nav/useLocalizationDiagnostics'
import { useNavScenes } from './nav/useNavScenes'
import { loadPointCloudPreferences, loadSceneHeightClip, savePointCloudPreferences, saveSceneHeightClip } from './nav/pointCloudPreferences'
import { useNavTasks } from './nav/useNavTasks'
import {
  GoToWaypointConfirmDialog,
  MappingStartDialog,
  MappingStopConfirmDialog,
  SceneDeleteConfirmDialog,
} from './nav/NavPageDialogs'
import { NavDrawerCluster } from './nav/NavDrawerCluster'
import { NavMainViewer } from './nav/NavMainViewer'
import type { MapRegionOverlay } from '../components/pcd/MapRegionOverlay'
import { NavAccessZonesPanel } from './nav/NavAccessZonesPanel'
import { useNavAccessZones } from './nav/useNavAccessZones'
import { MapLoadingProgress } from './nav/MapLoadingProgress'
import { NavMessageCenter, SceneInfoDrawer } from './nav/NavPageStatusPanels'
import { NavPageHeader, NavRightRail, type NavRailTab } from './nav/NavPageShell'
import { NavToolStrip, type PcdLayerVisibility } from './nav/NavToolStrip'
import {
  formatRestartHealthLog,
  getNavigationStatusNotice,
  getRelocationNotice,
  summarizeLocalizationStatus,
} from './nav/navPageUtils'
import type { LogItem, RelocationPromptState } from './nav/navPageUtils'

type OperationNotice = {
  title: string
  message: string
  kind: 'info' | 'error'
}

export function PcdMapDemoPage() {
  useAuthState()
  const canOperate = hasAuthSession() && hasRole('operator')
  const canManageAccessZones = hasAuthSession() && hasRole('admin')
  const [activeRailTab, setActiveRailTab] = useState<NavRailTab>('waypoints')
  const [rightRailOpen, setRightRailOpen] = useState(true)
  const accessPanelOpen = rightRailOpen && activeRailTab === 'regions'
  const fenceDetection = useFenceDetection()
  const [pcdLayerPanelOpen, setPcdLayerPanelOpen] = useState(false)
  const [pointCloudPreferences, setPointCloudPreferences] = useState(loadPointCloudPreferences)
  const { pcdLayerVisibility, wallColorMode, pointCloudQualityMode, pointSize, intensityPreference } = pointCloudPreferences
  const [heightClip, setHeightClip] = useState<HeightClip>(NO_HEIGHT_CLIP)
  useEffect(() => savePointCloudPreferences(pointCloudPreferences), [pointCloudPreferences])
  const [waypoints, setWaypoints] = useState<NavWaypoint[]>([])
  const [fences, setFences] = useState<NavFence[]>([])
  const [fencesVisible, setFencesVisible] = useState(true)
  const [addMode, setAddMode] = useState(false)
  const [fenceMode, setFenceMode] = useState(false)
  const [activeDrawer, setActiveDrawer] = useState<'task' | 'map' | null>(null)
  const [infoOpen, setInfoOpen] = useState(false)
  const [followRobot, setFollowRobot] = useState(false)
  const [toolMode, setToolMode] = useState<'none' | 'obstacle' | 'pose'>('none')
  const [navigatingWaypointId, setNavigatingWaypointId] = useState<string | null>(null)
  const [goToSending, setGoToSending] = useState(false)
  const goToRequestSequenceRef = useRef(0)
  const [softStopSending, setSoftStopSending] = useState(false)
  const [localizationStopSending, setLocalizationStopSending] = useState(false)
  const [restartLocalizationSending, setRestartLocalizationSending] = useState(false)
  const [radarChecking, setRadarChecking] = useState(false)
  const [rosbagLoading, setRosbagLoading] = useState(false)
  const [rosbagStatus, setRosbagStatus] = useState<RosbagRecordingResponse | null>(null)
  const [navAutoTrackEnabled, setNavAutoTrackEnabled] = useState(false)
  const [navAutoTrackLoading, setNavAutoTrackLoading] = useState(false)
  const [relocationPrompt, setRelocationPrompt] = useState<RelocationPromptState>({
    status: 'idle',
    message: '',
  })
  const [keyboardControlEnabled, setKeyboardControlEnabled] = useState(false)
  const [viewCenterPosition, setViewCenterPosition] = useState<{ x: number; y: number } | null>(null)
  const [mouseMapPosition, setMouseMapPosition] = useState<{ x: number; y: number } | null>(null)
  const [logs, setLogs] = useState<LogItem[]>([])
  const [logsExpanded, setLogsExpanded] = useState(false)
  const [operationNotice, setOperationNotice] = useState<OperationNotice | null>(null)
  const operationNoticeTimerRef = useRef<number | null>(null)
  const [webglSupported, setWebglSupported] = useState(true)
  const [sceneDeleteConfirm, setSceneDeleteConfirm] = useState<PcdSceneItem | null>(null)
  // ── 高危操作确认 ──
  const [goToConfirm, setGoToConfirm] = useState<NavWaypoint | null>(null)
  const { telemetry } = useBotDogWebSocket()
  const localizationRequestRef = useRef(0)
  const restartWaitingForScene = useRef(false)
  const cancelLocalizationRequest = useCallback(() => { localizationRequestRef.current += 1 }, [])
  useEffect(() => cancelLocalizationRequest, [cancelLocalizationRequest])
  const navWs = useNavWebSocket()
  const { robotPose, globalPath, taskRoute, executionPath, localizationStatus, navigationStatus, setInitialState } = navWs
  const {
    startCommand,
    releaseCommand,
    stopCommand,
    isControlling,
    currentCmd,
    lastResult,
    resultMessage,
  } = useRobotControl()

  const { linearSpeed, resetSpeeds: resetKeyboardSpeeds, turnSpeed } = useKeyboardRobotControl({
    canOperate,
    enabled: keyboardControlEnabled && !accessPanelOpen,
    isControlling,
    currentCmd,
    startCommand,
    releaseCommand,
    stopCommand,
  })

  const addLog = useCallback((message: string, level: LogItem['level'] = 'info') => {
    const timestamp = Date.now()
    setLogs((items) => [
      { id: timestamp + Math.random(), level, timestamp, message },
      ...items,
    ].slice(0, 30))

    setOperationNotice({
      title: level === 'error' ? '操作异常' : '操作反馈',
      message,
      kind: level,
    })
    if (operationNoticeTimerRef.current !== null) {
      window.clearTimeout(operationNoticeTimerRef.current)
    }
    operationNoticeTimerRef.current = window.setTimeout(() => {
      setOperationNotice(null)
      operationNoticeTimerRef.current = null
    }, level === 'error' ? 9000 : 5000)
  }, [])

  useEffect(() => () => {
    if (operationNoticeTimerRef.current !== null) {
      window.clearTimeout(operationNoticeTimerRef.current)
    }
  }, [])

  useEffect(() => {
    if (!canOperate || navAutoTrackLoading) return
    let cancelled = false
    let timer: number | undefined

    const syncNavAutoTrackMode = async () => {
      try {
        const result = await getNavAutoTrackMode()
        if (!cancelled) setNavAutoTrackEnabled(result.auto_track_enabled)
      } catch (error) {
        if (!cancelled) {
          addLog(error instanceof Error ? error.message : '读取导航自动跟踪状态失败', 'error')
        }
      } finally {
        if (!cancelled) timer = window.setTimeout(() => void syncNavAutoTrackMode(), 1500)
      }
    }

    void syncNavAutoTrackMode()
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [addLog, canOperate, navAutoTrackLoading, fenceDetection.status?.enabled])

  useEffect(() => {
    if (!canOperate) {
      setRosbagStatus(null)
      return
    }

    let cancelled = false
    const syncRosbagStatus = async (reportError: boolean) => {
      try {
        const status = await getRosbagRecordingStatus()
        if (!cancelled) setRosbagStatus(status)
      } catch (error) {
        if (!cancelled && reportError) {
          addLog(error instanceof Error ? error.message : '读取录包状态失败', 'error')
        }
      }
    }

    void syncRosbagStatus(true)
    const timer = window.setInterval(() => void syncRosbagStatus(false), 2000)
    return () => {
      cancelled = true
      window.clearInterval(timer)
    }
  }, [addLog, canOperate])

  const formatRestartHealth = formatRestartHealthLog

  const handleSceneChanging = useCallback(() => {
    setRelocationPrompt({ status: 'idle', message: '' })
    setOperationNotice(null)
    setAddMode(false)
    setFenceMode(false)
    setActiveRailTab('waypoints')
    setFences([])
    setInitialState({
      robotPose: null,
      globalPath: null,
      executionPath: null,
      localizationStatus: {
        status: 'initializing',
        frame_id: 'map',
        source: null,
        message: '场景已切换，等待重新定位',
        timestamp: Date.now() / 1000,
      },
    })
  }, [setInitialState])

  const {
    scenes,
    root,
    selectedSceneId,
    getConfirmedSceneId,
    selectedSceneReady,
    selectedSceneNavigable,
    selectedSceneMessage,
    metadata,
    preview,
    tileManifest,
    loading,
    cloudPreparation,
    refreshScenes,
    selectScene,
    previewLayers,
    topDownLayers,
  } = useNavScenes({
    setInitialState,
    onWaypointsLoaded: setWaypoints,
    onFencesLoaded: setFences,
    onLog: addLog,
    onSceneSelecting: cancelLocalizationRequest,
    onSceneChanging: handleSceneChanging,
  })

  const accessEditor = useNavAccessZones(selectedSceneId, hasAuthSession(), canManageAccessZones, addLog)

  useEffect(() => {
    setHeightClip(loadSceneHeightClip(selectedSceneId))
  }, [selectedSceneId])

  const handleHeightClip = useCallback((value: HeightClip) => {
    setHeightClip(value)
    if (selectedSceneId) saveSceneHeightClip(selectedSceneId, value)
  }, [selectedSceneId])

  const sceneDisplayPointCount = useMemo(() => {
    if (!tileManifest) return null
    if (tileManifest.potree) return tileManifest.potree.layers.reduce((sum, layer) => sum + layer.point_count, 0)
    const tier = pointCloudQualityMode === 'performance'
      ? 'performance'
      : pointCloudQualityMode === 'quality'
        ? 'original'
        : 'balanced'
    return tileManifest.nodes.reduce((sum, node) => sum + node[tier].point_count, 0)
  }, [pointCloudQualityMode, tileManifest])
  const {
    closeMappingDialog,
    dismissMappingNotice,
    mappingNotice,
    confirmStopMapping,
    handleConfirmStartMapping,
    handleToggleMapping,
    mappingActive,
    mappingDialogOpen,
    mappingPreflightChecking,
    mappingSceneError,
    mappingSceneName,
    mappingSaving,
    mappingSaveStatus,
    mappingProgressError,
    mappingSending,
    mappingSessionInfo,
    mappingStopConfirmOpen,
    setMappingSceneError,
    setMappingSceneName,
    setMappingStopConfirmOpen,
  } = useNavMappingControls({
    addLog,
    canOperate,
    refreshScenes,
  })
  const { mappingCloudPoints, liveMappingCloudPoints } = useMappingCloudWebSocket(mappingActive)

  useEffect(() => {
    setWebglSupported(detectWebGLSupport())
  }, [])

  const handleAddWaypoint = useCallback(async (pos: { x: number; y: number; z: number; yaw: number }) => {
    if (!selectedSceneId) return
    if (!selectedSceneNavigable) {
      addLog('当前场景缺少 ground.pcd，不能用于导航', 'error')
      return
    }

    setAddMode(false)
    const defaultName = `巡检点${waypoints.length + 1}`
    const name = window.prompt('导航点名称', defaultName)?.trim()
    if (!name) {
      addLog('已退出标点，未保存导航点')
      return
    }

    const validatedName = validateWaypointName(name, waypoints.map((waypoint) => waypoint.name))
    if (!validatedName.ok) {
      addLog(validatedName.message, 'error')
      return
    }

    try {
      const created = await createWaypoint(selectedSceneId, {
        name: validatedName.value,
        x: pos.x,
        y: pos.y,
        z: pos.z,
        yaw: pos.yaw,
        frame_id: 'map',
      })
      const nextWaypoints = await listWaypoints(selectedSceneId)
      setWaypoints(nextWaypoints.items)
      addLog(
        `已保存导航点 ${validatedName.value}: x=${created.x.toFixed(3)}, y=${created.y.toFixed(3)}, z=${created.z.toFixed(3)}, yaw=${created.yaw.toFixed(3)}`,
      )
    } catch (error) {
      addLog(error instanceof Error ? error.message : '保存导航点失败', 'error')
    }
  }, [addLog, selectedSceneId, selectedSceneNavigable, waypoints])

  const diagnostic = useLocalizationDiagnostics(selectedSceneId, canOperate && ['idle', 'nav-waiting', 'nav-ready'].includes(relocationPrompt.status))
  const diagnosticNotice = diagnostic && diagnostic.phase !== 'idle'
    ? { title: diagnostic.level === 'error' ? '定位诊断 · 需要处理' : diagnostic.phase === 'ready' ? '定位与导航已就绪' : '定位诊断 · 进行中', message: diagnostic.message }
    : null
  const displayLocalizationStatus = diagnosticNotice && diagnostic
    ? { status: diagnostic.phase === 'ready' ? 'ok' : 'initializing', message: diagnostic.message, frame_id: 'map', source: 'diagnostics', timestamp: Date.now() / 1000 }
    : relocationPrompt.status !== 'idle'
      ? { status: 'initializing', message: relocationPrompt.message, frame_id: 'map', source: 'frontend', timestamp: Date.now() / 1000 }
      : localizationStatus

  const relocationNotice = getRelocationNotice(relocationPrompt)
  const waypointModeNotice = addMode
    ? { title: '3D ground 标点', message: '在 3D 蓝色 ground.pcd 上按住并拖动确定朝向。' }
    : null
  const fenceModeNotice = fenceMode
    ? { title: '两点式围栏标记', message: '在 3D 地面依次点击围栏起点和终点；第二次点击后自动保存。' }
    : null
  const poseModeNotice = toolMode === 'pose'
    ? { title: '重定位模式', message: '在 3D 蓝色 ground.pcd 上按住当前位置，拖动确定朝向。' }
    : null
  const localizationNotice = displayLocalizationStatus && displayLocalizationStatus.status !== 'ok'
    ? { title: '定位尚未就绪', message: summarizeLocalizationStatus(displayLocalizationStatus.status, displayLocalizationStatus.message) }
    : null
  const navigationNotice = getNavigationStatusNotice(navigationStatus)
  const stateNotice = (diagnostic?.phase === 'ready' ? navigationNotice : null) ?? diagnosticNotice ?? relocationNotice ?? fenceModeNotice ?? waypointModeNotice ?? poseModeNotice ?? localizationNotice ?? navigationNotice
  const stateNoticeKind = diagnostic?.phase === 'ready' && navigationNotice
    ? navigationNotice.kind
    : diagnosticNotice
    ? diagnostic?.level === 'error' ? 'error' : diagnostic?.phase === 'ready' ? 'ready' : 'waiting'
    : relocationPrompt.status !== 'idle'
    ? ['nav-waiting', 'localized'].includes(relocationPrompt.status)
      ? 'waiting'
      : relocationPrompt.status === 'nav-ready'
        ? 'ready'
        : relocationPrompt.status
    : addMode || fenceMode || toolMode === 'pose'
      ? 'ready'
      : localizationNotice
        ? 'waiting'
        : navigationNotice?.kind ?? 'idle'
  const savingNotice = mappingSaving
    ? {
        title: `地图正在后台保存：${mappingSaveStatus?.save_progress?.label || '等待保存开始'}`,
        message: mappingProgressError || `${mappingSessionInfo?.sceneName || '当前场景'}：${mappingSaveStatus?.save_progress?.detail || '正在完成地图、地形与高度优化，请查看底部保存状态。'} 请勿关闭设备，完成后会在此提示。`,
        kind: 'waiting',
      }
    : null
  const mappingStatusNotice = savingNotice ?? mappingNotice
  const currentNotice = operationNotice?.kind === 'error'
    ? operationNotice
    : mappingStatusNotice ?? stateNotice ?? operationNotice
  const currentNoticeKind = currentNotice === operationNotice
    ? operationNotice?.kind ?? 'idle'
    : currentNotice === mappingStatusNotice
      ? mappingStatusNotice?.kind ?? 'idle'
      : stateNoticeKind

  const handleSetPose = useCallback(async (pos: { x: number; y: number; z: number; yaw: number }) => {
    if (!selectedSceneId) return
    if (!canOperate || !selectedSceneNavigable) {
      addLog('当前场景缺少 ground.pcd，不能用于导航', 'error')
      return
    }

    const payload: LocalizationPosePayload = {
      map_id: selectedSceneId,
      x: pos.x,
      y: pos.y,
      z: pos.z,
      yaw: pos.yaw,
      frame_id: 'map',
    }

    const request = ++localizationRequestRef.current
    try {
      setOperationNotice(null)
      setRelocationPrompt({ status: 'localized', message: '[接收层] 正在提交初始位姿' })
      setInitialState({
        robotPose: null,
        globalPath: null,
        executionPath: null,
        localizationStatus: {
          status: 'initializing',
          frame_id: 'map',
          source: '/initialpose',
          message: '已发送重定位，等待 TF 恢复',
          timestamp: Date.now() / 1000,
        },
      })
      const pose = await setLocalizationPose(payload)
      if (request !== localizationRequestRef.current) return
      setToolMode('none')
      setRelocationPrompt({
        status: 'nav-waiting',
        message: '[接收层] 初始位姿已发送，等待本轮实时诊断。',
      })
      addLog(
        `已发送重定位: x=${pose.x.toFixed(3)}, y=${pose.y.toFixed(3)}, z=${pose.z.toFixed(3)}, yaw=${pose.yaw.toFixed(3)}`,
      )
    } catch (error) {
      if (request !== localizationRequestRef.current) return
      const message = error instanceof Error
        ? error.message
        : '设置重定位位姿失败'
      setRelocationPrompt({
        status: 'error',
        message,
      })
      addLog(message, 'error')
    }
  }, [
    addLog,
    canOperate,
    selectedSceneId,
    selectedSceneNavigable,
    setInitialState,
  ])

  const handleDeleteWaypoint = useCallback(async (waypointId: string) => {
    if (!selectedSceneId) return

    try {
      await deleteWaypoint(selectedSceneId, waypointId)
      const nextWaypoints = await listWaypoints(selectedSceneId)
      setWaypoints(nextWaypoints.items)
      addLog(`已删除导航点 ${waypointId}`)
    } catch (error) {
      addLog(error instanceof Error ? error.message : '删除导航点失败', 'error')
    }
  }, [addLog, selectedSceneId])

  const handleAddFence = useCallback(async (
    start: { x: number; y: number },
    end: { x: number; y: number },
  ) => {
    if (!selectedSceneId || !selectedSceneNavigable) {
      addLog('当前场景缺少 ground.pcd，不能添加围栏', 'error')
      return
    }
    try {
      const created = await createFence(selectedSceneId, { start, end, enabled: true })
      const next = await listFences(selectedSceneId)
      setFences(next.items)
      setFenceMode(false)
      addLog(
        `已保存围栏 ${created.id}: (${created.start.x.toFixed(3)}, ${created.start.y.toFixed(3)}) → (${created.end.x.toFixed(3)}, ${created.end.y.toFixed(3)})`,
      )
    } catch (error) {
      addLog(error instanceof Error ? error.message : '保存围栏失败', 'error')
    }
  }, [addLog, selectedSceneId, selectedSceneNavigable])

  const handleDeleteFence = useCallback(async (fenceId: string) => {
    if (!selectedSceneId) return
    try {
      await deleteFence(selectedSceneId, fenceId)
      const next = await listFences(selectedSceneId)
      setFences(next.items)
      addLog(`已删除围栏 ${fenceId}`)
    } catch (error) {
      addLog(error instanceof Error ? error.message : '删除围栏失败', 'error')
    }
  }, [addLog, selectedSceneId])

  const handleToggleFenceEnabled = useCallback(async (fenceId: string, enabled: boolean) => {
    if (!selectedSceneId) return
    try {
      await setFenceEnabled(selectedSceneId, fenceId, enabled)
      const next = await listFences(selectedSceneId)
      setFences(next.items)
      addLog(`已${enabled ? '启用' : '禁用'}围栏 ${fenceId}`)
    } catch (error) {
      addLog(error instanceof Error ? error.message : '更新围栏状态失败', 'error')
    }
  }, [addLog, selectedSceneId])

  // 中间层：拦截 go-to，先弹确认框
  const requestGoToWaypoint = useCallback((waypointId: string) => {
    if (!canOperate) return
    const waypoint = waypoints.find((item) => item.id === waypointId)
    if (!waypoint) return
    setGoToConfirm(waypoint)
  }, [canOperate, waypoints])

  const handleGoToWaypoint = useCallback(async (waypointId: string) => {
    if (!selectedSceneId) {
      setGoToConfirm(null)
      return
    }
    if (!canOperate || !selectedSceneNavigable) {
      addLog('当前场景缺少 ground.pcd，不能用于导航', 'error')
      setGoToConfirm(null)
      return
    }

    const waypoint = waypoints.find((item) => item.id === waypointId)
    if (!waypoint) {
      addLog(`导航点不存在：${waypointId}`, 'error')
      setGoToConfirm(null)
      return
    }

    const requestSequence = ++goToRequestSequenceRef.current
    const isCurrentRequest = () => requestSequence === goToRequestSequenceRef.current
    setGoToSending(true)
    setNavigatingWaypointId(waypointId)
    setGoToConfirm(null)
    setInitialState({
      globalPath: null,
      executionPath: null,
      navigationStatus: {
        status: 'planning',
        target_waypoint_id: waypoint.id,
        target_name: waypoint.name,
        message: (
          `新目标已替换旧目标，正在规划：`
          + `x=${waypoint.x.toFixed(3)}, y=${waypoint.y.toFixed(3)}, z=${waypoint.z.toFixed(3)}`
        ),
        timestamp: Date.now() / 1000,
        source: '/clicked_point',
      },
    })
    try {
      const result = await goToWaypoint(selectedSceneId, waypointId)
      if (!isCurrentRequest()) return
      addLog(`已发布导航目标 ${waypoint.name} 到 ${result.topic}`)
    } catch (error) {
      if (!isCurrentRequest()) return
      const message = error instanceof Error ? error.message : '发布导航目标失败'
      setInitialState({
        navigationStatus: {
          status: 'error',
          target_waypoint_id: waypoint.id,
          target_name: waypoint.name,
          message,
          timestamp: Date.now() / 1000,
          error_code: 'GOAL_PUBLISH_FAILED',
          source: 'frontend',
        },
      })
      addLog(message, 'error')
    } finally {
      if (isCurrentRequest()) {
        setGoToSending(false)
        setNavigatingWaypointId(null)
      }
    }
  }, [addLog, canOperate, selectedSceneId, selectedSceneNavigable, setInitialState, waypoints])

  const handleSoftStop = useCallback(async () => {
    if (!canOperate) return
    if (softStopSending || localizationStopSending) return
    if (restartWaitingForScene.current) cancelLocalizationRequest()
    setKeyboardControlEnabled(false)
    stopCommand()
    setSoftStopSending(true)
    try {
      const result = await triggerNavSoftStop()
      setNavigatingWaypointId(null)
      setInitialState({
        globalPath: null,
        executionPath: null,
        navigationStatus: {
          status: 'idle',
          target_waypoint_id: null,
          target_name: null,
          message: '已执行导航软停（全速度为 0）',
          timestamp: Date.now() / 1000,
        },
      })
      addLog(`已执行导航软停：${result.message}`, 'error')
    } catch (error) {
      addLog(error instanceof Error ? error.message : '执行导航软停失败', 'error')
    } finally {
      setSoftStopSending(false)
    }
  }, [addLog, cancelLocalizationRequest, canOperate, localizationStopSending, setInitialState, softStopSending, stopCommand])

  const handleStopNavigationLocalization = useCallback(async () => {
    if (!canOperate || softStopSending || localizationStopSending) return
    setKeyboardControlEnabled(false)
    stopCommand()
    const confirmed = window.confirm(
      '将先把速度归零，再停止导航、雷达重定位和 TF 发布。重新使用前需要点击“重启导航定位”。确认继续吗？',
    )
    if (!confirmed) return

    cancelLocalizationRequest()
    setRelocationPrompt({ status: 'idle', message: '' })
    setLocalizationStopSending(true)
    try {
      const result = await stopNavigationLocalization()
      setNavigatingWaypointId(null)
      setToolMode('none')
      setFollowRobot(false)
      setInitialState({
        robotPose: null,
        globalPath: null,
        executionPath: null,
        localizationStatus: {
          status: 'stopped',
          frame_id: 'map',
          source: null,
          message: '导航和 TF 定位已停止',
          timestamp: Date.now() / 1000,
        },
        navigationStatus: {
          status: 'idle',
          target_waypoint_id: null,
          target_name: null,
          message: result.message,
          timestamp: Date.now() / 1000,
        },
      })
      addLog(result.message)
    } catch (error) {
      addLog(error instanceof Error ? error.message : '停止导航和 TF 定位失败', 'error')
    } finally {
      setLocalizationStopSending(false)
    }
  }, [addLog, cancelLocalizationRequest, canOperate, localizationStopSending, setInitialState, softStopSending, stopCommand])

  const handleRestartNavigationLocalization = useCallback(async () => {
    if (!canOperate) return
    if (restartLocalizationSending) return

    const request = ++localizationRequestRef.current
    setRestartLocalizationSending(true)
    restartWaitingForScene.current = true
    try {
      const sceneId = await getConfirmedSceneId()
      restartWaitingForScene.current = false
      if (request !== localizationRequestRef.current) return
      if (!sceneId || !scenes.find(scene => scene.id === sceneId)?.navigable) {
        addLog('当前场景缺少 ground.pcd，不能用于导航定位', 'error')
        return
      }
      setOperationNotice(null)
      setAddMode(false)
      setFenceMode(false)
      setToolMode('none')
      setRelocationPrompt({
        status: 'restarting',
        message: '正在重启导航定位进程',
      })
      const result = await restartNavigationLocalization(sceneId)
      if (request !== localizationRequestRef.current) return
      if (!result.success || !result.running || !result.startup_ready) {
        throw new Error(result.message || '导航定位关键进程未就绪')
      }
      addLog(formatRestartHealth(result), result.navigation_ready || result.startup_ready ? 'info' : 'error')
      setRelocationPrompt({
        status: 'waiting',
        message: '正在等待 Super-LIO initialpose 接收状态',
      })
      addLog('导航定位进程已拉起，正在等待 Super-LIO initialpose 接收状态')

      const ready = await waitInitialposeReady(result.initialpose_wait_log_offset ?? 0, 60)
      if (request !== localizationRequestRef.current) return
      setToolMode('pose')
      setRelocationPrompt({
        status: 'ready',
        message: ready.message,
      })
      addLog(`${ready.message}，已自动进入重定位标记模式`)
    } catch (error) {
      if (request !== localizationRequestRef.current) return
      const message = error instanceof Error && error.name === 'AbortError'
        ? '重启导航定位请求超时，后端可能仍在执行，请查看 restart_navigation_localization.log'
        : error instanceof Error
          ? error.message
          : '重启导航定位失败'
      setRelocationPrompt({
        status: 'error',
        message,
      })
      addLog(message, 'error')
    } finally {
      restartWaitingForScene.current = false
      setRestartLocalizationSending(false)
    }
  }, [addLog, canOperate, formatRestartHealth, getConfirmedSceneId, restartLocalizationSending, scenes])

  const requestDeleteScene = useCallback((scene: PcdSceneItem) => {
    setSceneDeleteConfirm(scene)
  }, [])

  const handleDeleteScene = useCallback(async () => {
    if (!sceneDeleteConfirm) return
    try {
      const result = await deletePcdScene(sceneDeleteConfirm.id)
      const removedTasks = result.cleanup?.tasks?.removed_count ?? 0
      const removedWaypoints = result.cleanup?.waypoints?.removed_items ?? 0
      const removedFences = result.cleanup?.fences?.removed_items ?? 0
      addLog(`已删除场景文件夹 ${sceneDeleteConfirm.id}，清理导航点 ${removedWaypoints} 个、围栏 ${removedFences} 条，任务 ${removedTasks} 个`)
      setSceneDeleteConfirm(null)
      await refreshScenes()
    } catch (error) {
      addLog(error instanceof Error ? error.message : '删除场景失败', 'error')
    }
  }, [addLog, refreshScenes, sceneDeleteConfirm])

  const handleToolMode = useCallback((nextMode: 'obstacle' | 'pose') => {
    setToolMode((current) => {
      const resolved = current === nextMode ? 'none' : nextMode
      if (resolved !== 'none') {
        setAddMode(false)
        setFenceMode(false)
        setActiveRailTab('waypoints')
      }
      addLog(
        resolved === 'none'
          ? '已退出工具模式'
          : resolved === 'obstacle'
            ? '已切换到添加障碍物模式'
            : '已切换到重定位模式，在地图上点选机器人当前位置',
      )
      return resolved
    })
  }, [addLog])

  const handleToggleFollowRobot = useCallback(() => {
    setFollowRobot((value) => {
      const nextValue = !value
      addLog(nextValue ? '已开启视角跟随' : '已关闭视角跟随')
      return nextValue
    })
  }, [addLog])

  const handleTogglePcdLayer = useCallback((layer: keyof PcdLayerVisibility) => {
    setPointCloudPreferences((value) => ({
      ...value,
      pcdLayerVisibility: {
        ...value.pcdLayerVisibility,
        [layer]: !value.pcdLayerVisibility[layer],
      },
    }))
  }, [])

  const handleToggleKeyboardControl = useCallback(() => {
    if (keyboardControlEnabled) resetKeyboardSpeeds()
    setKeyboardControlEnabled((value) => !value)
  }, [keyboardControlEnabled, resetKeyboardSpeeds])

  const handleToggleWaypointMode = useCallback(() => {
    setAddMode((value) => {
      const nextValue = !value
      if (nextValue) {
        setToolMode('none')
        setFenceMode(false)
        setActiveRailTab('waypoints')
      }
      addLog(nextValue ? '已切换到添加导航点模式' : '已退出标点')
      return nextValue
    })
  }, [addLog])
  const handleToggleFenceMode = useCallback(() => {
    setFenceMode((value) => {
      const nextValue = !value
      if (nextValue) {
        setAddMode(false)
        setActiveRailTab('fences')
        setToolMode('none')
        setFencesVisible(true)
      }
      addLog(nextValue ? '已进入围栏标记模式，请依次点击起点和终点' : '已退出围栏标记')
      return nextValue
    })
  }, [addLog])
  const openTaskDrawer = useCallback(() => setActiveDrawer('task'), [])

  const pointCloudMode: 'none' | 'waypoint' | 'pose' | 'fence' | 'map-zone' =
    accessPanelOpen && accessEditor.drawing ? 'map-zone' : fenceMode ? 'fence' : addMode ? 'waypoint' : (toolMode === 'pose' ? 'pose' : 'none')

  const {
    allLayers,
    displayedExecutionPath,
    displayedGlobalPath,
    groundCenterHeight,
    pointCloudViewKey,
    rightRailBounds,
    rightRailLayers,
    selectedSceneWaypoints,
  } = useNavPointCloudViewModel({
    executionPath,
    globalPath,
    taskRoute,
    liveMappingCloudPoints,
    mappingActive,
    mappingCloudPoints,
    mappingSessionInfo,
    metadata,
    pcdLayerVisibility,
    preview,
    previewLayers,
    topDownLayers,
    tileManifest,
    robotPose,
    selectedSceneId,
    waypoints,
  })

  const {
    creatingTask,
    draftSceneMessage,
    draftSceneNavigable,
    handleAddDraftStep,
    handleCancelCreateTask,
    handleCreateTask,
    handleDeleteTask,
    handleDraftStepChange,
    handleExecuteTask,
    handleRemoveDraftWaypoint,
    handleStartCreateTask,
    handleStartEditTask,
    handleStopSelectedTask,
    handleStopTask,
    handleTaskDraftChange,
    executingTaskId,
    selectedTaskId,
    setSelectedTaskId,
    taskDraft,
    taskEditorMode,
    tasks,
  } = useNavTasks({
    addLog,
    canOperate,
    openTaskDrawer,
    scenes,
    selectScene,
    selectedSceneId,
    selectedSceneNavigable,
    selectedSceneWaypoints,
    setInitialState,
    setNavigatingWaypointId,
  })

  const handleCheckRadar = useCallback(async () => {
    if (!canOperate) {
      addLog('当前无操作权限，无法检查雷达', 'error')
      return
    }
    if (radarChecking) return

    setRadarChecking(true)
    try {
      const result = await checkRadarHealth()
      const frequency = typeof result.frequency_hz === 'number' ? ` ${result.frequency_hz.toFixed(2)}Hz` : ''
      const topic = result.topic ? `${result.topic}${frequency}` : '未识别 topic'
      const level = result.level === 'normal' ? '正常' : result.level === 'warning' ? '警告' : '异常'
      addLog(`雷达${level}：${topic}；${result.message}`, result.ok ? 'info' : 'error')
    } catch (error) {
      addLog(error instanceof Error ? error.message : '雷达检查失败', 'error')
    } finally {
      setRadarChecking(false)
    }
  }, [addLog, canOperate, radarChecking])

  const handleToggleRosbag = useCallback(async () => {
    if (!canOperate) {
      addLog('当前无操作权限，无法控制录包', 'error')
      return
    }
    if (rosbagLoading) return

    const enabled = !rosbagStatus?.running
    setRosbagLoading(true)
    try {
      const result = await setRosbagRecordingEnabled(enabled)
      setRosbagStatus(result)
      addLog(result.message, result.saved === false ? 'error' : 'info')
    } catch (error) {
      addLog(error instanceof Error ? error.message : `${enabled ? '开始' : '停止'}录包失败`, 'error')
    } finally {
      setRosbagLoading(false)
    }
  }, [addLog, canOperate, rosbagLoading, rosbagStatus?.running])

  const handleToggleNavAutoTrack = useCallback(async () => {
    if (!canOperate) {
      addLog('当前无操作权限，无法切换导航自动跟踪', 'error')
      return
    }
    if (navAutoTrackLoading) return

    const nextEnabled = !navAutoTrackEnabled
    setNavAutoTrackLoading(true)
    try {
      const result = await setNavAutoTrackMode(nextEnabled)
      setNavAutoTrackEnabled(result.auto_track_enabled)
      addLog(result.message)
    } catch (error) {
      addLog(error instanceof Error ? error.message : '切换导航自动跟踪失败', 'error')
    } finally {
      setNavAutoTrackLoading(false)
    }
  }, [addLog, canOperate, navAutoTrackEnabled, navAutoTrackLoading])

  const accessMapRegions = useMemo<MapRegionOverlay[]>(() => mappingActive ? [] : [
    ...accessEditor.zones.filter(zone => !accessPanelOpen || zone.id !== accessEditor.editingId),
    ...(accessPanelOpen && accessEditor.draft.length ? [{ id: 'draft', name: accessEditor.name || '新区域', access_level: Number(accessEditor.level) || null, enabled: true, vertices: accessEditor.draft.map(p => [p.x, p.y, p.z]) }] : []),
  ], [mappingActive, accessEditor.zones, accessPanelOpen, accessEditor.editingId, accessEditor.draft, accessEditor.name, accessEditor.level])

  return (
    <main className="pcd-demo-page">
      <NavPageHeader
        addMode={addMode}
        batteryPct={telemetry?.battery_pct}
        canOperate={canOperate}
        loading={loading}
        previewAvailable={Boolean(preview || tileManifest)}
        restartLocalizationSending={restartLocalizationSending}
        selectedSceneNavigable={selectedSceneNavigable}
        webglSupported={webglSupported}
        onRestartLocalization={() => void handleRestartNavigationLocalization()}
        onToggleWaypointMode={handleToggleWaypointMode}
      />

      <div className={`pcd-workspace ${rightRailOpen ? '' : 'is-right-rail-collapsed'}`}>
        <section className="pcd-main-stage">
          <div className={`pcd-main-viewer ${loading ? 'is-loading' : ''}`}>
            <NavMainViewer
              centerHeight={groundCenterHeight}
              followRobot={followRobot}
              executionPath={displayedExecutionPath}
              globalPath={displayedGlobalPath}
              layers={allLayers}
              mode={mappingActive ? 'none' : pointCloudMode}
              mapRegions={accessMapRegions}
              onAddMapPoint={accessEditor.addPoint}
              pointCloudQualityMode={pointCloudQualityMode}
              heightClip={heightClip}
              pointSize={pointSize}
              intensityPreference={intensityPreference}
              robotPose={robotPose}
              viewKey={pointCloudViewKey}
              wallColorMode={wallColorMode}
              tiledScene={mappingActive ? null : tileManifest}
              tileVisibility={{
                wall: pcdLayerVisibility.map,
                ground: pcdLayerVisibility.ground,
                footprint_fill: pcdLayerVisibility.footprint,
              }}
              waypoints={waypoints}
              fences={fences}
              fencesVisible={fencesVisible}
              webglSupported={webglSupported}
              onAddWaypoint={handleAddWaypoint}
              onAddFence={handleAddFence}
              onViewCenterChange={setViewCenterPosition}
              onGroundPointerChange={setMouseMapPosition}
              onSetPose={handleSetPose}
            />
            <MapLoadingProgress loading={loading} message={cloudPreparation} />
          <NavDrawerCluster
            activeDrawer={activeDrawer}
            canExecuteTask={canOperate}
            canSaveTask={draftSceneNavigable}
            canStartCreate={selectedSceneNavigable}
            canStopTask={canOperate && Boolean(selectedTaskId)}
            creatingTask={creatingTask}
            executingTaskId={executingTaskId}
            draft={taskDraft}
            navigationStatus={navigationStatus}
            root={root}
            scenes={scenes}
            scenesLoading={loading}
            selectedSceneId={selectedSceneId}
            selectedSceneMessage={draftSceneMessage}
            selectedSceneNavigable={draftSceneNavigable}
            selectedSceneWaypoints={selectedSceneWaypoints}
            selectedTaskId={selectedTaskId}
            taskEditorMode={taskEditorMode}
            tasks={tasks}
            onAddDraftStep={handleAddDraftStep}
            onCancelCreate={handleCancelCreateTask}
            onCreateTask={handleCreateTask}
            onDeleteScene={requestDeleteScene}
            onDeleteTask={handleDeleteTask}
            onDraftChange={handleTaskDraftChange}
            onDraftStepChange={handleDraftStepChange}
            onEditTask={handleStartEditTask}
            onExecuteTask={(taskId, loop) => void handleExecuteTask(taskId, loop)}
            onRefreshScenes={refreshScenes}
            onRemoveDraftWaypoint={handleRemoveDraftWaypoint}
            onSelectScene={selectScene}
            onSelectTask={setSelectedTaskId}
            onSetActiveDrawer={setActiveDrawer}
            onStartCreate={() => void handleStartCreateTask()}
            onStopTask={(taskId) => void handleStopTask(taskId)}
          />

          </div>

          <SceneInfoDrawer
            open={infoOpen}
            metadata={metadata}
            sceneDisplayPointCount={sceneDisplayPointCount}
            viewCenterPosition={viewCenterPosition}
            mouseMapPosition={mouseMapPosition}
            robotPose={robotPose}
            selectedSceneReady={selectedSceneReady}
            selectedSceneNavigable={selectedSceneNavigable}
            selectedSceneMessage={selectedSceneMessage}
            localizationStatus={displayLocalizationStatus}
            onToggle={() => setInfoOpen((value) => !value)}
          />

          <NavToolStrip
            canOperate={canOperate}
            fenceMode={fenceMode}
            fenceAddAvailable={Boolean((preview || tileManifest) && selectedSceneNavigable && webglSupported)}
            fenceDetectionStatus={fenceDetection.status}
            fenceDetectionLoading={fenceDetection.loading}
            onSetFenceDetectionEnabled={(enabled) => void fenceDetection.setEnabled(enabled)}
            fenceDetectionError={fenceDetection.error}
            currentCmd={currentCmd}
            followRobot={followRobot}
            isControlling={isControlling}
            keyboardControlEnabled={keyboardControlEnabled}
            lastResultText={lastResult?.result ?? null}
            linearSpeed={linearSpeed}
            mappingActive={mappingActive}
            mappingPreflightChecking={mappingPreflightChecking}
            mappingSaving={mappingSaving}
            mappingSending={mappingSending}
            mappingSessionInfo={mappingSessionInfo}
            navAutoTrackEnabled={navAutoTrackEnabled}
            navAutoTrackLoading={navAutoTrackLoading}
            pcdLayerPanelOpen={pcdLayerPanelOpen}
            pcdLayerVisibility={pcdLayerVisibility}
            pointCloudQualityMode={pointCloudQualityMode}
            heightClip={heightClip}
            onHeightClip={handleHeightClip}
            pointSize={pointSize}
            onPointSize={(value) => setPointCloudPreferences((current) => ({ ...current, pointSize: value }))}
            intensityPreference={intensityPreference}
            onIntensityPreference={(value) => setPointCloudPreferences((current) => ({ ...current, intensityPreference: value }))}
            radarChecking={radarChecking}
            rosbagLoading={rosbagLoading}
            rosbagRunning={Boolean(rosbagStatus?.running)}
            rosbagUsesMappingLidar={rosbagStatus?.lidar_mode === 'mapping'}
            resultMessage={resultMessage}
            robotPoseAvailable={Boolean(robotPose)}
            selectedSceneNavigable={selectedSceneNavigable}
            selectedTaskId={selectedTaskId}
            toolMode={toolMode}
            turnSpeed={turnSpeed}
            webglSupported={webglSupported}
            wallColorMode={wallColorMode}
            onCheckRadar={() => void handleCheckRadar()}
            onToggleFenceMode={handleToggleFenceMode}
            onToggleRosbag={() => void handleToggleRosbag()}
            onStopSelectedTask={handleStopSelectedTask}
            onToggleFollowRobot={handleToggleFollowRobot}
            onToggleKeyboardControl={handleToggleKeyboardControl}
            onToggleLayer={handleTogglePcdLayer}
            onToggleLayerPanel={() => setPcdLayerPanelOpen((value) => !value)}
            onSelectWallColorMode={(value) => setPointCloudPreferences((current) => ({ ...current, wallColorMode: value }))}
            onSelectPointCloudQualityMode={(value) => setPointCloudPreferences((current) => ({ ...current, pointCloudQualityMode: value }))}
            onToggleMapping={handleToggleMapping}
            onToggleNavAutoTrack={() => void handleToggleNavAutoTrack()}
            onToolMode={handleToolMode}
          />
        </section>

        <NavRightRail
          activeTab={activeRailTab}
          accessZonesCount={accessEditor.zones.length}
          accessZonesAvailable={Boolean((preview || tileManifest) && selectedSceneNavigable && webglSupported && !mappingActive && !mappingPreflightChecking && !mappingSending && !mappingSaving)}
          accessZonesPanel={<NavAccessZonesPanel editor={accessEditor} canManage={canManageAccessZones && !mappingActive && !mappingPreflightChecking && !mappingSending && !mappingSaving} />}
          onTabChange={(tab) => {
            setActiveRailTab(tab)
            if (tab === 'regions') {
              setAddMode(false); setFenceMode(false); setToolMode('none'); setActiveDrawer(null); setFollowRobot(false)
            } else {
              accessEditor.setDrawing(false)
            }
          }}
          open={rightRailOpen}
          bounds={rightRailBounds}
          canOperate={canOperate}
          localizationStopSending={localizationStopSending}
          softStopSending={softStopSending}
          executionPath={displayedExecutionPath}
          globalPath={displayedGlobalPath}
          layers={rightRailLayers}
          goToSending={goToSending}
          navigatingWaypointId={navigatingWaypointId}
          robotPose={robotPose}
          sceneNavigable={selectedSceneNavigable}
          viewKey={pointCloudViewKey}
          waypoints={waypoints}
          fences={fences}
          fencesVisible={fencesVisible}
          onAddWaypoint={handleAddWaypoint}
          onDeleteWaypoint={handleDeleteWaypoint}
          onSoftStop={handleSoftStop}
          onStopLocalization={() => void handleStopNavigationLocalization()}
          onGoToWaypoint={requestGoToWaypoint}
          onMouseMapPositionChange={setMouseMapPosition}
          onSetPose={handleSetPose}
          onToggleFencesVisible={() => setFencesVisible((value) => !value)}
          onToggleFenceEnabled={(fenceId, enabled) => void handleToggleFenceEnabled(fenceId, enabled)}
          onDeleteFence={(fenceId) => void handleDeleteFence(fenceId)}
          onToggle={() => { accessEditor.setDrawing(false); setRightRailOpen((value) => !value) }}
        />

        <NavMessageCenter
          mappingSaving={mappingSaving}
          mappingSaveStatus={mappingSaveStatus}
          mappingProgressError={mappingProgressError}
          notice={currentNotice}
          noticeKind={currentNoticeKind}
          onDismissNotice={!mappingSaving && currentNotice === mappingNotice ? dismissMappingNotice : undefined}
          logs={[...(diagnostic?.events ?? []).map((event) => ({ ...event, id: event.timestamp, timestamp: event.timestamp * 1000, message: `[历史阶段] ${event.message}` })), ...logs].sort((a, b) => b.timestamp - a.timestamp).slice(0, 30)}
          expanded={logsExpanded}
          onToggleExpanded={() => setLogsExpanded((value) => !value)}
        />
      </div>

      <SceneDeleteConfirmDialog
        scene={sceneDeleteConfirm}
        onCancel={() => setSceneDeleteConfirm(null)}
        onConfirm={() => void handleDeleteScene()}
      />
      <GoToWaypointConfirmDialog
        waypoint={goToConfirm}
        sending={goToSending && goToConfirm?.id === navigatingWaypointId}
        onCancel={() => setGoToConfirm(null)}
        onConfirm={(waypoint) => void handleGoToWaypoint(waypoint.id)}
      />
      <MappingStartDialog
        open={mappingDialogOpen}
        sceneName={mappingSceneName}
        error={mappingSceneError}
        preflightChecking={mappingPreflightChecking}
        sending={mappingSending}
        onSceneNameChange={setMappingSceneName}
        onClearError={() => setMappingSceneError(null)}
        onCancel={closeMappingDialog}
        onConfirm={() => void handleConfirmStartMapping()}
      />
      <MappingStopConfirmDialog
        open={mappingStopConfirmOpen}
        minRuntimeSeconds={MIN_MAPPING_RUNTIME_SECONDS}
        onCancel={() => setMappingStopConfirmOpen(false)}
        onConfirm={confirmStopMapping}
      />
    </main>
  )
}
