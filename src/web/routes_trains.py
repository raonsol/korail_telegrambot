"""열차 목록 조회 (새 예약에서 차편 고르기). 한 번에 한 쪽, next_start 로 이어서 조회"""

import asyncio
from datetime import date, timedelta

from fastapi import APIRouter, Query

from core.errors import ValidationFailed
from core.schemas import MAX_DAYS_AHEAD, TrainTypeKey, _validate_hhmm, now_kst
from core.trains import TrainQuery, TrainSearchOut

from .deps import ServicesDep, SessionDep

router = APIRouter(prefix="/api/trains", tags=["trains"])


@router.get("", response_model=TrainSearchOut)
async def search_trains(
    session: SessionDep,
    services: ServicesDep,
    dep_date: date = Query(alias="date"),
    src: str = Query(min_length=1, max_length=30),
    dst: str = Query(min_length=1, max_length=30),
    start: str = Query(description="HHMM, 이 시각 이후 출발"),
    train_type: TrainTypeKey = "KTX",
    nearby: bool = Query(default=False, description="인근역 출발·도착 열차도 포함"),
):
    query = _query(dep_date, src, dst, start, train_type, nearby)
    # 코레일 요청(블로킹)과 출구 순서 대기는 스레드에서
    return await asyncio.to_thread(services.trains.search, session.korail_id, query)


def _query(dep_date, src, dst, start, train_type, nearby=False) -> TrainQuery:
    try:
        start = _validate_hhmm(start)
    except ValueError as e:
        raise ValidationFailed(str(e))
    src, dst = src.strip(), dst.strip()
    today = now_kst().date()
    if not src or not dst or src == dst:
        raise ValidationFailed("출발역과 도착역을 확인해주세요.")
    if not today <= dep_date <= today + timedelta(days=MAX_DAYS_AHEAD):
        raise ValidationFailed("조회할 수 없는 출발일입니다.")
    return TrainQuery(dep_date, src, dst, start, train_type, nearby)
