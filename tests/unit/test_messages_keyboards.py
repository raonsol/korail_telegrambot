"""
Unit tests for messages and keyboard utilities
"""

import pytest
from unittest.mock import Mock, AsyncMock
from datetime import datetime
from telegram import InlineKeyboardMarkup


class TestMessages:
    """Test Messages class"""

    def test_start_message_shows_version(self):
        """Start message shows the internal version from version.py"""
        from telegramBot.messages import Messages
        from version import VERSION

        assert f"[rs-korailbot:{VERSION}]" in Messages.Info.START_MESSAGE

    def test_confirm_details_formatting(self):
        """Test CONFIRM_DETAILS message formatting"""
        from telegramBot.messages import Messages

        formatted = Messages.Info.CONFIRM_DETAILS.format(
            depDate="20250115",
            srcLocate="서울",
            dstLocate="부산",
            trains="1. 09:00→11:30 KTX 101",
            specialInfoShow="일반실 우선 예약",
            waitlistShow="사용 안 함",
        )

        assert "20250115" in formatted
        assert "서울" in formatted
        assert "부산" in formatted
        assert "1. 09:00→11:30 KTX 101" in formatted
        assert "일반실 우선 예약" in formatted
        assert "예약대기 : 사용 안 함" in formatted

    def test_reserve_success_formatting(self):
        """Test RESERVE_SUCCESS message formatting"""
        from telegramBot.messages import Messages

        train_info = "KTX 001 (09:00~11:30)"
        formatted = Messages.Info.RESERVE_SUCCESS.format(
            reserveInfo=train_info, deadline="오후 6:46까지"
        )

        assert train_info in formatted
        assert "오후 6:46까지 결제하세요" in formatted

    def test_reserve_already_doing_formatting(self):
        """Test RESERVE_ALREADY_DOING message formatting"""
        from telegramBot.messages import Messages

        formatted = Messages.Error.RESERVE_ALREADY_DOING.format(
            depDate="20250115",
            srcLocate="서울",
            dstLocate="부산",
            trains="1. 09:00→11:30 KTX 101",
            specialInfoShow="일반실 우선 예약",
        )

        assert "20250115" in formatted
        assert "서울" in formatted
        assert "부산" in formatted


class TestCalendarKeyboard:
    """Test calendar keyboard functionality"""

    def test_create_callback_data(self):
        """Test callback data creation"""
        from telegramBot.calendar_keyboard import create_callback_data

        callback = create_callback_data("calendar_day", 2025, 1, 15)

        assert callback == "calendar_day;2025;1;15"

    def test_create_calendar_default(self):
        """Test calendar creation with default (current) date"""
        from telegramBot.calendar_keyboard import create_calendar

        calendar_markup = create_calendar()

        assert isinstance(calendar_markup, InlineKeyboardMarkup)
        assert len(calendar_markup.inline_keyboard) > 0

        # First row should contain month/year
        first_row = calendar_markup.inline_keyboard[0]
        assert len(first_row) == 1

        # Second row should contain weekdays
        second_row = calendar_markup.inline_keyboard[1]
        assert len(second_row) == 7

    def test_create_calendar_specific_date(self):
        """Test calendar creation with specific date"""
        from telegramBot.calendar_keyboard import create_calendar

        calendar_markup = create_calendar(2025, 1)

        assert isinstance(calendar_markup, InlineKeyboardMarkup)

        # First row contains month/year
        first_row = calendar_markup.inline_keyboard[0]
        month_year_button = first_row[0]
        assert "2025" in month_year_button.text
        assert "1월" in month_year_button.text

    def test_create_calendar_navigation_buttons(self):
        """Test calendar has navigation buttons"""
        from telegramBot.calendar_keyboard import create_calendar

        calendar_markup = create_calendar(2025, 1)

        # Last row should have prev/next buttons
        last_row = calendar_markup.inline_keyboard[-1]
        assert len(last_row) == 3
        assert "◀️" in last_row[0].text
        assert "▶️" in last_row[2].text

    @pytest.mark.asyncio
    async def test_handle_calendar_action_day_select(self):
        """Test calendar day selection"""
        from telegramBot.calendar_keyboard import handle_calendar_action

        # Mock update and context
        update = Mock()
        update.callback_query = Mock()
        update.callback_query.data = "calendar_day;2025;1;15"
        update.callback_query.message = Mock()
        update.callback_query.message.chat_id = 123456
        update.callback_query.message.message_id = 1
        update.callback_query.message.text = "Select a date"

        context = Mock()
        context.bot = Mock()
        context.bot.edit_message_text = AsyncMock()

        selected, date = await handle_calendar_action(update, context)

        assert selected is True
        assert isinstance(date, datetime)
        assert date.year == 2025
        assert date.month == 1
        assert date.day == 15

    @pytest.mark.asyncio
    async def test_handle_calendar_action_ignore(self):
        """Test calendar ignore action"""
        from telegramBot.calendar_keyboard import handle_calendar_action

        update = Mock()
        update.callback_query = Mock()
        update.callback_query.data = "calendar_ignore;2025;1;0"
        update.callback_query.answer = AsyncMock()

        context = Mock()

        selected, date = await handle_calendar_action(update, context)

        assert selected is False
        assert date is None
        update.callback_query.answer.assert_called_once()

    @pytest.mark.asyncio
    async def test_handle_calendar_action_prev_month(self):
        """Test calendar previous month navigation"""
        from telegramBot.calendar_keyboard import handle_calendar_action

        update = Mock()
        update.callback_query = Mock()
        update.callback_query.data = "calendar_prev;2025;2;1"
        update.callback_query.message = Mock()
        update.callback_query.message.chat_id = 123456
        update.callback_query.message.message_id = 1
        update.callback_query.message.text = "Select a date"

        context = Mock()
        context.bot = Mock()
        context.bot.edit_message_text = AsyncMock()

        selected, date = await handle_calendar_action(update, context)

        assert selected is False
        assert date is None
        context.bot.edit_message_text.assert_called_once()

    @pytest.mark.asyncio
    async def test_handle_calendar_action_next_month(self):
        """Test calendar next month navigation"""
        from telegramBot.calendar_keyboard import handle_calendar_action

        update = Mock()
        update.callback_query = Mock()
        update.callback_query.data = "calendar_next;2025;1;31"
        update.callback_query.message = Mock()
        update.callback_query.message.chat_id = 123456
        update.callback_query.message.message_id = 1
        update.callback_query.message.text = "Select a date"

        context = Mock()
        context.bot = Mock()
        context.bot.edit_message_text = AsyncMock()

        selected, date = await handle_calendar_action(update, context)

        assert selected is False
        assert date is None
        context.bot.edit_message_text.assert_called_once()


class TestTimeKeyboard:
    """차편 목록을 몇 시부터 볼지 고르는 키보드"""

    @staticmethod
    def _data(keyboard):
        return [b.callback_data for row in keyboard.inline_keyboard for b in row]

    def test_future_date_starts_in_the_early_morning(self):
        from telegramBot.time_keyboard import create_time_keyboard

        data = self._data(create_time_keyboard())
        assert (data[0], data[-1]) == ("time;0500", "time;2300")

    def test_today_offers_now_and_later_hours_only(self):
        from telegramBot.time_keyboard import create_time_keyboard

        data = self._data(create_time_keyboard("2142"))
        assert data == ["time;2142", "time;2200", "time;2300"]
        assert self._data(create_time_keyboard("2342")) == ["time;2342"]
