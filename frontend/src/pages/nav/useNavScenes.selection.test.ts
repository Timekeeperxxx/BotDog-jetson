import { act, renderHook, waitFor } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { selectPcdScene } from '../../api/pcdMapApi'
import type { NavCurrentScene } from '../../types/pcdMap'
import { useNavScenes } from './useNavScenes'

vi.mock('../../api/navApi', () => ({ getNavState: vi.fn().mockResolvedValue({}) }))
vi.mock('../../api/pcdMapApi', () => ({
  listPcdScenes: vi.fn().mockResolvedValue({ items: [], root: '' }),
  selectPcdScene: vi.fn(),
  getPcdSceneMetadata: vi.fn(async (id: string) => ({ scene_id: id })),
  getPcdSceneTileManifest: vi.fn().mockResolvedValue({ root_tiles: [], nodes: [] }),
  listWaypoints: vi.fn().mockResolvedValue({ items: [] }),
  listFences: vi.fn().mockResolvedValue({ items: [] }),
}))

function setup() {
  const options = {
    setInitialState: vi.fn(), onWaypointsLoaded: vi.fn(), onFencesLoaded: vi.fn(), onLog: vi.fn(),
  }
  return renderHook(() => useNavScenes(options))
}

const scene = (id: string): NavCurrentScene => ({
  scene_id: id, scene_dir: id, map_pcd: 'map.pcd', ground_pcd: 'ground.pcd',
  planground_pcd: null, updated_at: '',
})

it('keeps rapid selections in order and waits for the selected map before restart', async () => {
  let finish!: (value: NavCurrentScene) => void
  const write = vi.mocked(selectPcdScene).mockReset()
  write.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  write.mockResolvedValueOnce(scene('A'))
  const { result, unmount } = setup()
  await waitFor(() => expect(result.current.loading).toBe(false))
  await act(async () => {
    const first = result.current.selectScene('B')
    const last = result.current.selectScene('A')
    const confirmed = result.current.getConfirmedSceneId()
    expect(write.mock.calls).toEqual([['B']])
    finish(scene('B'))
    expect(await confirmed).toBe('A')
    expect(await first).toBe(false)
    expect(await last).toBe(true)
  })
  expect(write.mock.calls).toEqual([['B'], ['A']])
  expect(result.current.selectedSceneId).toBe('A')
  unmount()
  window.localStorage.clear()
})

it('does not fall back to the previous map when a selection fails', async () => {
  vi.mocked(selectPcdScene).mockRejectedValueOnce(new Error('选图失败'))
  const { result, unmount } = setup()
  await waitFor(() => expect(result.current.loading).toBe(false))
  await act(async () => {
    const selection = result.current.selectScene('B')
    await expect(result.current.getConfirmedSceneId()).rejects.toThrow('选图失败')
    expect(await selection).toBe(false)
  })
  unmount()
})
