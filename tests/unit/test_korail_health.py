"""코레일 통신 일일 점검 (조회 + 로그인, 재확인 후 확정, 실패·복구 알림, 기록)"""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from pykorail import (
    AccessRestrictedError,
    KorailError,
    LoginFailedError,
    NoResultsError,
    PasswordChangeRequiredError,
)

from core import korail_health
from core.db import Database, utcnow
from core.egress import EgressPool, MemoryGate, parse_egresses
from core.errors import Conflict, ServiceError
from core.korail_health import KorailHealthService
from core.models import KorailCheck
from core.schemas import KST
from web.factory import create_app

DEVICE = {"profile_id": "p", "android_id": "a" * 16}


class Clock:
    def __init__(self, hour=9):
        self.now = datetime(2026, 12, 27, hour, 0, tzinfo=KST)

    def __call__(self):
        return self.now


@pytest.fixture
def db():
    database = Database("sqlite://")
    database.create_all()
    yield database
    database.dispose()


def _service(db, *, search=None, login=None, password="pw", gate=None, **kwargs):
    """search / login: 호출마다의 결과 (예외면 발생)"""
    client = Mock()
    client.trains.search = Mock(side_effect=search or (lambda *a, **k: [object()]))
    client.login = Mock(side_effect=login or (lambda *a, **k: None))
    pool = EgressPool(parse_egresses(""))
    if gate is not None:
        pool._gates[pool.ids[0]] = gate
    clock = kwargs.pop("now", None) or Clock()
    service = KorailHealthService(
        db,
        pool,
        korail_id="admin_user",
        korail_pw=password,
        device_for=lambda _: DEVICE,
        secret="test-secret",
        client_factory=Mock(return_value=client),
        sleep=Mock(),
        now=clock,
        **kwargs,
    )
    service.alert = AsyncMock(return_value=1)
    service.clock = clock
    service.client = client
    return service


def _rows(db):
    with db.session() as s:
        return list(s.query(KorailCheck).order_by(KorailCheck.id))


def _age(db, check_id, minutes):
    """기록을 minutes 분 전에 끝난 것으로 (재확인 대기 시간을 건너뜀)"""
    with db.session() as s:
        row = s.get(KorailCheck, check_id)
        row.finished_at = utcnow() - timedelta(minutes=minutes)


class TestProbe:
    def test_search_and_login_with_account_device(self, db):
        service = _service(db)
        probe = service.probe()

        assert probe.ok
        assert probe.search_ms is not None and probe.login_ms is not None
        assert service._client_factory.call_args.kwargs["device"] == DEVICE
        assert service.client.trains.validate_stations is False
        kwargs = service.client.trains.search.call_args.kwargs
        assert kwargs["depart_after"] == datetime(2026, 12, 28, 9, 0, tzinfo=KST)
        service.client.login.assert_called_once_with("admin_user", "pw")
        service.client.close.assert_called_once()

    def test_no_results_means_korail_answered(self, db):
        service = _service(db, search=[NoResultsError("없음", "P100")])
        assert service.probe().ok

    def test_block_pauses_egress_and_skips_login(self, db):
        gate = MemoryGate()
        service = _service(
            db, search=[AccessRestrictedError(403, "이용제한", "-2000")], gate=gate
        )
        probe = service.probe()

        assert (probe.failed_step, probe.error_code) == ("search", "-2000")
        assert "HTTP 403" in probe.error_message
        assert probe.login_skipped == "blocked" and probe.retryable
        service.client.login.assert_not_called()
        assert gate.blocked_for() > 0

        # 차단 대기 중에는 요청하지 않음 (차단이 길어지지 않게)
        again = service.probe()
        assert again.error_code == "EGRESS_PAUSED"
        assert service.client.trains.search.call_count == 1

    def test_app_outdated_code_is_kept(self, db):
        service = _service(db, search=[KorailError("최신 버전으로", "-8204")])
        probe = service.probe()
        assert (probe.failed_step, probe.error_code) == ("search", "-8204")
        # 차단이 아니면 로그인도 확인하되 실패 단계는 먼저 막힌 조회
        service.client.login.assert_called_once()

    def test_connection_error(self, db):
        service = _service(db, login=[ConnectionError("timed out")])
        probe = service.probe()
        assert (probe.failed_step, probe.error_code) == ("login", "ConnectionError")
        assert probe.retryable and probe.login_rejected_fp is None

    def test_without_password_checks_search_only(self, db):
        service = _service(db, password="")
        probe = service.probe()
        assert probe.ok and probe.login_skipped == "no_password"
        service.client.login.assert_not_called()

    def test_password_change_notice_is_not_retried(self, db):
        service = _service(
            db, login=[PasswordChangeRequiredError("변경 안내", "WRC000420")]
        )
        probe = service.probe()
        assert probe.error_code == "WRC000420" and not probe.retryable
        assert probe.login_rejected_fp is None

    def test_login_without_reason_is_not_a_rejection(self, db):
        service = _service(
            db, login=[LoginFailedError("아이디 또는 비밀번호가 올바르지 않습니다")]
        )
        probe = service.probe()
        assert probe.error_code == "NO_REASON" and probe.retryable
        assert probe.login_rejected_fp is None


class TestSchedule:
    @pytest.mark.asyncio
    async def test_runs_once_a_day_after_check_hour(self, db):
        service = _service(db, now=Clock(hour=7))
        assert await service.run_due() is None  # 아직 8시 전

        service.clock.now = service.clock.now.replace(hour=8)
        check = await service.run_due()
        assert check.status == "ok" and check.trigger == "scheduled"
        assert await service.run_due() is None  # 오늘은 이미 점검함
        service.alert.assert_not_called()  # 정상은 알리지 않음

        service.clock.now += timedelta(days=1)
        assert (await service.run_due()).status == "ok"
        assert len(_rows(db)) == 2

    @pytest.mark.asyncio
    async def test_disabled_or_without_account(self, db):
        assert await _service(db, scheduled=False).run_due() is None
        service = _service(db)
        service.korail_id = ""
        assert await service.run_due() is None
        with pytest.raises(ServiceError):
            await service.run_manual()

    @pytest.mark.asyncio
    async def test_failure_is_confirmed_by_a_second_check(self, db):
        error = AccessRestrictedError(403, "이용제한", "-2000")
        service = _service(db, search=[error, error], gate=Mock(**_open_gate()))

        first = await service.run_due()
        assert first.status == "retry"
        service.alert.assert_not_called()
        assert await service.run_due() is None  # 재확인 전

        _age(db, first.id, minutes=7)
        confirmed = await service.run_due()
        assert confirmed.id == first.id
        assert (confirmed.status, confirmed.attempts) == ("failed", 2)
        assert confirmed.alert == "failure"
        text = service.alert.call_args.args[0]
        assert "점검 실패" in text and "열차 조회" in text and "-2000" in text
        assert "2회 확인" in text
        assert await service.run_due() is None

    @pytest.mark.asyncio
    async def test_transient_failure_does_not_alert(self, db):
        service = _service(db, search=[ConnectionError("reset"), [object()]])
        first = await service.run_due()
        assert first.status == "retry"
        _age(db, first.id, minutes=7)

        second = await service.run_due()
        assert (second.status, second.attempts) == ("ok", 2)
        assert second.error_code is None
        service.alert.assert_not_called()

    @pytest.mark.asyncio
    async def test_recovery_alert_after_alerted_failure(self, db):
        error = KorailError("최신 버전으로", "-8204")
        service = _service(db, search=[error, error, [object()], [object()]])
        first = await service.run_due()
        _age(db, first.id, minutes=7)
        await service.run_due()
        assert service.alert.call_count == 1

        service.clock.now += timedelta(days=1)
        recovered = await service.run_due()
        assert recovered.status == "ok" and recovered.alert == "recovery"
        text = service.alert.call_args.args[0]
        assert "복구" in text and "-8204" in text

        service.clock.now += timedelta(days=1)
        await service.run_due()
        assert service.alert.call_count == 2  # 계속 정상이면 더 알리지 않음

    @pytest.mark.asyncio
    async def test_undelivered_alert_is_not_marked(self, db):
        service = _service(
            db, login=[PasswordChangeRequiredError("변경 안내", "WRC000420")]
        )
        service.alert = AsyncMock(return_value=0)  # 등록된 관리자 대화 없음
        check = await service.run_due()
        assert check.status == "failed" and check.alert is None

    @pytest.mark.asyncio
    async def test_old_records_are_purged(self, db):
        service = _service(db)
        with db.session() as s:
            old = utcnow() - timedelta(days=31)
            s.add(
                KorailCheck(
                    trigger="scheduled",
                    check_date="20261120",
                    started_at=old,
                    finished_at=old,
                    status="ok",
                    attempts=1,
                )
            )
        await service.run_due()
        assert [r.check_date for r in _rows(db)] == ["20261227"]


def _open_gate():
    return {"blocked_for.return_value": 0, "reserve_slot.return_value": 0}


class TestRejectedPassword:
    @pytest.mark.asyncio
    async def test_rejected_password_is_never_sent_again(self, db):
        """코레일은 5회 실패 시 계정을 잠그므로 거절된 비밀번호로 매일 로그인하지 않음"""
        service = _service(
            db, login=[LoginFailedError("비밀번호 오류", "WRR000101"), None, None]
        )
        first = await service.run_due()
        assert (first.status, first.attempts) == ("failed", 1)  # 재확인 없이 확정
        assert (first.failed_step, first.error_code) == ("login", "WRR000101")
        assert service.alert.call_count == 1

        service.clock.now += timedelta(days=1)
        second = await service.run_due()
        assert second.status == "failed" and second.login_skipped == "rejected"
        assert second.error_code == "PASSWORD_REJECTED"
        assert service.client.login.call_count == 1

        manual = await service.run_manual()
        assert manual.login_skipped == "rejected"
        assert service.client.login.call_count == 1

        # 관리자가 화면에서 다시 확인하면 로그인 (이번에는 성공) → 복구 알림, 이후 정상 점검
        forced = await service.run_manual(force_login=True)
        assert forced.status == "ok" and forced.alert == "recovery"
        assert service.client.login.call_count == 2
        service.clock.now += timedelta(days=1)
        assert (await service.run_due()).status == "ok"

    @pytest.mark.asyncio
    async def test_changed_password_is_checked_again(self, db):
        service = _service(
            db, login=[LoginFailedError("비밀번호 오류", "WRR000101"), None]
        )
        await service.run_due()
        with db.session() as s:
            stored = s.query(KorailCheck).one().login_rejected_fp
        assert stored and "pw" not in stored

        service.korail_pw = "new-password"
        service.clock.now += timedelta(days=1)
        assert (await service.run_due()).status == "ok"


class TestManual:
    @pytest.mark.asyncio
    async def test_manual_failure_is_recorded_without_retry_or_alert(self, db):
        service = _service(db, search=[ConnectionError("reset")])
        check = await service.run_manual()
        assert (check.status, check.trigger) == ("failed", "manual")
        service.alert.assert_not_called()
        # 수동 점검은 그날의 정기 점검을 대신하지 않음
        assert (await service.run_due()).trigger == "scheduled"

    @pytest.mark.asyncio
    async def test_one_check_at_a_time(self, db):
        service = _service(db)
        async with service._lock:
            assert await service.run_due() is None
            with pytest.raises(Conflict):
                await service.run_manual()


class TestAlertChats:
    def test_register_once(self, db):
        service = _service(db)
        assert service.add_alert_chat(111) is True
        assert service.add_alert_chat(111) is False
        service.add_alert_chat(-1001234567890)
        assert service.alert_chats() == [-1001234567890, 111]
        assert service.remove_alert_chat(111) is True
        assert service.alert_chats() == [-1001234567890]

    def test_overview(self, db):
        service = _service(db)
        service.add_alert_chat(111)
        out = service.overview()
        assert out.scheduled and out.available and out.login_configured
        assert (out.check_hour, out.alert_chats, out.checks) == (8, 1, [])


class TestMessages:
    def test_times_are_kst(self):
        check = korail_health.KorailCheckOut(
            id=1,
            trigger="scheduled",
            status="failed",
            attempts=2,
            started_at=datetime(2026, 12, 26, 23, 0),
            finished_at=datetime(2026, 12, 26, 23, 6),
            failed_step="login",
            error_code="-2000",
            error_message="차단",
            search_ms=320,
        )
        text = korail_health.failure_message(check)
        assert "12/27 08:06" in text and "로그인" in text and "조회 320ms" in text


class TestServicesWiring:
    def test_built_with_admin_account_and_setting(self, services):
        health = services.korail_health
        assert health.korail_id == "admin_user" and health.korail_pw == "admin_pass"
        # 개발 환경(IS_DEV)에서는 자동 점검을 돌리지 않음
        assert health.scheduled is False
        services.app_settings.update({"korail_check_hour": 6})
        assert health.check_hour == 6


@pytest.fixture
async def client(services):
    app = create_app(services.settings, services, run_housekeeping=False)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as c:
        yield c


class TestAdminApi:
    @pytest.mark.asyncio
    async def test_admin_lists_and_runs_checks(self, client, services):
        fake = Mock()
        fake.trains.search = Mock(return_value=[object()])
        services.korail_health._client_factory = Mock(return_value=fake)
        response = await client.post(
            "/api/auth/admin-login", json={"password": "test_admin_password"}
        )
        client.headers["X-CSRF-Token"] = response.json()["csrf_token"]

        empty = await client.get("/api/admin/korail-checks")
        assert empty.status_code == 200, empty.text
        assert empty.json()["checks"] == [] and empty.json()["available"] is True

        ran = await client.post("/api/admin/korail-checks/run")
        assert ran.status_code == 200, ran.text
        assert ran.json()["status"] == "ok" and ran.json()["trigger"] == "manual"
        assert ran.json()["started_at"].endswith("+00:00")
        fake.login.assert_called_once_with("admin_user", "admin_pass")
        assert "admin_pass" not in ran.text

        listed = (await client.get("/api/admin/korail-checks")).json()
        assert [c["id"] for c in listed["checks"]] == [ran.json()["id"]]
        assert "login_rejected_fp" not in listed["checks"][0]

    @pytest.mark.asyncio
    async def test_non_admin_forbidden(self, client):
        response = await client.post(
            "/api/auth/login", json={"phone": "01012345678", "password": "correct"}
        )
        client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
        assert (await client.get("/api/admin/korail-checks")).status_code == 403
        assert (await client.post("/api/admin/korail-checks/run")).status_code == 403
