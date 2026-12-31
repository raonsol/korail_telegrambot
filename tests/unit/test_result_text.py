"""예약 결과 알림 문구 (core/result_text.py, 텔레그램, Web Push)"""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from core.notifier import ReservationEvent, push_message
from core.result_text import (
    TrainResult,
    format_deadline,
    format_dep_date,
    parse_result_text,
)
from core.schemas import KST, ReservationOut
from telegramBot.bot import TelegramBot

TEXT = (
    "[KTX 015]  01/02 07:30~10:12  서울~부산 (2시간 42분), 59800원(1석), "
    "구입기한 12월 31일 18:46"
)
NOW = datetime(2026, 12, 31, 18, 26, tzinfo=KST)
DEADLINE = datetime(2026, 12, 31, 9, 46)  # naive UTC = 18:46 KST


@pytest.fixture(autouse=True)
def fixed_now():
    with patch("core.result_text.now_kst", return_value=NOW):
        yield


def _event(kind="status", **kwargs):
    fields = {
        "id": "r1",
        "owner_id": "01012345678",
        "origin": "telegram",
        "status": "success",
        "dep_date": "20270102",
        "src_station": "서울",
        "dst_station": "부산",
        "dep_time": "0700",
        "max_dep_time": "1200",
        "train_type": "KTX",
        "seat_type": "general",
        "train_type_label": "KTX",
        "seat_type_label": "",
        "attempts": 3,
        "result_text": TEXT,
        "pay_deadline": DEADLINE,
        "created_at": DEADLINE,
        "updated_at": DEADLINE,
        "is_active": False,
        **kwargs,
    }
    return ReservationEvent(ReservationOut(**fields), "running", "worker", kind=kind)


def test_parse():
    assert parse_result_text(TEXT) == TrainResult(
        "KTX 015", "서울 07:30 → 부산 10:12", "59,800원", "1석"
    )


@pytest.mark.parametrize(
    "text", [None, "", "KTX 101", "이미 동일한 예약이 존재합니다."]
)
def test_other_text_is_not_parsed(text):
    assert parse_result_text(text) is None


def test_dates():
    assert format_dep_date("20270102") == "1월 2일 (토)"
    assert format_deadline(DEADLINE) == "오후 6:46"
    midnight = datetime(2026, 12, 31, 15, 5, tzinfo=timezone.utc)
    assert format_deadline(midnight) == "1월 1일 오전 12:05"
    assert format_deadline(DEADLINE + timedelta(hours=-6)) == "오후 12:46"


def test_telegram_success():
    msg = TelegramBot._notification_message(_event())
    assert "🚄 <b>KTX 015</b> · 1월 2일 (토)\n<b>서울 07:30 → 부산 10:12</b>" in msg
    assert "59,800원 · 1석" in msg
    assert "오후 6:46까지 결제하세요" in msg
    assert "[KTX 015]" not in msg


def test_telegram_raw_text_is_escaped():
    msg = TelegramBot._notification_message(
        _event(result_text="안내 <문구> & 확인", pay_deadline=None)
    )
    assert "01/02 서울→부산\n안내 &lt;문구&gt; &amp; 확인" in msg
    assert "20분 안에 결제하세요" in msg

    failed = _event(status="error", error="<html> 오류", result_text=None)
    assert "&lt;html&gt;" in TelegramBot._notification_message(failed)


def test_push():
    msg = push_message(_event())
    assert msg["title"] == "🚄 예약 성공! 오후 6:46까지 결제"
    assert msg["body"] == "KTX 015 · 1월 2일 (토)\n서울 07:30 → 부산 10:12 · 59,800원"
    raw = push_message(_event(result_text="이미 동일한 예약이 존재합니다."))
    assert raw["body"] == "01/02 서울 → 부산\n이미 동일한 예약이 존재합니다."
    assert "오후 6:46까지" in push_message(_event("payment_reminder"))["title"]
