"""ReservationRequest 검증 규칙 (봇/웹 공통)"""

from datetime import timedelta

import pytest
from pydantic import ValidationError

from core.schemas import (
    ReservationRequest,
    format_phone,
    account_key,
    is_valid_phone,
    normalize_phone,
    now_kst,
)
from tests.trains import choice


def _request(**overrides):
    data = {
        "dep_date": now_kst().date() + timedelta(days=3),
        "src_station": "서울",
        "dst_station": "부산",
        "trains": [choice()],
    }
    data.update(overrides)
    return ReservationRequest(**data)


class TestReservationRequest:
    def test_valid_defaults(self):
        req = _request()
        assert req.train_type == "KTX"
        assert req.seat_type == "general"

    def test_accepts_compact_date(self):
        future = now_kst().date() + timedelta(days=3)
        req = _request(dep_date=future.strftime("%Y%m%d"))
        assert req.dep_date == future
        assert req.dep_date_compact == future.strftime("%Y%m%d")

    def test_accepts_iso_date(self):
        future = now_kst().date() + timedelta(days=3)
        assert _request(dep_date=future.isoformat()).dep_date == future

    @pytest.mark.parametrize(
        "overrides, message",
        [
            ({"dep_date": now_kst().date() - timedelta(days=1)}, "이전"),
            ({"dep_date": now_kst().date() + timedelta(days=400)}, "60일 이내"),
            # 코레일은 2개월(오늘+60일) 이내 열차만 판매
            ({"dep_date": now_kst().date() + timedelta(days=61)}, "60일 이내"),
            ({"dst_station": "서울"}, "같습니다"),
            ({"trains": []}, "at least 1"),
            ({"trains": [choice(no=str(n)) for n in range(4)]}, "at most 3"),
            ({"trains": [choice(), choice()]}, "두 번"),
            ({"trains": [choice("2500")]}, "올바르지 않은"),
            ({"trains": [choice("9am")]}, "HHMM"),
            ({"src_station": "   "}, "역 이름"),
            ({"train_type": "SRT"}, ""),
            ({"seat_type": "vip"}, ""),
        ],
    )
    def test_rejects_invalid(self, overrides, message):
        with pytest.raises(ValidationError) as exc:
            _request(**overrides)
        assert message in str(exc.value)

    def test_accepts_last_sale_day(self):
        last = now_kst().date() + timedelta(days=60)
        assert _request(dep_date=last).dep_date == last

    def test_rejects_when_every_train_has_left(self):
        from freezegun import freeze_time

        with freeze_time("2026-03-15 01:30:00"):  # 10:30 KST
            today = now_kst().date()
            with pytest.raises(ValidationError, match="모두 이미 출발"):
                _request(dep_date=today, trains=[choice("0900"), choice("1029")])
            # 하나라도 남아 있으면 그 차편만 계속 찾음
            _request(dep_date=today, trains=[choice("0900"), choice("1100")])

    def test_keeps_selection_order_as_priority(self):
        req = _request(trains=[choice("1800"), choice("0900"), choice("1200")])
        assert [t.dep_time for t in req.trains] == ["1800", "0900", "1200"]
        assert (req.dep_time, req.max_dep_time) == ("0900", "1800")

    def test_searches_all_trains_when_a_non_ktx_is_chosen(self):
        chosen = [choice(), choice("1000", train_type="ITX-새마을")]
        assert _request(trains=chosen).train_type == "ALL"
        assert _request(trains=[choice(train_type="KTX-산천")]).train_type == "KTX"

    def test_nearby_only_when_a_chosen_train_needs_it(self):
        assert _request(include_nearby=True).include_nearby is False
        nearby = [choice(dep_station="용산")]
        assert _request(include_nearby=True, trains=nearby).include_nearby is True

    def test_strips_station_names(self):
        req = _request(src_station=" 서울 ", dst_station="부산 ")
        assert (req.src_station, req.dst_station) == ("서울", "부산")


class TestPhoneHelpers:
    def test_normalize_and_format(self):
        assert normalize_phone("010-1234-5678") == "01012345678"
        assert format_phone("01012345678") == "010-1234-5678"
        assert format_phone("123") == "123"

    @pytest.mark.parametrize(
        "phone, valid",
        [
            ("010-1234-5678", True),
            ("01012345678", True),
            ("010 1234 5678", True),
            ("010.1234.5678", True),
            (" 01012345678 ", True),
            ("010-1234-5678a", False),
            ("tel:01012345678", False),
            ("0101234567", False),
            ("02012345678", False),
            ("", False),
        ],
    )
    def test_is_valid_phone(self, phone, valid):
        assert is_valid_phone(phone) is valid

    def test_account_key(self):
        assert account_key("010-1234-5678") == "01012345678"
        assert account_key(" 01012345678 ") == "01012345678"
        assert account_key("Admin@Example.com") == "admin@example.com"
        assert account_key(" 1234567890 ") == "1234567890"
