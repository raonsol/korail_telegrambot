"""API/서비스 계층에서 사용하는 Pydantic 스키마"""

import re
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Literal, Optional

from pydantic import (
    BaseModel,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)

try:
    from zoneinfo import ZoneInfo

    KST = ZoneInfo("Asia/Seoul")
except Exception:  # tzdata가 없는 환경
    KST = timezone(timedelta(hours=9))

# 예약 가능한 최대 날짜 범위 (코레일은 오늘부터 2개월 이내 열차만 판매)
# 2026-10-24 운행 달력(schedule.runDt)의 판매일 구분이 오늘+60일까지만 판매 중 값이었음
MAX_DAYS_AHEAD = 60

# 한 예약 작업에 고를 수 있는 차편 수 (고른 순서 = 예약 우선순위). 차편마다 코레일 조회가
# 늘 수 있으므로 작게 유지. 웹앱 NewReservationPage.tsx 와 텔레그램도 같은 값
MAX_TRAINS = 3

TRAIN_TYPE_LABELS = {"KTX": "KTX", "ALL": "모든 열차"}
SEAT_TYPE_LABELS = {
    "general": "일반실 우선 예약",
    "general_only": "일반실만 예약",
    "special": "특실 우선 예약",
    "special_only": "특실만 예약",
}

# 예약대기를 신청할 수 있는 좌석 옵션 (코레일의 예약대기 가능 여부는 일반실 기준)
WAITLIST_SEAT_TYPES = ("general", "general_only", "special")

TrainTypeKey = Literal["KTX", "ALL"]
SeatTypeKey = Literal["general", "general_only", "special", "special_only"]


def now_kst() -> datetime:
    return datetime.now(KST)


def pay_deadline_utc(value: Optional[str]) -> Optional[datetime]:
    """워커가 보고한 결제 기한(KST ``YYYYMMDDHHMMSS``)을 DB 기준(naive UTC)으로"""
    if not value:
        return None
    try:
        local = datetime.strptime(value, "%Y%m%d%H%M%S").replace(tzinfo=KST)
    except ValueError:
        return None
    return local.astimezone(timezone.utc).replace(tzinfo=None)


# 휴대폰 번호 입력 안내 (하이픈은 있어도 없어도 됨)
PHONE_FORMAT_HINT = "010-1234-5678 또는 01012345678"
# 숫자 사이 구분자로 허용하는 문자 (하이픈, 공백, 점)
_PHONE_CHARS = re.compile(r"[0-9\s.\-]+")


def normalize_phone(phone: str) -> str:
    """전화번호에서 하이픈/공백 제거"""
    return "".join(ch for ch in str(phone) if ch.isdigit())


def is_valid_phone(phone: str) -> bool:
    """010 휴대폰 번호인지 (010-1234-5678, 01012345678, 010 1234 5678 모두 허용)"""
    text = str(phone).strip()
    if not _PHONE_CHARS.fullmatch(text):
        return False
    digits = normalize_phone(text)
    return len(digits) == 11 and digits.startswith("010")


def account_key(korail_id: str) -> str:
    """코레일 계정 ID → users.id (휴대폰은 숫자만, 이메일은 소문자, 그 밖은 앞뒤 공백 제거)"""
    text = str(korail_id or "").strip()
    if is_valid_phone(text):
        return normalize_phone(text)
    return text.lower() if "@" in text else text


def format_phone(phone: str) -> str:
    """01012345678 -> 010-1234-5678 (코레일 로그인 형식)"""
    d = normalize_phone(phone)
    if len(d) != 11:
        return phone
    return f"{d[:3]}-{d[3:7]}-{d[7:]}"


def _validate_hhmm(value: str) -> str:
    value = str(value)
    if not (len(value) == 4 and value.isdigit()):
        raise ValueError("시간은 HHMM 형식이어야 합니다.")
    hours, minutes = int(value[:2]), int(value[2:])
    if not (0 <= hours <= 23 and 0 <= minutes <= 59):
        raise ValueError("올바르지 않은 시간입니다.")
    return value


def utc_iso(value: Optional[datetime]) -> Optional[str]:
    """DB 시각(naive UTC)을 ISO 8601 UTC 문자열로 (API 응답)"""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


class ReservationStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    ERROR = "error"
    CANCELLED = "cancelled"


ACTIVE_STATUSES = (ReservationStatus.QUEUED.value, ReservationStatus.RUNNING.value)
TERMINAL_STATUSES = (
    ReservationStatus.SUCCESS.value,
    ReservationStatus.FAILED.value,
    ReservationStatus.ERROR.value,
    ReservationStatus.CANCELLED.value,
)


class TrainChoice(BaseModel):
    """예약할 차편 (열차 목록 조회 결과에서 고른 열차)"""

    train_no: str = Field(min_length=1, max_length=10)
    train_type: str = Field(min_length=1, max_length=20)  # "KTX", "ITX-새마을" ...
    dep_time: str  # HHMM
    arr_time: str  # HHMM
    # 실제 출발·도착역 (인근역 포함 조회에서는 고른 역과 다를 수 있음)
    dep_station: Optional[str] = Field(default=None, max_length=30)
    arr_station: Optional[str] = Field(default=None, max_length=30)

    @field_validator("dep_time", "arr_time")
    @classmethod
    def _check_time(cls, value: str) -> str:
        return _validate_hhmm(value)

    @property
    def key(self) -> tuple:
        return self.train_no, self.dep_time, self.dep_station, self.arr_station


class ReservationRequest(BaseModel):
    """예약 요청 (웹 폼과 텔레그램 대화 결과 모두 이 형태로 변환)"""

    dep_date: date
    src_station: str = Field(min_length=1, max_length=30)
    dst_station: str = Field(min_length=1, max_length=30)
    # 예약할 차편 (앞이 우선순위가 높음)
    trains: list[TrainChoice] = Field(min_length=1, max_length=MAX_TRAINS)
    train_type: TrainTypeKey = "KTX"
    seat_type: SeatTypeKey = "general"
    # 고른 차편이 모두 매진이면 (일반실) 예약대기 신청. 특실만 예약에는 적용하지 않음
    allow_waitlist: bool = False
    # 인근역(코레일 앱의 "인접역") 출발·도착 열차도 예약 (예: 용산→대전에 서울→서대전)
    include_nearby: bool = False

    @field_validator("dep_date", mode="before")
    @classmethod
    def _parse_compact_date(cls, value):
        if isinstance(value, str) and len(value) == 8 and value.isdigit():
            return datetime.strptime(value, "%Y%m%d").date()
        return value

    @field_validator("src_station", "dst_station")
    @classmethod
    def _strip_station(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("역 이름을 입력해주세요.")
        return value

    @model_validator(mode="after")
    def _check_consistency(self):
        now = now_kst()
        today = now.date()
        if self.dep_date < today:
            raise ValueError("출발일이 오늘보다 이전입니다.")
        if self.dep_date > today + timedelta(days=MAX_DAYS_AHEAD):
            raise ValueError(
                f"출발일은 오늘부터 {MAX_DAYS_AHEAD}일 이내여야 합니다. "
                "(코레일은 2개월 이내 열차만 판매)"
            )
        if self.src_station == self.dst_station:
            raise ValueError("출발역과 도착역이 같습니다.")
        if self.dep_date == today and self.max_dep_time < now.strftime("%H%M"):
            raise ValueError("고른 차편이 모두 이미 출발했습니다.")
        if len({t.key for t in self.trains}) < len(self.trains):
            raise ValueError("같은 차편을 두 번 고를 수 없습니다.")
        if any(not t.train_type.startswith("KTX") for t in self.trains):
            # KTX 만 조회하면 고른 차편이 결과에 나오지 않음
            self.train_type = "ALL"
        # 인근역 조회는 결과가 많아지므로 고른 차편에 필요할 때만 (고른 차편이 그 역이 아닐 때)
        self.include_nearby = self.include_nearby and any(
            (t.dep_station or self.src_station) != self.src_station
            or (t.arr_station or self.dst_station) != self.dst_station
            for t in self.trains
        )
        if self.seat_type not in WAITLIST_SEAT_TYPES:
            # 코레일의 예약대기 가능 여부는 일반실 기준이라 특실만 예약에는 쓸 수 없음
            self.allow_waitlist = False
        return self

    @property
    def dep_date_compact(self) -> str:
        return self.dep_date.strftime("%Y%m%d")

    @property
    def dep_time(self) -> str:
        """고른 차편 중 가장 이른 출발 시각 (HHMM)"""
        return min(t.dep_time for t in self.trains)

    @property
    def max_dep_time(self) -> str:
        """고른 차편 중 가장 늦은 출발 시각 (HHMM)"""
        return max(t.dep_time for t in self.trains)


class ReservationOut(BaseModel):
    id: str
    owner_id: str
    origin: str
    status: ReservationStatus
    dep_date: str
    src_station: str
    dst_station: str
    dep_time: str
    max_dep_time: str
    # 고른 차편 (우선순위 순). 시간 범위로 만든 이전 예약은 비어 있음
    trains: list[TrainChoice] = []
    train_type: str
    seat_type: str
    train_type_label: str
    seat_type_label: str
    allow_waitlist: bool = False
    include_nearby: bool = False
    attempts: int
    result_text: Optional[str] = None
    # 좌석 대신 예약대기를 신청함 (status=success)
    waitlisted: bool = False
    error: Optional[str] = None
    # 예약 후 관리 (성공한 예약): 코레일 예약번호, 결제 기한, 코레일에서 취소한 시각
    korail_rsv_id: Optional[str] = None
    pay_deadline: Optional[datetime] = None
    korail_cancelled_at: Optional[datetime] = None
    # 코레일 발권 목록에서 결제 완료를 확인한 시각
    korail_paid_at: Optional[datetime] = None
    # 이 서비스에서 코레일 예약을 취소할 수 있는지
    korail_cancellable: bool = False
    created_at: datetime
    updated_at: datetime
    finished_at: Optional[datetime] = None
    is_active: bool

    @field_serializer(
        "created_at",
        "updated_at",
        "finished_at",
        "pay_deadline",
        "korail_cancelled_at",
        "korail_paid_at",
    )
    def _as_utc(self, value: Optional[datetime]):
        return utc_iso(value)

    @classmethod
    def from_model(cls, r) -> "ReservationOut":
        return cls(
            id=r.id,
            owner_id=r.owner_id,
            origin=r.origin,
            status=r.status,
            dep_date=r.dep_date,
            src_station=r.src_station,
            dst_station=r.dst_station,
            dep_time=r.dep_time,
            max_dep_time=r.max_dep_time,
            trains=r.trains or [],
            train_type=r.train_type,
            seat_type=r.seat_type,
            train_type_label=TRAIN_TYPE_LABELS.get(r.train_type, r.train_type),
            seat_type_label=SEAT_TYPE_LABELS.get(r.seat_type, r.seat_type),
            allow_waitlist=bool(r.allow_waitlist),
            include_nearby=bool(r.include_nearby),
            attempts=r.attempts or 0,
            result_text=r.result_text,
            waitlisted=bool(r.waitlisted),
            error=r.error,
            korail_rsv_id=r.korail_rsv_id,
            pay_deadline=r.pay_deadline,
            korail_cancelled_at=r.korail_cancelled_at,
            korail_paid_at=r.korail_paid_at,
            korail_cancellable=(
                r.status == ReservationStatus.SUCCESS.value
                and bool(r.korail_rsv_id)
                and r.korail_cancelled_at is None
                and r.korail_paid_at is None
            ),
            created_at=r.created_at,
            updated_at=r.updated_at,
            finished_at=r.finished_at,
            is_active=r.status in ACTIVE_STATUSES,
        )


class WorkerEvent(BaseModel):
    """워커(subprocess/Celery)가 보내는 상태 보고"""

    reservation_id: str
    token: str
    status: Literal["running", "progress", "success", "failed", "error"]
    attempts: Optional[int] = None
    message: Optional[str] = None
    train_info: Optional[str] = None
    # success 일 때 좌석이 아니라 예약대기를 신청했는지
    waiting: bool = False
    # success 일 때 코레일 예약번호와 결제 기한 (KST YYYYMMDDHHMMSS, 예약대기는 없음)
    korail_rsv_id: Optional[str] = Field(default=None, max_length=20)
    pay_deadline: Optional[str] = Field(default=None, max_length=14)


class Owner(BaseModel):
    """예약 소유자 (전화번호 또는 관리자)"""

    user_id: str
    is_admin: bool = False


ADMIN_USER_ID = "admin"


class UserOut(BaseModel):
    id: str
    phone: str
    name: Optional[str] = None
    is_active: bool
    telegram_linked: bool
    telegram_notify: bool
    created_at: datetime
    last_login_at: Optional[datetime] = None

    @field_serializer("created_at", "last_login_at")
    def _as_utc(self, value: Optional[datetime]):
        return utc_iso(value)

    @classmethod
    def from_model(cls, u) -> "UserOut":
        return cls(
            id=u.id,
            phone=format_phone(u.id),
            name=u.name,
            is_active=u.is_active,
            telegram_linked=u.telegram_chat_id is not None,
            telegram_notify=u.telegram_notify,
            created_at=u.created_at,
            last_login_at=u.last_login_at,
        )
