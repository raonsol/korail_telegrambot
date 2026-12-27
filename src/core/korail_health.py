"""코레일 통신 일일 점검

코레일이 앱 버전·보안 정책을 바꾸면 조회·로그인이 조용히 막힌다 (-2000, -8204). 사용자가 예약에
실패하고 나서야 알게 되지 않도록, 운영 서버가 하루 한 번 실제 요청으로 확인한다.

- 무엇을: 열차 조회(로그인 불필요) + 관리자 코레일 계정(ADMIN_KORAIL_ID/PW) 로그인. 예약은 하지 않음
  (실제 좌석을 잡음). 예약 워커와 같은 출구(IP)·기기 신원으로 요청하고 출구 요청 간격도 함께 지킨다
- 언제: 매일 ``check_hour`` 시(KST, 관리자 설정) 이후 첫 확인. 그날 기록이 DB에 있으면 다시 하지 않으므로
  재시작해도 하루 한 번
- 일시적인 끊김으로 알리지 않도록 처음 실패하면 ``RETRY_DELAY`` 뒤에 한 번 더 확인하고 확정한다.
  코레일이 비밀번호를 거절한 경우는 다시 시도하지 않는다 (5회 실패 시 계정 잠금) - 같은 비밀번호로는
  이후 점검에서도 로그인하지 않음 (비밀번호가 바뀌거나 관리자가 화면에서 다시 확인할 때까지)
- 알림: 확정된 실패와 그 뒤의 복구만 텔레그램 관리자 대화(``AdminChat``)로. 기록은 관리자 웹 화면
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import math
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Awaitable, Callable, Optional

from pydantic import BaseModel, field_serializer
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from .db import Database, utcnow
from .egress import EgressPool
from .errors import Conflict, ServiceError
from .models import AdminChat, KorailCheck
from .schemas import KST, now_kst, utc_iso

logger = logging.getLogger(__name__)

# 처음 실패한 뒤 다시 확인하기까지 (출구 차단 대기 1단계 5분보다 길게 - 그 전에는 요청을 보내지 않음)
RETRY_DELAY = timedelta(minutes=6)
RETENTION_DAYS = 30
# 점검은 화면에서 기다리는 요청이 아니므로 출구 순서를 더 오래 기다림
SLOT_MAX_WAIT_SECONDS = 60
# 점검에 쓰는 조회 구간 (항상 열차가 있는 구간. 결과가 없어도 통신은 된 것으로 봄)
CHECK_SRC, CHECK_DST = "서울", "부산"

STEP_SEARCH = "search"
STEP_LOGIN = "login"
STEP_LABELS = {STEP_SEARCH: "열차 조회", STEP_LOGIN: "로그인"}

STATUS_OK = "ok"
STATUS_FAILED = "failed"
STATUS_RETRY = "retry"

TRIGGER_SCHEDULED = "scheduled"
TRIGGER_MANUAL = "manual"

SKIP_NO_PASSWORD = "no_password"
SKIP_BLOCKED = "blocked"
SKIP_REJECTED = "rejected"
SKIP_NOT_REACHED = "not_reached"  # 출구 순서를 받지 못함

ALERT_FAILURE = "failure"
ALERT_RECOVERY = "recovery"

# (알림 문구) -> 받은 대화 수
Alert = Callable[[str], Awaitable[int]]


@dataclass
class Probe:
    """점검 1회의 결과"""

    failed_step: Optional[str] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    search_ms: Optional[int] = None
    login_ms: Optional[int] = None
    login_skipped: Optional[str] = None
    login_rejected_fp: Optional[str] = None
    # 몇 분 뒤 다시 확인할 만한 실패인지 (비밀번호 거절·변경 안내는 다시 해도 같음)
    retryable: bool = True
    # 코레일 차단 응답을 받았거나 출구가 차단 대기 중 (같은 출구로 더 요청하지 않음)
    blocked: bool = False

    @property
    def ok(self) -> bool:
        return self.failed_step is None

    def fail(self, step: str, code: str, message: str, retryable: bool = True) -> None:
        self.failed_step = step
        self.error_code = (code or "UNKNOWN")[:40]
        self.error_message = (message or "")[:500]
        self.retryable = retryable


class KorailCheckOut(BaseModel):
    id: int
    trigger: str
    status: str
    attempts: int
    started_at: datetime
    finished_at: datetime
    failed_step: Optional[str] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    search_ms: Optional[int] = None
    login_ms: Optional[int] = None
    login_skipped: Optional[str] = None
    alert: Optional[str] = None

    @field_serializer("started_at", "finished_at")
    def _as_utc(self, value: Optional[datetime]):
        return utc_iso(value)

    @classmethod
    def from_model(cls, c: KorailCheck) -> "KorailCheckOut":
        return cls(
            id=c.id,
            trigger=c.trigger,
            status=c.status,
            attempts=c.attempts,
            started_at=c.started_at,
            finished_at=c.finished_at,
            failed_step=c.failed_step,
            error_code=c.error_code,
            error_message=c.error_message,
            search_ms=c.search_ms,
            login_ms=c.login_ms,
            login_skipped=c.login_skipped,
            alert=c.alert,
        )


class KorailHealthOut(BaseModel):
    # 매일 자동으로 점검하는지 (KORAIL_HEALTH_CHECK + 관리자 코레일 계정)
    scheduled: bool
    check_hour: int
    # 점검할 수 있는지 (ADMIN_KORAIL_ID 설정)
    available: bool
    # 로그인까지 확인하는지 (ADMIN_KORAIL_PW 설정)
    login_configured: bool
    # 알림을 보낼 수 있는지 (텔레그램 채널) / 알림을 받는 대화 수
    alerts_enabled: bool
    alert_chats: int
    running: bool
    retention_days: int
    checks: list[KorailCheckOut]


class KorailHealthService:
    def __init__(
        self,
        db: Database,
        egresses: EgressPool,
        *,
        korail_id: Optional[str],
        korail_pw: Optional[str],
        device_for: Callable[[str], Optional[dict]] = lambda _: None,
        secret: str = "",
        scheduled: bool = True,
        check_hour: int = 8,
        client_factory: Optional[Callable[..., object]] = None,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = now_kst,
    ):
        self.db = db
        self.egresses = egresses
        self.korail_id = (korail_id or "").strip()
        self.korail_pw = korail_pw or ""
        self.device_for = device_for
        # 비밀번호 지문용 키. 없으면 프로세스마다 임시 키 (재시작하면 거절 기록이 맞지 않아 한 번 더 확인)
        self._secret = (secret or secrets.token_hex(32)).encode()
        self._scheduled = scheduled
        self.check_hour = check_hour
        self._client_factory = client_factory
        self._sleep = sleep
        self._now = now
        self._lock = asyncio.Lock()
        # 텔레그램 봇이 있으면 app.py 에서 TelegramBot.alert_admins 로 지정
        self.alert: Optional[Alert] = None

    # ------------------------------------------------------------------ 상태

    @property
    def available(self) -> bool:
        return bool(self.korail_id)

    @property
    def scheduled(self) -> bool:
        return self._scheduled and self.available

    def overview(self) -> KorailHealthOut:
        since = utcnow() - timedelta(days=RETENTION_DAYS)
        with self.db.session() as s:
            rows = list(
                s.scalars(
                    select(KorailCheck)
                    .where(KorailCheck.started_at >= since)
                    .order_by(KorailCheck.started_at.desc(), KorailCheck.id.desc())
                )
            )
        return KorailHealthOut(
            scheduled=self.scheduled,
            check_hour=self.check_hour,
            available=self.available,
            login_configured=bool(self.korail_pw),
            alerts_enabled=self.alert is not None,
            alert_chats=len(self.alert_chats()),
            running=self._lock.locked(),
            retention_days=RETENTION_DAYS,
            checks=[KorailCheckOut.from_model(r) for r in rows],
        )

    # ------------------------------------------------------------------ 알림 대화

    def add_alert_chat(self, chat_id: int) -> bool:
        """운영 알림을 받을 텔레그램 대화 등록 (이미 있으면 False)"""
        try:
            with self.db.session() as s:
                if s.get(AdminChat, chat_id):
                    return False
                s.add(AdminChat(chat_id=chat_id, created_at=utcnow()))
        except IntegrityError:
            return False
        return True

    def remove_alert_chat(self, chat_id: int) -> bool:
        with self.db.session() as s:
            row = s.get(AdminChat, chat_id)
            if row is None:
                return False
            s.delete(row)
        return True

    def alert_chats(self) -> list[int]:
        with self.db.session() as s:
            return list(
                s.scalars(select(AdminChat.chat_id).order_by(AdminChat.chat_id))
            )

    # ------------------------------------------------------------------ 실행

    async def run_due(self) -> Optional[KorailCheckOut]:
        """때가 됐으면 점검 (웹 서버가 1분마다 호출)

        - 다시 확인할 기록(retry)이 있으면 RETRY_DELAY 가 지난 뒤 다시 확인해 확정
        - 오늘(KST) 정기 점검 기록이 없고 check_hour 가 지났으면 점검
        """
        if not self.scheduled or self._lock.locked():
            return None
        pending = self._pending_retry()
        if pending is not None:
            if utcnow() < pending.finished_at + RETRY_DELAY:
                return None
            return await self._run(TRIGGER_SCHEDULED, retry_of=pending.id)
        now = self._now()
        if now.hour < self.check_hour or self._has_scheduled(now.strftime("%Y%m%d")):
            return None
        return await self._run(TRIGGER_SCHEDULED)

    async def run_manual(self, *, force_login: bool = False) -> KorailCheckOut:
        """관리자가 화면에서 지금 점검 (한 번만 확인, 실패해도 알림은 보내지 않음)

        force_login: 코레일이 거절했던 비밀번호라도 로그인을 다시 확인
        """
        if not self.available:
            raise ServiceError(
                "관리자 코레일 계정(ADMIN_KORAIL_ID)이 설정되지 않아 점검할 수 없습니다.",
                code="KORAIL_CHECK_UNAVAILABLE",
            )
        if self._lock.locked():
            raise Conflict("점검이 이미 진행 중입니다.", code="KORAIL_CHECK_RUNNING")
        return await self._run(TRIGGER_MANUAL, force_login=force_login)

    async def _run(
        self, trigger: str, *, retry_of: Optional[int] = None, force_login: bool = False
    ) -> KorailCheckOut:
        async with self._lock:
            started = utcnow()
            try:
                probe = await asyncio.to_thread(self.probe, force_login=force_login)
            except Exception as e:  # 점검 코드 자체의 오류도 기록으로 남김
                logger.exception("Korail health check crashed")
                probe = Probe()
                probe.fail(STEP_SEARCH, type(e).__name__, str(e))
            check = self._save(trigger, started, probe, retry_of)
            logger.info(
                "Korail health check (%s): status=%s step=%s code=%s search=%sms login=%sms",
                trigger,
                check.status,
                check.failed_step,
                check.error_code,
                check.search_ms,
                check.login_ms,
            )
            check = await self._notify(check)
            self._purge()
            return check

    # ------------------------------------------------------------------ 점검 (블로킹)

    def probe(self, *, force_login: bool = False) -> Probe:
        """코레일에 실제로 요청해 조회·로그인을 확인 (스레드에서 호출)"""
        from pykorail import NoResultsError, TrainType

        from telegramBot.korail_client import create_korail_client

        probe = Probe()
        egress = self.egresses.for_account(self.korail_id)
        gate = self.egresses.gate(egress.id)
        if not self._take_slot(gate, probe, STEP_SEARCH):
            probe.login_skipped = SKIP_BLOCKED if probe.blocked else SKIP_NOT_REACHED
            return probe

        factory = self._client_factory or create_korail_client
        client = factory(egress.proxy_url, device=self.device_for(self.korail_id))
        try:
            # 역 이름이 고정이므로 역 마스터 확인 요청을 생략 (core/trains.py 와 같음)
            client.trains.validate_stations = False
            depart_after = (self._now() + timedelta(days=1)).replace(
                hour=9, minute=0, second=0, microsecond=0
            )
            start = time.perf_counter()
            try:
                client.trains.search(
                    CHECK_SRC,
                    CHECK_DST,
                    depart_after=depart_after,
                    train_type=TrainType.KTX,
                    include_no_seats=True,
                )
            except NoResultsError:
                pass  # 코레일이 정상 응답함
            except Exception as e:
                self._record_failure(probe, STEP_SEARCH, e, gate, egress)
            probe.search_ms = _elapsed_ms(start)

            skip = self._login_skip_reason(force_login)
            if skip is None and probe.blocked:
                skip = SKIP_BLOCKED  # 차단 중에 같은 출구로 더 요청하면 차단이 길어짐
            if skip is not None:
                probe.login_skipped = skip
                if skip == SKIP_REJECTED:
                    # 거절 기록을 이어 감 (비밀번호가 바뀔 때까지 로그인하지 않음)
                    probe.login_rejected_fp = self._fingerprint()
                    if probe.ok:
                        probe.fail(
                            STEP_LOGIN,
                            "PASSWORD_REJECTED",
                            "코레일이 이 비밀번호를 거절한 적이 있어 로그인을 확인하지 않았습니다. "
                            "ADMIN_KORAIL_PW 를 고치면 다음 점검부터 다시 확인합니다.",
                            retryable=False,
                        )
                return probe

            if not self._take_slot(gate, probe, STEP_LOGIN):
                probe.login_skipped = (
                    SKIP_BLOCKED if probe.blocked else SKIP_NOT_REACHED
                )
                return probe
            start = time.perf_counter()
            try:
                client.login(self.korail_id, self.korail_pw)
            except Exception as e:
                self._record_failure(probe, STEP_LOGIN, e, gate, egress)
            probe.login_ms = _elapsed_ms(start)
            return probe
        finally:
            close = getattr(client, "close", None)
            if callable(close):
                try:
                    close()
                except Exception as e:
                    logger.debug(f"Failed to close the Korail client: {e}")

    def _take_slot(self, gate, probe: Probe, step: str) -> bool:
        """출구 순서 받기. 차단 대기 중이거나 너무 밀려 있으면 요청하지 않고 실패로 기록

        앞 단계가 이미 실패했으면 그 기록을 유지한다 (먼저 막힌 곳이 실패 단계)
        """
        blocked = gate.blocked_for()
        if blocked > 0:
            probe.blocked = True
            if probe.ok:
                probe.fail(
                    step,
                    "EGRESS_PAUSED",
                    "코레일 차단 응답 뒤 출구가 쉬는 중이라 요청을 보내지 않았습니다 "
                    f"(약 {math.ceil(blocked / 60)}분 남음).",
                )
            return False
        delay = gate.reserve_slot()
        if delay > SLOT_MAX_WAIT_SECONDS:
            if probe.ok:
                probe.fail(
                    step, "EGRESS_BUSY", "예약 요청이 많아 출구 순서를 받지 못했습니다."
                )
            return False
        if delay > 0:
            self._sleep(delay)
        return True

    def _login_skip_reason(self, force_login: bool) -> Optional[str]:
        if not self.korail_pw:
            return SKIP_NO_PASSWORD
        if not force_login and self._rejected_before():
            return SKIP_REJECTED
        return None

    def _record_failure(self, probe: Probe, step: str, error, gate, egress) -> None:
        code, message, kind = _classify(error)
        if egress.proxy_url:
            message = message.replace(egress.proxy_url, "<proxy>")
        if kind == "blocked":
            logger.error(
                "코레일 서버 차단 응답 (단계=통신 점검 %s, 출구=%s): %s",
                STEP_LABELS[step],
                egress.id or "direct",
                message,
            )
            gate.report_block()
            probe.blocked = True
        if kind == "rejected":
            probe.login_rejected_fp = self._fingerprint()
        # 앞 단계가 이미 실패했으면 그 기록을 유지 (먼저 막힌 곳이 실패 단계)
        if probe.ok:
            probe.fail(step, code, message, retryable=kind not in ("rejected", "final"))

    def _fingerprint(self) -> str:
        value = f"{self.korail_id}\0{self.korail_pw}".encode()
        return hmac.new(self._secret, value, hashlib.sha256).hexdigest()

    def _rejected_before(self) -> bool:
        """마지막으로 로그인을 다룬 기록에서 코레일이 지금 비밀번호를 거절했는지"""
        with self.db.session() as s:
            row = s.scalars(
                select(KorailCheck)
                .where(
                    (KorailCheck.login_ms.is_not(None))
                    | (KorailCheck.login_rejected_fp.is_not(None))
                )
                .order_by(KorailCheck.finished_at.desc(), KorailCheck.id.desc())
                .limit(1)
            ).first()
        if row is None or not row.login_rejected_fp:
            return False
        return hmac.compare_digest(row.login_rejected_fp, self._fingerprint())

    # ------------------------------------------------------------------ 기록

    def _pending_retry(self) -> Optional[KorailCheck]:
        with self.db.session() as s:
            return s.scalars(
                select(KorailCheck)
                .where(KorailCheck.status == STATUS_RETRY)
                .order_by(KorailCheck.id.desc())
                .limit(1)
            ).first()

    def _has_scheduled(self, check_date: str) -> bool:
        with self.db.session() as s:
            return (
                s.scalar(
                    select(KorailCheck.id)
                    .where(
                        KorailCheck.check_date == check_date,
                        KorailCheck.trigger == TRIGGER_SCHEDULED,
                    )
                    .limit(1)
                )
                is not None
            )

    def _save(
        self, trigger: str, started: datetime, probe: Probe, retry_of: Optional[int]
    ) -> KorailCheckOut:
        if probe.ok:
            status = STATUS_OK
        elif trigger == TRIGGER_SCHEDULED and retry_of is None and probe.retryable:
            status = STATUS_RETRY
        else:
            status = STATUS_FAILED
        with self.db.session() as s:
            row = s.get(KorailCheck, retry_of) if retry_of is not None else None
            if row is None:
                row = KorailCheck(
                    trigger=trigger,
                    check_date=self._now().strftime("%Y%m%d"),
                    started_at=started,
                    attempts=0,
                )
                s.add(row)
            row.attempts += 1
            row.finished_at = utcnow()
            row.status = status
            row.failed_step = probe.failed_step
            row.error_code = probe.error_code
            row.error_message = probe.error_message
            row.search_ms = probe.search_ms
            row.login_ms = probe.login_ms
            row.login_skipped = probe.login_skipped
            row.login_rejected_fp = probe.login_rejected_fp
            s.flush()
            return KorailCheckOut.from_model(row)

    def _purge(self) -> int:
        cutoff = utcnow() - timedelta(days=RETENTION_DAYS)
        with self.db.session() as s:
            result = s.execute(
                delete(KorailCheck).where(
                    KorailCheck.started_at < cutoff,
                    KorailCheck.status != STATUS_RETRY,
                )
            )
            return result.rowcount or 0

    # ------------------------------------------------------------------ 알림

    async def _notify(self, check: KorailCheckOut) -> KorailCheckOut:
        """확정된 정기 점검 실패와, 실패를 알린 뒤의 첫 성공(복구)만 알림"""
        kind = None
        text = ""
        if check.status == STATUS_FAILED and check.trigger == TRIGGER_SCHEDULED:
            kind, text = ALERT_FAILURE, failure_message(check)
        elif check.status == STATUS_OK:
            previous = self._last_alerted(check)
            if previous is not None and previous.alert == ALERT_FAILURE:
                kind, text = ALERT_RECOVERY, recovery_message(check, previous)
        if kind is None or self.alert is None:
            return check
        try:
            delivered = await self.alert(text)
        except Exception as e:
            logger.error(f"Failed to send the Korail health alert: {e}")
            return check
        if not delivered:
            logger.warning(
                "Korail health alert not delivered: no admin Telegram chat is registered"
            )
            return check
        with self.db.session() as s:
            row = s.get(KorailCheck, check.id)
            if row is not None:
                row.alert = kind
        return check.model_copy(update={"alert": kind})

    def _last_alerted(self, check: KorailCheckOut) -> Optional[KorailCheck]:
        """이 점검 앞에서 마지막으로 알림을 보낸 기록"""
        with self.db.session() as s:
            return s.scalars(
                select(KorailCheck)
                .where(
                    KorailCheck.alert.is_not(None),
                    KorailCheck.id != check.id,
                    KorailCheck.finished_at <= check.finished_at,
                )
                .order_by(KorailCheck.finished_at.desc(), KorailCheck.id.desc())
                .limit(1)
            ).first()


# ---------------------------------------------------------------------- 오류 분류


def _classify(error) -> tuple[str, str, str]:
    """(오류 코드, 설명, 종류) - 종류: blocked | rejected | final | other"""
    from pykorail import (
        AccessRestrictedError,
        HttpStatusError,
        KorailError,
        LoginFailedError,
        PasswordChangeRequiredError,
    )

    from telegramBot.korail_client import (
        APP_OUTDATED_MESSAGE,
        PASSWORD_CHANGE_MESSAGE,
        PYKORAIL_FALLBACK_LOGIN_MSG,
        is_app_outdated,
    )

    if isinstance(error, AccessRestrictedError):
        return (
            str(error.code or "-2000"),
            f"코레일 서버가 요청을 차단했습니다 (HTTP {error.status_code}). "
            f"{error.msg or ''}".strip(),
            "blocked",
        )
    if isinstance(error, HttpStatusError):
        return (
            f"HTTP {error.status_code}",
            f"코레일 서버가 요청을 거절했습니다. {error.msg or ''}".strip(),
            "other",
        )
    if isinstance(error, PasswordChangeRequiredError):
        return str(error.code or "WRC000420"), PASSWORD_CHANGE_MESSAGE, "final"
    if is_app_outdated(error):
        return str(error.code), APP_OUTDATED_MESSAGE, "other"
    if isinstance(error, LoginFailedError):
        if error.code is None and error.msg == PYKORAIL_FALLBACK_LOGIN_MSG:
            return (
                "NO_REASON",
                "코레일 서버가 사유 없이 로그인을 거부했습니다.",
                "other",
            )
        # 코레일이 아이디·비밀번호를 거절함: 다시 시도하면 계정 잠금(5회)에 가까워짐
        return str(error.code or "LOGIN_FAILED"), error.msg, "rejected"
    if isinstance(error, KorailError):
        return str(error.code or "KORAIL_ERROR"), error.msg, "other"
    # 연결 실패, 시간 초과, 응답 형식 오류 등
    logger.warning(f"Korail health check request failed: {error!r}")
    return (
        type(error).__name__,
        f"코레일 서버에 연결하지 못했습니다. {str(error)[:300]}".strip(),
        "other",
    )


def _elapsed_ms(start: float) -> int:
    return int((time.perf_counter() - start) * 1000)


# ---------------------------------------------------------------------- 알림 문구


def _kst(value: datetime) -> str:
    """DB의 UTC 시각 → "12/27 08:06" (KST)"""
    local = (value + timedelta(hours=9)).replace(tzinfo=KST)
    return f"{local.month}/{local.day} {local:%H:%M}"


def _timings(check) -> str:
    parts = []
    if check.search_ms is not None:
        parts.append(f"조회 {check.search_ms}ms")
    if check.login_ms is not None:
        parts.append(f"로그인 {check.login_ms}ms")
    return ", ".join(parts)


def failure_message(check: KorailCheckOut) -> str:
    step = STEP_LABELS.get(check.failed_step or "", "점검")
    lines = [
        "⚠️ 코레일 통신 점검 실패",
        f"단계: {step}",
        f"오류: {check.error_code} · {check.error_message}",
        f"시각: {_kst(check.finished_at)} ({check.attempts}회 확인)",
    ]
    timings = _timings(check)
    if timings:
        lines.append(f"응답: {timings}")
    lines.append("기록은 관리자 웹 화면의 '통신 점검' 탭에서 볼 수 있습니다.")
    return "\n".join(lines)


def recovery_message(check: KorailCheckOut, previous: KorailCheck) -> str:
    checked = "열차 조회·로그인" if check.login_ms is not None else "열차 조회"
    step = STEP_LABELS.get(previous.failed_step or "", "점검")
    lines = [
        "✅ 코레일 통신 복구",
        f"{checked} 정상 ({_timings(check)})",
        f"시각: {_kst(check.finished_at)}",
        f"직전 실패: {_kst(previous.finished_at)} {step} {previous.error_code}",
    ]
    return "\n".join(lines)
