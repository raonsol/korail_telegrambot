"""새 예약 화면의 열차 목록 조회 (출구 순서·차단, 이어서 조회, 캐시)"""

from datetime import timedelta
from unittest.mock import Mock

import pytest
from pykorail import AccessRestrictedError, NoResultsError

from core.egress import EgressPool, MemoryGate, parse_egresses
from core.errors import KorailUnavailable, ServiceError
from core.schemas import now_kst
from core.trains import TrainQuery, TrainSearchService


class FakeTrain:
    def __init__(
        self, dep, arr="1200", no="101", general=True, special=False, wait=False
    ):
        self.train_no = no
        self.train_type_name = "KTX"
        self.dep_time = f"{dep}00"
        self.arr_time = f"{arr}00"
        self.duration_minutes = 150
        self._general, self._special, self._wait = general, special, wait

    def has_general_seat(self):
        return self._general

    def has_special_seat(self):
        return self._special

    def has_seat(self):
        return self._general or self._special

    def has_waiting_list(self):
        return self._wait


def _query(start="0900", days=7, train_type="KTX"):
    return TrainQuery(
        dep_date=(now_kst() + timedelta(days=days)).date(),
        src_station="서울",
        dst_station="부산",
        dep_time=start,
        train_type=train_type,
    )


def _service(pages, gate=None, device=None):
    """pages: search 호출마다 돌려줄 열차 목록 (예외면 발생)"""
    client = Mock()
    client.trains.search = Mock(side_effect=pages)
    factory = Mock(return_value=client)
    pool = EgressPool(parse_egresses(""))
    if gate is not None:
        pool._gates[pool.ids[0]] = gate
    service = TrainSearchService(
        pool,
        device_for=lambda _: device,
        client_factory=factory,
        sleep=Mock(),
    )
    return service, client, factory


class TestTrainSearch:
    def test_lists_one_page_with_seat_status(self):
        device = {"profile_id": "p", "android_id": "a" * 16}
        service, client, factory = _service(
            [
                [
                    FakeTrain("0900", no="101", general=False, special=True),
                    FakeTrain("1000", no="103", general=False, wait=True),
                ]
            ],
            device=device,
        )

        result = service.search("01012345678", _query())

        assert [t.train_no for t in result.trains] == ["101", "103"]
        first, second = result.trains
        assert (first.general_seat, first.special_seat, first.waitlist) == (
            False,
            True,
            False,
        )
        assert second.waitlist is True
        assert first.dep_time == "0900" and first.arr_time == "1200"
        # 다음 쪽은 마지막 열차의 출발 시각부터
        assert result.next_start == "1000"
        # 비밀번호 없이 계정의 기기 신원으로 조회하고, 역 마스터 확인 요청은 생략
        assert factory.call_args.kwargs["device"] == device
        assert client.trains.validate_stations is False
        kwargs = client.trains.search.call_args.kwargs
        assert kwargs["include_no_seats"] is True
        assert kwargs["train_type"] == "100"  # TrainType.KTX
        client.close.assert_called_once()

    def test_next_page_moves_on_when_page_has_only_the_start_time(self):
        """쪽 전체가 조회 시각의 열차뿐이면 같은 쪽이 되풀이되지 않게 1분 뒤부터"""
        service, _, _ = _service([[FakeTrain("0900")], [FakeTrain("2359")]])
        assert service.search("01012345678", _query()).next_start == "0901"
        assert service.search("01012345678", _query(start="2359")).next_start is None

    def test_no_results(self):
        service, _, _ = _service([NoResultsError()])
        result = service.search("01012345678", _query())
        assert (result.trains, result.next_start) == ([], None)

    def test_caches_same_query(self):
        page = [FakeTrain("0900"), FakeTrain("1300")]
        service, client, _ = _service([page, page])
        service.search("01012345678", _query())
        service.search("01087654321", _query())
        assert client.trains.search.call_count == 1
        service.search("01012345678", _query(start="1000"))
        assert client.trains.search.call_count == 2

    def test_past_time_today_searches_from_now(self):
        service, client, _ = _service([NoResultsError()])
        service.search("01012345678", _query(start="0000", days=0))
        searched = client.trains.search.call_args.kwargs["depart_after"]
        assert abs((now_kst() - searched).total_seconds()) < 60

    def test_past_date_skips_request(self):
        service, _, factory = _service([])
        assert service.search("01012345678", _query(days=-1)).trains == []
        factory.assert_not_called()

    def test_block_pauses_egress(self):
        gate = MemoryGate()
        service, _, _ = _service(
            [AccessRestrictedError(code="-2000", msg="blocked", status_code=403)],
            gate=gate,
        )
        with pytest.raises(KorailUnavailable):
            service.search("01012345678", _query())
        assert gate.blocked_for() > 0

    def test_blocked_egress_does_not_request(self):
        gate = MemoryGate()
        gate.report_block()
        service, client, _ = _service([[FakeTrain("0900")]], gate=gate)
        with pytest.raises(KorailUnavailable):
            service.search("01012345678", _query())
        client.trains.search.assert_not_called()

    def test_busy_egress(self):
        gate = Mock(
            blocked_for=Mock(return_value=0), reserve_slot=Mock(return_value=60)
        )
        service, client, _ = _service([[FakeTrain("0900")]], gate=gate)
        with pytest.raises(ServiceError) as e:
            service.search("01012345678", _query())
        assert e.value.code == "TRAIN_SEARCH_BUSY"
        client.trains.search.assert_not_called()

    def test_waits_for_egress_slot(self):
        gate = Mock(
            blocked_for=Mock(return_value=0), reserve_slot=Mock(return_value=1.5)
        )
        service, _, _ = _service([[FakeTrain("0900"), FakeTrain("1300")]], gate=gate)
        service.search("01012345678", _query())
        service._sleep.assert_called_once_with(1.5)

    def test_app_outdated(self):
        from pykorail import KorailError

        service, _, _ = _service(
            [KorailError("최신 버전으로 업데이트해 주세요.", "-8204")]
        )
        with pytest.raises(KorailUnavailable) as e:
            service.search("01012345678", _query())
        assert e.value.code == "KORAIL_APP_OUTDATED"
        assert "-8204" in e.value.message

    def test_unexpected_error_is_reported_as_failure(self):
        service, client, _ = _service([RuntimeError("boom")])
        with pytest.raises(ServiceError) as e:
            service.search("01012345678", _query())
        assert e.value.code == "TRAIN_SEARCH_FAILED"
        client.close.assert_called_once()
