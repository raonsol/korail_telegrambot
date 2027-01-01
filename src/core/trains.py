"""열차 목록 조회 (새 예약에서 차편을 고를 때 열차와 좌석 상황을 보여 줌)

코레일 열차 조회는 로그인이 필요 없으므로 비밀번호 없이, 그 계정의 예약과 같은
출구(IP)·기기 신원으로 요청한다. 출구별 요청 간격(KORAIL_EGRESS_RPM)과 차단 대기를
예약 워커와 함께 지키고, 같은 조건은 잠시 캐시해 코레일 요청을 줄인다.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Callable, Optional

from pydantic import BaseModel

from .cache import TTLCache
from .egress import EgressPool, NullGate, wait_for_slot
from .errors import KorailUnavailable, ServiceError
from .schemas import KST, now_kst

logger = logging.getLogger(__name__)

# 같은 조건 재조회는 이 시간 동안 캐시 (좌석 상황은 계속 바뀌므로 짧게)
CACHE_TTL_SECONDS = 30
CACHE_MAX_ENTRIES = 200

BLOCKED_MESSAGE = (
    "코레일 서버가 요청을 일시적으로 차단해 열차를 조회할 수 없습니다. "
    "잠시 후 다시 시도해주세요."
)
BUSY_MESSAGE = "열차 조회 요청이 많습니다. 잠시 후 다시 시도해주세요."
FAILED_MESSAGE = "열차를 조회하지 못했습니다. 잠시 후 다시 시도해주세요."


class TrainOut(BaseModel):
    train_no: str  # "015"
    train_type: str  # "KTX", "KTX-산천", "ITX-새마을" ...
    dep_time: str  # HHMM
    arr_time: str  # HHMM
    duration_minutes: Optional[int] = None
    general_seat: bool
    special_seat: bool
    # 매진이지만 (일반실) 예약대기를 받는 열차
    waitlist: bool
    # 실제 출발·도착역 (인근역 포함 조회에서는 고른 역과 다를 수 있음)
    dep_station: Optional[str] = None
    arr_station: Optional[str] = None


class TrainSearchOut(BaseModel):
    trains: list[TrainOut]
    # 다음 쪽을 조회할 시각 (HHMM). 이 쪽의 마지막 열차 출발 시각이라 그 시각의 열차가 다시
    # 나올 수 있으므로 호출 측이 거름. None 이면 그날 마지막 열차까지 봄
    next_start: Optional[str] = None


@dataclass(frozen=True)
class TrainQuery:
    dep_date: date
    src_station: str
    dst_station: str
    dep_time: str  # HHMM (이 시각 이후 출발)
    train_type: str  # "KTX" | "ALL"
    # 인근역(코레일 앱의 "인접역") 출발·도착 열차도 포함 (예약 조건의 include_nearby)
    include_nearby: bool = False


class TrainSearchService:
    def __init__(
        self,
        egresses: EgressPool,
        device_for: Callable[[str], Optional[dict]] = lambda _: None,
        client_factory: Optional[Callable[..., object]] = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.egresses = egresses
        self.device_for = device_for
        self._client_factory = client_factory
        self._sleep = sleep
        self._cache: TTLCache[TrainQuery, TrainSearchOut] = TTLCache(
            CACHE_TTL_SECONDS, CACHE_MAX_ENTRIES, clock
        )

    def search(self, korail_id: str, query: TrainQuery) -> TrainSearchOut:
        """한 쪽(코레일 조회 1회, 보통 10편). 블로킹이므로 스레드에서 호출"""
        depart_after = _depart_after(query)
        if depart_after is None:
            # 이미 지난 날짜
            return TrainSearchOut(trains=[])

        cached = self._cache.get(query)
        if cached is not None:
            return cached

        result = self._search_page(korail_id, query, depart_after)
        self._cache.put(query, result)
        return result

    def _search_page(
        self, korail_id: str, query: TrainQuery, depart_after: datetime
    ) -> TrainSearchOut:
        from pykorail import AccessRestrictedError, NoResultsError, TrainType

        from telegramBot.korail_client import (
            APP_OUTDATED_MESSAGE,
            create_korail_client,
            is_app_outdated,
        )
        from .runner import TRAIN_TYPES

        egress = self.egresses.for_account(korail_id)
        gate = self.egresses.gate(egress.id) if egress else NullGate()
        factory = self._client_factory or create_korail_client
        client = factory(egress.proxy_url, device=self.device_for(korail_id))
        # 역 이름은 화면의 역 목록에서만 고르므로 역 마스터 확인 요청(조회마다 1회)을 생략
        client.trains.validate_stations = False

        try:
            self._wait_for_slot(gate)
            try:
                found = client.trains.search(
                    query.src_station,
                    query.dst_station,
                    depart_after=depart_after,
                    train_type=TRAIN_TYPES.get(query.train_type, TrainType.KTX),
                    include_no_seats=True,
                    include_nearby_stations=query.include_nearby,
                )
            except NoResultsError:
                found = []
        except AccessRestrictedError as e:
            # 차단 중에 같은 출구로 계속 요청하면 차단이 길어지므로 예약 워커와 함께 쉼
            logger.error(
                "코레일 서버 차단 응답 (단계=열차 목록, 출구=%s): %s",
                egress.id or "direct",
                e,
            )
            gate.report_block()
            raise KorailUnavailable(BLOCKED_MESSAGE)
        except (KorailUnavailable, ServiceError):
            raise
        except Exception as e:
            if is_app_outdated(e):
                raise KorailUnavailable(
                    APP_OUTDATED_MESSAGE, code="KORAIL_APP_OUTDATED"
                )
            logger.warning(f"Train list search failed: {e}")
            raise ServiceError(FAILED_MESSAGE, code="TRAIN_SEARCH_FAILED")
        finally:
            close = getattr(client, "close", None)
            if callable(close):
                close()

        if not found:
            return TrainSearchOut(trains=[])
        trains: dict[tuple, TrainOut] = {}
        for train in found:
            out = _out(train)
            # 인근역 조회는 같은 열차가 역 조합마다 나오므로 역까지 키에 포함
            trains.setdefault(
                (out.train_no, out.dep_time, out.dep_station, out.arr_station), out
            )
        return TrainSearchOut(
            trains=sorted(trains.values(), key=lambda t: t.dep_time),
            next_start=_next_start(depart_after, found[-1].dep_time[:4]),
        )

    def _wait_for_slot(self, gate) -> None:
        wait_for_slot(
            gate,
            self._sleep,
            blocked=KorailUnavailable(BLOCKED_MESSAGE),
            busy=ServiceError(BUSY_MESSAGE, code="TRAIN_SEARCH_BUSY"),
        )


def _next_start(searched: datetime, last: str) -> Optional[str]:
    """다음 쪽 조회 시각. 쪽 경계에서 같은 시각의 열차를 빠뜨리지 않도록 마지막 열차 시각부터"""
    if last > searched.strftime("%H%M"):
        return last
    # 쪽 전체가 조회 시각의 열차뿐이면 같은 쪽이 되풀이되므로 1분 뒤부터
    following = searched + timedelta(minutes=1)
    return following.strftime("%H%M") if following.date() == searched.date() else None


def _depart_after(query: TrainQuery) -> Optional[datetime]:
    """조회 시작 시각 (KST). 오늘의 지난 시각은 지금부터, 지난 날짜면 None"""
    requested = datetime.strptime(
        f"{query.dep_date:%Y%m%d}{query.dep_time}", "%Y%m%d%H%M"
    ).replace(tzinfo=KST)
    now = now_kst()
    if requested >= now:
        return requested
    return now if query.dep_date == now.date() else None


def _out(train) -> TrainOut:
    return TrainOut(
        train_no=train.train_no,
        train_type=train.train_type_name,
        dep_time=train.dep_time[:4],
        arr_time=train.arr_time[:4],
        duration_minutes=train.duration_minutes,
        general_seat=train.has_general_seat(),
        special_seat=train.has_special_seat(),
        waitlist=not train.has_seat() and train.has_waiting_list(),
        dep_station=_text(getattr(train, "dep_name", None)),
        arr_station=_text(getattr(train, "arr_name", None)),
    )


def _text(value) -> Optional[str]:
    return value if isinstance(value, str) and value else None
