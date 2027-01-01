from telegram import InlineKeyboardButton, InlineKeyboardMarkup


def create_time_keyboard(now=None):
    """차편 목록을 몇 시부터 볼지 고르는 인라인 키보드 (1시간 단위)

    Args:
        now (str, optional): 오늘 출발이면 현재 시각 (HHMM). 지난 시각은 빼고 "지금부터"를 추가

    Returns:
        InlineKeyboardMarkup: callback data 는 time;{HHMM}
    """
    keyboard = []
    first_hour = 5
    if now:
        keyboard.append([InlineKeyboardButton("지금부터", callback_data=f"time;{now}")])
        first_hour = max(first_hour, int(now[:2]) + 1)
    buttons = [
        InlineKeyboardButton(f"{hour:02d}:00", callback_data=f"time;{hour:02d}00")
        for hour in range(first_hour, 24)
    ]
    keyboard += [buttons[i : i + 4] for i in range(0, len(buttons), 4)]
    return InlineKeyboardMarkup(keyboard)
