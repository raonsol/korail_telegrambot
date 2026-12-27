"""서비스 조립 (app.py와 테스트에서 사용)"""

import asyncio
import functools
import logging
import os
from dataclasses import dataclass
from typing import Optional

from .app_settings import AppSettingsService, setting_definitions
from .auth import (
    AuthService,
    KorailLogin,
    default_korail_cancel,
    default_korail_login,
)
from .crypto import CredentialVault
from .db import Database
from .egress import EgressPool, FileGate, MemoryGate, RedisGate, file_gate_path
from .launchers import (
    LOGS_DIR,
    CeleryLauncher,
    Launcher,
    SubprocessLauncher,
    create_launcher,
)
from .notifier import Notifier, SSEBroker, WebPushChannel
from .reservations import ReservationService
from .korail_account import KorailAccountService
from .korail_health import KorailHealthService
from .trains import TrainSearchService
from .users import UserService

logger = logging.getLogger(__name__)

HOUSEKEEPING_INTERVAL_SECONDS = 600
# Celery 워커 heartbeat 만료(60초) 후 이 주기 안에 감지
LOST_WORKER_CHECK_SECONDS = 60
# 코레일 통신 점검 때가 됐는지 확인하는 주기 (점검 자체는 하루 한 번)
KORAIL_HEALTH_TICK_SECONDS = 60


@dataclass
class Services:
    settings: object
    db: Database
    vault: CredentialVault
    users: UserService
    auth: AuthService
    notifier: Notifier
    sse: SSEBroker
    reservations: ReservationService
    egresses: EgressPool
    trains: Optional[TrainSearchService] = None
    # 내 코레일 예약·승차권 (웹 "내 승차권", 텔레그램 /mytickets)
    korail_account: Optional[KorailAccountService] = None
    app_settings: Optional[AppSettingsService] = None
    # 코레일 통신 일일 점검 (조회 + 관리자 코레일 계정 로그인)
    korail_health: Optional[KorailHealthService] = None
    push: Optional[WebPushChannel] = None

    def init_storage(self) -> None:
        """스키마 마이그레이션 + ALLOW_LIST 시드 + 관리자 코레일 계정 행 + 관리자 설정 반영"""
        self.db.migrate()
        self.users.seed_from_allow_list(self.settings.allow_list)
        self.users.ensure_admin_account()
        if self.app_settings is not None:
            self.app_settings.load()


def build_services(
    settings,
    use_celery: bool = False,
    *,
    db: Optional[Database] = None,
    launcher: Optional[Launcher] = None,
    korail_login: KorailLogin = default_korail_login,
) -> Services:
    db = db or Database(settings.database_url)
    vault = CredentialVault(settings.webapp_enc_key)
    users = UserService(db, admin_korail_id=settings.admin_korail_id)
    launcher = launcher or create_launcher(
        use_celery,
        settings.redis_url,
        settings.redis_db,
        vault,
        celery_pool=settings.celery_pool,
    )
    egresses = EgressPool.from_settings(
        settings, gate_factory=_gate_factory(launcher, settings.korail_egress_rpm)
    )
    logger.info(f"Korail egresses: {egresses.describe()}")
    if korail_login is default_korail_login:
        korail_login = functools.partial(default_korail_login, egresses=egresses)
    auth = AuthService(
        db,
        users,
        vault,
        admin_password=settings.admin_password,
        admin_korail_id=settings.admin_korail_id,
        admin_korail_pw=settings.admin_korail_pw,
        session_ttl_hours=settings.session_ttl_hours,
        max_failures=settings.login_max_failures,
        lock_minutes=settings.login_lock_minutes,
        korail_login=korail_login,
    )
    notifier = Notifier()
    sse = SSEBroker()
    notifier.add(sse)

    push = None
    if settings.push_enabled:
        push = WebPushChannel(
            db,
            settings.vapid_public_key,
            settings.vapid_private_key,
            settings.vapid_subject,
        )
        notifier.add(push)

    reservations = ReservationService(
        db,
        launcher,
        notifier,
        callback_url=settings.callback_url,
        max_active_total=settings.max_concurrent_reservations,
        max_active_per_user=settings.max_reservations_per_user,
        retention_days=settings.reservation_retention_days,
        max_duration=settings.reservation_timeout,
        egresses=egresses,
        device_for=users.korail_device,
        korail_cancel=functools.partial(default_korail_cancel, egresses=egresses),
    )
    korail_account = KorailAccountService(
        egresses,
        device_for=users.korail_device,
        links_for=reservations.korail_links,
        on_tickets=reservations.mark_korail_paid,
    )
    # 코레일에서 예약을 취소하면 "내 승차권" 캐시를 비움
    reservations.korail_changed = korail_account.forget
    # 결제 기한 알림 전 결제 여부 확인: 웹 세션의 비밀번호로 "내 승차권"과 같은 조회
    # (텔레그램 대화의 로그인은 app.py 에서 TelegramBot.korail_passwords 를 더함)
    reservations.korail_passwords.append(auth.korail_passwords)
    reservations.korail_password_rejected.append(auth.forget_korail_password)
    reservations.korail_status = functools.partial(
        _korail_payment_status, korail_account
    )
    korail_health = KorailHealthService(
        db,
        egresses,
        korail_id=settings.admin_korail_id,
        korail_pw=settings.admin_korail_pw,
        device_for=users.korail_device,
        secret=settings.webapp_enc_key,
        scheduled=bool(getattr(settings, "korail_health_enabled", False)),
    )
    return Services(
        settings=settings,
        db=db,
        vault=vault,
        users=users,
        auth=auth,
        notifier=notifier,
        sse=sse,
        reservations=reservations,
        egresses=egresses,
        trains=TrainSearchService(egresses, device_for=users.korail_device),
        korail_account=korail_account,
        app_settings=AppSettingsService(
            db,
            setting_definitions(settings),
            on_change=functools.partial(
                apply_settings,
                reservations,
                egresses,
                max_duration_limit=settings.reservation_timeout,
                korail_health=korail_health,
            ),
        ),
        korail_health=korail_health,
        push=push,
    )


def apply_settings(
    reservations: ReservationService,
    egresses: EgressPool,
    values: dict,
    *,
    max_duration_limit: int,
    korail_health: Optional[KorailHealthService] = None,
) -> None:
    """관리자 설정을 서비스에 반영 (한도는 바로, 워커 설정은 새로 시작하는 예약부터)

    max_duration_limit: 환경변수 RESERVATION_TIMEOUT (Celery 워커가 그보다 오래 돌 수 없음)
    """
    reservations.max_active_total = int(values["max_concurrent_reservations"])
    reservations.max_active_per_user = int(values["max_reservations_per_user"])
    reservations.max_duration = min(
        int(values["max_duration_minutes"]) * 60, int(max_duration_limit)
    )
    reservations.runner_options = {
        "interval": float(values["attempt_interval"]),
        "max_attempts": int(values["max_attempts"]),
        "relogin_after_errors": int(values["relogin_after_errors"]),
        "same_error_limit": int(values["same_error_limit"]),
        "progress_every": int(values["progress_every"]),
    }
    egresses.max_active = int(values["korail_egress_max_active"])
    egresses.set_rpm(int(values["korail_egress_rpm"]))
    if korail_health is not None and "korail_check_hour" in values:
        korail_health.check_hour = int(values["korail_check_hour"])


def _korail_payment_status(
    korail_account: KorailAccountService, korail_id: str, password: str
) -> tuple[set[str], set[str]]:
    """(결제 대기 예약번호, 발권된 예약번호) - 캐시 대신 코레일에 새로 물음 (블로킹)"""
    account = korail_account.overview(korail_id, password, refresh=True)
    return (
        {r.rsv_id for r in account.reservations},
        {t.rsv_id for t in account.tickets},
    )


def _gate_factory(launcher: Launcher, rpm: int):
    """출구 상태를 워커와 같은 곳에 둠 (subprocess: 파일, Celery: Redis)"""
    if isinstance(launcher, CeleryLauncher) and launcher.redis_client is not None:
        return lambda egress_id: RedisGate(launcher.redis_client, egress_id, rpm)
    if isinstance(launcher, SubprocessLauncher):

        def file_gate(egress_id: str) -> FileGate:
            os.makedirs(LOGS_DIR, exist_ok=True)
            return FileGate(file_gate_path(LOGS_DIR, egress_id), rpm)

        return file_gate
    return lambda egress_id: MemoryGate(rpm)


async def run_housekeeping(services: Services) -> None:
    """응답 없는 예약 정리, 만료 세션 삭제, 보관 기간(30일) 지난 이력 삭제"""
    try:
        stale = await services.reservations.expire_stale()
        purged = services.reservations.purge_history()
        sessions = services.auth.purge_expired()
        if stale or purged or sessions:
            logger.info(
                f"Housekeeping: stale={stale}, purged_history={purged}, "
                f"expired_sessions={sessions}"
            )
    except Exception as e:
        logger.error(f"Housekeeping failed: {e}")


async def check_lost_workers(services: Services) -> None:
    try:
        await services.reservations.detect_lost_workers()
    except Exception as e:
        logger.error(f"Lost worker check failed: {e}")


async def check_payment_deadlines(services: Services) -> None:
    try:
        await services.reservations.notify_payment_deadlines()
    except Exception as e:
        logger.error(f"Payment deadline check failed: {e}")


async def housekeeping_loop(
    services: Services,
    interval: int = HOUSEKEEPING_INTERVAL_SECONDS,
    lost_worker_interval: int = LOST_WORKER_CHECK_SECONDS,
) -> None:
    """정리 작업은 interval마다, 워커 종료 감지(Celery)·결제 기한 알림은 lost_worker_interval마다"""
    loop = asyncio.get_running_loop()
    last_housekeeping = None
    while True:
        now = loop.time()
        if last_housekeeping is None or now - last_housekeeping >= interval:
            await run_housekeeping(services)
            last_housekeeping = now
        await check_lost_workers(services)
        await check_payment_deadlines(services)
        await asyncio.sleep(min(interval, lost_worker_interval))


async def korail_health_loop(
    services: Services, interval: int = KORAIL_HEALTH_TICK_SECONDS
) -> None:
    """코레일 통신 일일 점검 (정리 작업과 따로 돌려 코레일 응답을 기다리는 동안 다른 확인이 밀리지 않게)"""
    while True:
        try:
            if services.korail_health is not None:
                await services.korail_health.run_due()
        except Exception as e:
            logger.error(f"Korail health check failed: {e}")
        await asyncio.sleep(interval)
