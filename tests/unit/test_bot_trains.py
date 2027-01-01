"""텔레그램 차편 선택 (여러 편, 고른 순서 = 우선순위)"""

from unittest.mock import AsyncMock, Mock, patch

import pytest

from core.errors import ServiceError
from core.trains import TrainOut, TrainSearchOut
from tests.trains import choice

CHAT = 123456


def _out(dep, no, **extra):
    data = {
        **choice(dep, no=no),
        "duration_minutes": 150,
        "general_seat": False,
        "special_seat": False,
        "waitlist": False,
        **extra,
    }
    return TrainOut(**data)


PAGE = TrainSearchOut(
    trains=[
        _out("0900", "101"),
        _out("0930", "00103", general_seat=True),
        _out("1000", "1001", train_type="ITX-새마을", waitlist=True),
        _out("1030", "105", dep_station="용산"),
    ],
    next_start="1030",
)


@pytest.fixture
def bot(services, valid_request):
    with patch("telegramBot.bot.ApplicationBuilder"):
        from telegramBot.bot import TelegramBot

        bot = TelegramBot("test_token", services)
    bot.send_message = AsyncMock()
    bot.app.bot.edit_message_text = AsyncMock()
    services.trains.search = Mock(return_value=PAGE)
    bot._create_user(CHAT)
    bot.userDict[CHAT]["inProgress"] = True
    bot.userDict[CHAT]["userInfo"]["korailId"] = "010-1234-5678"
    bot.userDict[CHAT]["trainInfo"].update(
        {"depDate": valid_request.dep_date_compact, "srcLocate": "서울"}
    )
    return bot


async def _open(bot):
    await bot._select_dst_station(CHAT, "부산")
    await bot._input_dep_time(CHAT, "0900")


async def _press(bot, action):
    list_id = bot.userDict[CHAT]["trainInfo"]["listId"]
    await bot._handle_train_callback(CHAT, f"trn;{list_id};{action}", 77)


def _shown(bot):
    """마지막으로 바꾼 목록 메시지의 (본문, 버튼 글자들)"""
    kwargs = bot.app.bot.edit_message_text.call_args.kwargs
    rows = kwargs["reply_markup"].inline_keyboard
    return kwargs["text"], [b.text for row in rows for b in row]


def _numbers(bot):
    return [t.train_no for t in bot.userDict[CHAT]["trainInfo"]["trains"]]


@pytest.mark.asyncio
class TestTrainSelection:
    async def test_numbers_follow_selection_order(self, bot):
        await _open(bot)
        await _press(bot, "pick;1")
        await _press(bot, "pick;0")

        text, buttons = _shown(bot)
        assert "1. 09:30→11:30 KTX 103\n2. 09:00→11:30 KTX 101" in text
        assert buttons[0] == "2️⃣ 09:00→11:30 KTX 101 매진"
        assert buttons[1] == "1️⃣ 09:30→11:30 KTX 103 일반 가능"
        assert buttons[-1] == "✅ 2편 선택 완료"

        # 1순위를 빼면 번호를 당김
        await _press(bot, "pick;1")
        assert _shown(bot)[1][0].startswith("1️⃣ 09:00")

    async def test_fourth_train_is_refused(self, bot):
        await _open(bot)
        for i in range(4):
            await _press(bot, f"pick;{i}")
        assert len(_numbers(bot)) == 3
        assert "3편까지" in _shown(bot)[0]

    async def test_selection_survives_paging(self, bot):
        await _open(bot)
        await _press(bot, "pick;0")
        await _press(bot, "next")
        assert bot.services.trains.search.call_args.args[1].dep_time == "1030"
        await _press(bot, "prev")
        assert bot.services.trains.search.call_args.args[1].dep_time == "0900"
        assert _numbers(bot) == ["101"]

    async def test_filters_drop_trains_that_no_longer_match(self, bot):
        await _open(bot)
        await _press(bot, "type")
        await _press(bot, "nearby")
        query = bot.services.trains.search.call_args.args[1]
        assert (query.train_type, query.include_nearby) == ("ALL", True)
        for i in (0, 2, 3):
            await _press(bot, f"pick;{i}")

        await _press(bot, "type")
        assert _numbers(bot) == ["101", "105"]
        await _press(bot, "nearby")
        assert _numbers(bot) == ["101"]
        assert "1편을 선택에서 뺐습니다" in _shown(bot)[0]

    async def test_old_list_buttons_are_ignored(self, bot):
        await _open(bot)
        old = bot.userDict[CHAT]["trainInfo"]["listId"]
        await _press(bot, "next")
        await bot._handle_train_callback(CHAT, f"trn;{old};pick;0", 77)
        assert _numbers(bot) == []

    async def test_done_needs_a_train(self, bot):
        await _open(bot)
        await _press(bot, "done")
        assert bot.userDict[CHAT]["lastAction"] == 8
        await _press(bot, "pick;0")
        await _press(bot, "done")
        assert bot.userDict[CHAT]["lastAction"] == 10

    async def test_search_error_is_shown_and_can_be_retried(self, bot):
        bot.services.trains.search.side_effect = ServiceError("코레일 연결이 바쁩니다.")
        await _open(bot)
        assert "코레일 연결이 바쁩니다." in bot.send_message.call_args.args[1]
        bot.services.trains.search.side_effect = None
        await _press(bot, "refresh")
        assert _shown(bot)[1][0].startswith("09:00")

    async def test_typed_time_moves_the_list(self, bot):
        await _open(bot)
        await bot.handle_progress(CHAT, 8, "1305")
        assert bot.services.trains.search.call_args.args[1].dep_time == "1305"
        await bot.handle_progress(CHAT, 8, "아무 말")
        assert "차편 버튼" in bot.send_message.call_args.args[1]

    async def test_reselect_from_confirm_keeps_selection(self, bot):
        await _open(bot)
        await _press(bot, "pick;0")
        bot.userDict[CHAT]["lastAction"] = 11
        await bot._reselect_trains(CHAT)
        assert bot.userDict[CHAT]["lastAction"] == 8
        assert "1. 09:00" in bot.send_message.call_args.args[1]
        # 예약이 시작된 뒤에는 이전 확인 화면의 버튼을 무시
        bot.userDict[CHAT]["lastAction"] = 12
        await bot._reselect_trains(CHAT)
        assert bot.userDict[CHAT]["lastAction"] == 12

    async def test_changing_station_clears_selection(self, bot):
        await _open(bot)
        await _press(bot, "pick;0")
        await bot._select_dst_station(CHAT, "대전")
        assert _numbers(bot) == []

    async def test_callback_data_fits_telegram_limit(self, bot):
        await _open(bot)
        rows = bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard
        assert all(len(b.callback_data.encode()) <= 64 for row in rows for b in row)
