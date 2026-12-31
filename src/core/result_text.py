"""예약 결과 문구(pykorail ``Reservation`` 표기)를 알림용으로 정리 (텔레그램·Web Push 공통)

예: ``[KTX 015]  10/12 07:30~10:12  서울~부산 (2시간 42분), 59800원(1석), 구입기한 10월 5일 14:52``
웹앱은 같은 일을 ``webapp/src/format.ts`` 의 ``parseResultText`` 로 한다.
"""

import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Optional

from .schemas import KST, now_kst

_TRAIN = re.compile(r"\[([^\]\d]*?)\s*(\d+)\]")
_ROUTE = re.compile(r"(\d{2}:\d{2})~(\d{2}:\d{2})\s+(\S+)~(\S+)")
_FARE = re.compile(r"([\d,]+)원\((\d+)석\)")

_WEEKDAYS = "월화수목금토일"


@dataclass(frozen=True)
class TrainResult:
    train: str  # "KTX 015"
    # 실제 출발·도착역 (인근역 포함 예약은 고른 역과 다를 수 있음)
    route: str  # "서울 07:30 → 부산 10:12"
    fare: str  # "59,800원"
    seats: str  # "1석"


def parse_result_text(text: Optional[str]) -> Optional[TrainResult]:
    """열차·구간·운임을 모두 읽었을 때만 반환 (안내문이거나 형식이 다르면 None → 원문을 그대로 씀)"""
    text = text or ""
    train, route, fare = (p.search(text) for p in (_TRAIN, _ROUTE, _FARE))
    if not (train and route and fare):
        return None
    dep_time, arr_time, dep, arr = route.groups()
    return TrainResult(
        train=f"{train[1].strip()} {train[2]}".strip(),
        route=f"{dep} {dep_time} → {arr} {arr_time}",
        fare=f"{int(fare[1].replace(',', '') or 0):,}원",
        seats=f"{fare[2]}석",
    )


def format_dep_date(value: str) -> str:
    """YYYYMMDD → "1월 2일 (토)" """
    try:
        d = datetime.strptime(value, "%Y%m%d").date()
    except ValueError:
        return value
    return f"{_month_day(d)} ({_WEEKDAYS[d.weekday()]})"


def format_deadline(value: datetime) -> str:
    """결제 기한(naive는 UTC) → "오후 6:46", 오늘(KST)이 아니면 "1월 2일 오후 6:46" """
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    local = value.astimezone(KST)
    half = "오전" if local.hour < 12 else "오후"
    text = f"{half} {local.hour % 12 or 12}:{local.minute:02d}"
    if local.date() != now_kst().date():
        text = f"{_month_day(local.date())} {text}"
    return text


def _month_day(d: date) -> str:
    return f"{d.month}월 {d.day}일"
