import json
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import browser_clock as bc
from backend.api.routes import auth, nav
from backend.auth.schemas import AuthUserInternal
from backend.config import settings
from backend.database import get_db
from scripts import botdog_browser_clock as helper


@pytest.fixture
def clock(tmp_path, monkeypatch):
    writes = []
    boot = tmp_path / 'boot_id'
    boot.write_text('A')
    monkeypatch.setattr(helper, 'STATE', tmp_path / 'state')
    monkeypatch.setattr(helper, 'BOOT_ID', boot)
    monkeypatch.setattr(helper, 'CLOCK_FILE', tmp_path / 'checkpoint')
    monkeypatch.setattr(helper, 'sensor_active', lambda: False)
    monkeypatch.setattr(helper, 'save_hardware_clocks', lambda: [])
    monkeypatch.setattr(helper.time, 'clock_settime_ns', lambda key, value: writes.append(value))
    monkeypatch.setattr(bc, 'RESULT', helper.STATE / 'result.json')
    monkeypatch.setattr(bc, 'BOOT_ID', boot)
    monkeypatch.setattr(settings, 'AUTH_ENABLED', True)
    monkeypatch.setattr(bc, '_check', lambda epoch, elapsed: helper.synchronize(f'{epoch} {elapsed}')['status'])
    return writes


def sample():
    return f'{time.time_ns() // 1_000_000} {time.monotonic_ns()}'


def test_simultaneous_tabs_and_new_boot_without_drift_threshold(clock):
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(helper.synchronize, [sample() for _ in range(12)]))
    assert len(clock) == 1
    assert sum(row['status'] == 'adjusted' for row in results) == 1
    assert abs(json.loads(bc.RESULT.read_text())['offset_ms']) < 1000
    assert helper.synchronize(sample())['status'] == 'done'
    helper.BOOT_ID.write_text('B')
    assert helper.synchronize(sample())['status'] == 'adjusted'
    assert len(clock) == 2


@pytest.mark.parametrize('offset', [-64800000, -1, 0, 1, 64800000])
def test_any_offset_is_applied(clock, offset):
    now_ms = time.time_ns() // 1_000_000
    result = helper.synchronize(f'{now_ms + offset} {time.monotonic_ns()}')
    assert result['status'] == 'adjusted' and len(clock) == 1
    assert abs(clock[0] // 1_000_000 - now_ms - offset) < 1000


def test_busy_failure_and_retry(clock, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(helper, 'sensor_active', lambda: True)
        assert helper.synchronize(sample())['status'] == 'busy'
    with monkeypatch.context() as m:
        def fail(*args):
            raise PermissionError('clock unavailable')
        m.setattr(helper.time, 'clock_settime_ns', fail)
        with pytest.raises(PermissionError):
            helper.synchronize(sample())
    assert not bc.RESULT.exists() and not clock
    assert helper.synchronize(sample())['status'] == 'adjusted'


def test_reject_bad_input(clock):
    for data in ('bad', '0 0', '1704067200123 0', f'9999999999999 {time.monotonic_ns()}'):
        with pytest.raises(ValueError):
            helper.synchronize(data)
    assert not clock and not bc.RESULT.exists()


@pytest.mark.asyncio
async def test_sensor_start_in_progress(clock):
    req = SimpleNamespace(headers={'X-BotDog-Time-Ms': '1800000000000'})
    async with nav._sensor_session_lock:
        assert await bc.check_browser_clock(req, 'operator') == 'busy'
    assert not clock
    assert await bc.check_browser_clock(req, 'viewer') == 'ignored'
    assert await bc.check_browser_clock(req, 'admin') == 'adjusted'
    assert await bc.check_browser_clock(req, 'operator') == 'done'
    assert len(clock) == 1


@pytest.mark.asyncio
async def test_localization_start_and_clock_step_are_mutually_exclusive(clock, monkeypatch):
    from backend.services_nav_localization import _restart_lock

    check = bc._check
    def verify_locks(*args):
        assert _restart_lock.locked()
        assert nav._sensor_session_lock.locked()
        return check(*args)

    monkeypatch.setattr(bc, "_check", verify_locks)
    req = SimpleNamespace(headers={"X-BotDog-Time-Ms": "1800000000000"})
    with _restart_lock:
        assert await bc.check_browser_clock(req, "operator") == "busy"
    assert not clock
    assert await bc.check_browser_clock(req, "operator") == "adjusted"
    assert not _restart_lock.locked() and not nav._sensor_session_lock.locked()


@pytest.mark.asyncio
async def test_entry_pages_revalidate_without_disabling_asset_cache(tmp_path, monkeypatch):
    from backend import main

    monkeypatch.setattr(main, "__file__", str(tmp_path / "backend" / "main.py"))
    dist = tmp_path / "frontend" / "dist"
    dist.mkdir(parents=True)
    for name in ("index.html", "nav-patrol.html", "vite.svg"):
        (dist / name).write_text(name)
    app = main.create_app()
    serve = next(route.endpoint for route in app.routes if route.name == "serve_spa")
    for path in ("", "index.html", "nav-patrol.html", "admin"):
        response = await serve(path)
        assert "no-cache" in response.headers["cache-control"]
    assert "cache-control" not in (await serve("vite.svg")).headers


@pytest.mark.asyncio
async def test_service_failure_does_not_block_login(clock, monkeypatch):
    def fail(*args):
        raise OSError('cannot set time')
    monkeypatch.setattr(bc, '_check', fail)
    req = SimpleNamespace(headers={'X-BotDog-Time-Ms': '1800000000000'})
    assert await bc.check_browser_clock(req, 'operator') == 'unavailable'
    assert not clock


def test_browser_clock_requires_operator_and_sample(clock):
    app = FastAPI()
    app.include_router(auth.router)
    app.dependency_overrides[get_db] = lambda: None
    url = '/api/v1/auth/browser-clock'
    headers = {'X-BotDog-Time-Ms': '1800000000000'}
    with TestClient(app) as c:
        assert c.post(url, headers=headers).status_code == 401
        app.dependency_overrides[auth.require_operator] = lambda: AuthUserInternal(
            id=1, username='test', role='operator', token_version=0)
        assert c.post(url).json()['status'] == 'ignored'
        assert c.post(url, headers={'X-BotDog-Time-Ms': 'not a time'}).json()['status'] == 'invalid'
        assert not clock
        assert c.post(url, headers=headers).json()['status'] == 'adjusted'
        assert c.post(url, headers=headers).json()['status'] == 'done'
        assert len(clock) == 1


def test_only_verified_login_sets_clock_before_token(clock, monkeypatch):
    app = FastAPI()
    app.include_router(auth.router)
    user = SimpleNamespace(id=1, username='test', role='operator', token_version=0,
                           password_hash='test', enabled=True, deleted_at=None, must_change_password=False)
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: user)),
                         commit=AsyncMock())
    app.dependency_overrides[get_db] = lambda: db
    monkeypatch.setattr(auth, 'verify_password', lambda p,h: p == 'example-test')
    monkeypatch.setattr(auth, 'safe_write_audit_log', AsyncMock())
    def issue(_user):
        assert len(clock) == 1
        return 'test-only'
    monkeypatch.setattr(auth, 'create_access_token', issue)
    headers = {'X-BotDog-Time-Ms': '1800000000000'}
    with TestClient(app) as c:
        data = {'username': 'test', 'password': 'wrong-test'}
        assert c.post('/api/v1/auth/login', headers=headers, json=data).status_code == 401
        assert not clock
        data['password'] = 'example-test'
        result = c.post('/api/v1/auth/login', headers=headers, json=data)
        assert result.status_code == 200 and result.headers['X-BotDog-Clock-Status'] == 'adjusted'
