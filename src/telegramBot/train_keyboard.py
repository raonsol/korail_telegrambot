"""차편 목록 인라인 키보드 (고른 순서대로 번호 = 예약 우선순위)"""

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

NUMBERS = ("1️⃣", "2️⃣", "3️⃣")


def train_label(train) -> str:
    """차편 한 줄 표시 (core.schemas.TrainChoice)"""
    return (
        f"{train.dep_time[:2]}:{train.dep_time[2:]}→"
        f"{train.arr_time[:2]}:{train.arr_time[2:]} "
        f"{train.train_type} {train.train_no.lstrip('0')}"
    )


def _seat_label(train) -> str:
    seats = [
        name
        for name, available in (
            ("일반", train.general_seat),
            ("특실", train.special_seat),
        )
        if available
    ]
    if seats:
        return "·".join(seats) + " 가능"
    return "매진(대기 가능)" if train.waitlist else "매진"


def create_train_keyboard(train_info) -> InlineKeyboardMarkup:
    """차편 선택 키보드

    Args:
        train_info: bot.py 대화 상태의 trainInfo. callback data 는
            trn;{listId};{동작}[;{줄 번호}] - 이전 목록의 버튼은 listId 로 구분
    """

    def button(text, *action):
        data = ";".join(["trn", str(train_info["listId"]), *map(str, action)])
        return InlineKeyboardButton(text, callback_data=data)

    route = (train_info["srcLocate"], train_info["dstLocate"])
    ranks = {t.key: i for i, t in enumerate(train_info["trains"])}
    keyboard = []
    for index, train in enumerate(train_info["listed"]):
        key = (train.train_no, train.dep_time, train.dep_station, train.arr_station)
        text = f"{train_label(train)} {_seat_label(train)}"
        if train_info["includeNearby"] and key[2:] != route:
            text += f" ({train.dep_station}→{train.arr_station})"
        if key in ranks:
            text = f"{NUMBERS[ranks[key]]} {text}"
        keyboard.append([button(text, "pick", index)])

    paging = []
    if len(train_info["pages"]) > 1:
        paging.append(button("◀️ 이전", "prev"))
    paging.append(button("🔄 새로고침", "refresh"))
    if train_info["nextStart"]:
        paging.append(button("다음 ▶️", "next"))
    keyboard.append(paging)
    keyboard.append(
        [
            button(
                "모든 열차 보기" if train_info["trainType"] == "KTX" else "KTX만 보기",
                "type",
            ),
            button(
                "인근역 빼기" if train_info["includeNearby"] else "인근역 포함",
                "nearby",
            ),
            button("시각 바꾸기", "time"),
        ]
    )
    if train_info["trains"]:
        keyboard.append([button(f"✅ {len(train_info['trains'])}편 선택 완료", "done")])
    return InlineKeyboardMarkup(keyboard)
