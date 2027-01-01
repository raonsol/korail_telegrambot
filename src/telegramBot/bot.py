import asyncio
import html
import itertools
import logging
import time
from datetime import datetime, timedelta, timezone

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
    CallbackQueryHandler,
)
from telegram.constants import ParseMode
from telegram.error import TelegramError
from pydantic import ValidationError

from .korail_client import ReserveHandler
from .messages import Messages
from .calendar_keyboard import create_calendar, handle_calendar_action
from .time_keyboard import create_time_keyboard
from .train_keyboard import create_train_keyboard, train_label
from .station_keyboard import search_stations, create_station_keyboard
from config import settings
from core.auth import default_korail_login
from core.errors import KorailPasswordChangeRequired, KorailUnavailable, ServiceError
from core.notifier import ReservationEvent
from core.result_text import format_deadline, format_dep_date, parse_result_text
from core.schemas import (
    ADMIN_USER_ID,
    KST,
    MAX_DAYS_AHEAD,
    MAX_TRAINS,
    PHONE_FORMAT_HINT,
    SEAT_TYPE_LABELS,
    WAITLIST_SEAT_TYPES,
    Owner,
    ReservationRequest,
    ReservationStatus,
    TrainChoice,
    account_key,
    format_phone,
    is_valid_phone,
    normalize_phone,
    now_kst,
)

from core.trains import TrainQuery

logger = logging.getLogger(__name__)


def is_affirmative(data):
    return str(data).upper() == "Y" or str(data) == "예"


def is_negative(data):
    return str(data).upper() == "N" or str(data) == "아니오"


def is_valid_time(str):
    try:
        print("time: ", str)
        if not (len(str) == 4 and str.isdigit()):
            return False

        hours = int(str[:2])
        minutes = int(str[2:])
        if not (0 <= hours <= 23 and 0 <= minutes <= 59):
            return False
        else:
            return True

    except ValueError:
        return False


# /mytickets 에 종류별로 보여 줄 최대 항목 수 (텔레그램 메시지는 4096자까지)
MYTICKETS_MAX_ITEMS = 10


class TelegramBot:
    """텔레그램 채널 어댑터

    대화 상태 머신(userDict)만 담당하고, 예약 실행/취소/조회는
    ``core.reservations.ReservationService`` 에 위임합니다.
    예약 결과 알림은 ``deliver()`` 로 받습니다 (Notifier 채널).
    """

    def __init__(self, token: str, services=None):
        self.token = token
        self.app = ApplicationBuilder().token(self.token).build()
        self._register_handlers()
        self.lastSentMessage = None
        self.services = services
        # 차편 목록 번호 - 이전 목록 메시지의 버튼을 구분 (재시작해도 겹치지 않게 현재 시각부터)
        self._list_ids = itertools.count(int(time.time()))

    # userDict : 대화 진행 상태 (메모리)
    # {
    #   123123: {
    #     "inProgress": True,
    #     "lastAction": 4,
    #     "userInfo": {"korailId": "010-1111-1111", "korailPw": "...",
    #                  "ownerId": "01011111111", "isAdmin": False},
    #     "trainInfo": {"srcLocate": "광명", "dstLocate": "광주송정", "depDate": "20210204"},
    #   }
    # }
    userDict = {}

    # Group for get notification
    subscribes = []

    @property
    def reservations(self):
        return self.services.reservations

    @property
    def users(self):
        return self.services.users

    async def set_webhook(self, url):
        try:
            result = await self.app.bot.set_webhook(url)
            return result
        except Exception as e:
            raise e

    async def delete_webhook(self):
        await self.app.bot.delete_webhook()
        print("Webhook deleted")

    def start(self):
        self.app.start()

    def stop(self):
        self.app.stop()

    def _register_handlers(self):
        """Register all bot command handlers"""

        # 명령어 처리를 위한 핸들러
        command_handlers = {
            "start": self.start_func,
            "cancel": self.cancel_func,
            "mytickets": self.my_tickets,
            "subscribe": self.subscribe_user,
            "status": self.get_status_info,
            "cancelall": self.cancel_all,
            "allusers": self.get_all_users,
            "help": self.return_help,
            "broadcast": self.broadcast_message,
            "users": self.list_registered_users,
            "adduser": self.add_registered_user,
            "deluser": self.delete_registered_user,
        }
        for command, handler in command_handlers.items():
            self.app.add_handler(CommandHandler(command, handler))

        # 알 수 없는 명령어 처리를 위한 핸들러
        self.app.add_handler(
            MessageHandler(filters.COMMAND, self._handle_unknown_command)
        )
        # 일반 메세지 처리를 위한 핸들러
        self.app.add_handler(
            MessageHandler(filters.TEXT & (~filters.COMMAND), self._handle_chat_message)
        )
        # 메뉴 버튼 처리를 위한 핸들러
        self.app.add_handler(CallbackQueryHandler(self._handle_callback))

    async def handle_progress(self, chat_id, action, data=""):
        actions = {
            1: self._start_accept,
            2: self._input_id,
            3: self._input_pw,
            4: self._input_date_str,
            5: self._input_src_station,
            6: self._input_dst_station,
            7: self._input_dep_time,
            8: self._remind_train_list,
            10: self._input_seat_type,
            13: self._input_waitlist,
            11: self._start_reserve,
        }

        handler = actions.get(action, self._handle_invalid_action)
        await handler(chat_id, data)

    async def _handle_unknown_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ):
        chat_id = update.message.chat_id
        await self.send_message(
            chat_id, "알 수 없는 명령어입니다. /help를 입력해 도움말을 확인하세요."
        )

    async def _handle_chat_message(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ):
        messageText = update.message.text
        chat_id = update.effective_chat.id
        inProgress, progressNum = self._get_user_progress(chat_id)
        print(
            f"chat_id : {chat_id} , TEXT : {messageText}, InProgress : {inProgress}, Progress : {progressNum}"
        )
        if progressNum == 12:
            await self._already_doing(chat_id)
        else:
            if inProgress:
                await self.handle_progress(chat_id, progressNum, messageText)
            else:
                await self.send_message(
                    chat_id,
                    "[진행중인 예약프로세스가 없습니다]\n/start 를 입력하여 작업을 시작하세요.\n",
                )

        return {"msg": self.lastSentMessage}

    async def _handle_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ):
        query = update.callback_query
        await query.answer()
        chat_id = query.message.chat_id

        if query.data.startswith("start_"):
            await self._start_accept(chat_id, query.data)
        elif query.data.startswith("time;"):
            await self._input_dep_time(chat_id, query.data.split(";", 1)[1])
        elif query.data.startswith("trn;"):
            await self._handle_train_callback(
                chat_id, query.data, query.message.message_id
            )
        elif query.data == "reselect_trains":
            await self._reselect_trains(chat_id)
        elif query.data.startswith("seat_type_"):
            await self._input_seat_type(chat_id, query.data)
        elif query.data.startswith("waitlist_"):
            await self._input_waitlist(chat_id, query.data)
        elif query.data.startswith("confirm_"):
            await self._start_reserve(chat_id, query.data)
        elif query.data.startswith("kcancel_"):
            await self._handle_korail_cancel_callback(chat_id, query.data)
        elif query.data.startswith("kres_"):
            await self._handle_my_tickets_callback(chat_id, query.data)
        elif query.data.startswith("calendar_"):
            selected, date = await handle_calendar_action(update, context)
            if selected:
                await self._input_date(chat_id, date)
        elif query.data.startswith("station_src;"):
            station_name = query.data.split(";", 1)[1]
            await self._select_src_station(chat_id, station_name)
        elif query.data.startswith("station_dst;"):
            station_name = query.data.split(";", 1)[1]
            await self._select_dst_station(chat_id, station_name)
        elif query.data.startswith("stn_page;"):
            _, action, search_query, page = query.data.split(";")
            await self._search_and_show_stations(
                chat_id, search_query, action, int(page)
            )
        elif query.data.startswith("login_"):
            await self._handle_login_callback(chat_id, query.data)
        elif query.data.startswith("cancel_"):
            await self._handle_cancel_callback(chat_id, query.data)

    async def _handle_login_callback(self, chat_id, callback_data):
        """로그인 실패 후 사용자 선택 처리"""
        if callback_data == "login_back":
            # 전화번호 입력 단계로 돌아가기
            self.userDict[chat_id]["userInfo"]["korailId"] = "no-login-yet"
            self.userDict[chat_id]["userInfo"]["korailPw"] = "no-login-yet"
            self.userDict[chat_id]["lastAction"] = 2
            msg = Messages.Info.INPUT_ID
            await self.send_message(chat_id, msg)

    async def _handle_cancel_callback(self, chat_id, callback_data):
        """Handle cancel reservation callback"""
        if callback_data == "cancel_all":
            success = await self._cancel_reservation(chat_id)
            if success:
                msg = "모든 예약이 취소되었습니다."
            else:
                msg = "예약 취소 중 오류가 발생했습니다."
            await self.send_message(chat_id, msg)

        elif callback_data == "cancel_back":
            msg = "취소 작업이 중단되었습니다."
            await self.send_message(chat_id, msg)

        else:
            reservation_id = callback_data.replace("cancel_", "", 1)
            success = await self._cancel_reservation(chat_id, reservation_id)
            if success:
                msg = "선택한 예약이 취소되었습니다."
            else:
                msg = "예약 취소 중 오류가 발생했습니다."
            await self.send_message(chat_id, msg)

    def _reset_user_state(self, chat_id):
        self.userDict[chat_id]["inProgress"] = False
        self.userDict[chat_id]["lastAction"] = 0
        self.userDict[chat_id]["trainInfo"] = {}

    def _create_user(self, chat_id):
        self.userDict[chat_id] = {
            "inProgress": False,
            "lastAction": 0,
            "userInfo": {
                "korailId": "no-login-yet",
                "korailPw": "no-login-yet",
            },
            "trainInfo": {},
        }

    def ensure_user_exists(self, chat_id):
        """Ensure user exists in userDict"""
        if chat_id not in self.userDict:
            self._create_user(chat_id)

    async def _handle_invalid_action(self, chat_id, data):
        await self.send_message(
            chat_id,
            "이상이 발생했습니다. /cancel 이나 /start 를 통해 다시 프로그램을 시작해주세요.",
        )

    def _get_user_progress(self, chat_id):
        if chat_id in self.userDict:
            progressNum = self.userDict[chat_id]["lastAction"]
        else:
            self._create_user(chat_id)
            progressNum = 0
        inProgress = self.userDict[chat_id]["inProgress"]
        return inProgress, progressNum

    async def send_message(self, chat_id, text, reply_markup=None, parse_mode=None):
        """Send message using telegram bot API"""
        try:
            message = await self.app.bot.send_message(
                chat_id=chat_id,
                text=text,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
            )
            self.lastSentMessage = text
            # print(f"Send message to {chat_id} : {text}")
            return message
        except TelegramError as e:
            print(f"Failed to send message to {chat_id}: {e}")
            return None

    async def start_func(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat_id = update.message.chat_id
        self.ensure_user_exists(chat_id)
        self.userDict[chat_id]["inProgress"] = True
        self.userDict[chat_id]["lastAction"] = 1

        keyboard = [[InlineKeyboardButton("시작하기", callback_data="start_yes")]]
        reply_markup = InlineKeyboardMarkup(keyboard)
        await self.send_message(
            chat_id=chat_id,
            text=Messages.Info.START_MESSAGE,
            reply_markup=reply_markup,
        )

        return None

    async def _start_accept(self, chat_id, data):
        if data == settings.admin_password:
            # 운영 알림(코레일 통신 점검 실패·복구)을 받을 대화로 기억 (재시작해도 유지)
            self._register_admin_chat(chat_id)
            username = settings.admin_korail_id
            password = settings.admin_korail_pw

            if not (username and password):
                self._reset_user_state(chat_id)
                msg = "관리자 계정 정보가 설정되지 않았습니다."
                await self.send_message(chat_id, msg)
                return None

            self.userDict[chat_id]["userInfo"].update(
                {
                    "korailId": username,
                    "korailPw": password,
                    "ownerId": ADMIN_USER_ID,
                    "isAdmin": True,
                }
            )

            self.userDict[chat_id]["userInfo"].pop("korailLogin", None)
            loginSuc, loginError = self._korail_login(username, password)
            if loginSuc:
                self.userDict[chat_id]["userInfo"]["korailLogin"] = (username, password)
                msg = Messages.Info.INPUT_DATE
                self.userDict[chat_id]["lastAction"] = 4
                await self.send_message(chat_id, msg, reply_markup=create_calendar())
            else:
                self._reset_user_state(chat_id)
                msg = f"""관리자 계정으로 로그인에 실패하였습니다.
사유 : {loginError}

ADMIN_KORAIL_ID / ADMIN_KORAIL_PW 설정을 확인해주세요."""
                await self.send_message(chat_id, msg)
            return None

        if data == "start_yes":
            self.userDict[chat_id]["lastAction"] = 2
            msg = Messages.Info.INPUT_ID
        else:
            msg = "잘못된 입력입니다. 다시 시도해주세요."

        await self.send_message(chat_id, msg)
        return None

    def _korail_login(self, username, password):
        """코레일 로그인 확인 (그 계정의 예약과 같은 출구로). (성공 여부, 실패 사유)"""
        try:
            return default_korail_login(
                username,
                password,
                self.services.egresses,
                handler_cls=ReserveHandler,
                # 그 계정의 고정 기기 신원 (예약 워커와 같은 Android ID)
                device=self.users.korail_device(username),
            )
        except (KorailUnavailable, KorailPasswordChangeRequired) as e:
            return False, e.message

    async def _input_id(self, chat_id, data):
        normalized_data = normalize_phone(data)

        # 하이픈 유무와 관계없이 010 휴대폰 번호면 허용
        if not is_valid_phone(data):
            msg = f"올바른 전화번호 형식을 입력해주세요. ({PHONE_FORMAT_HINT})"
        elif not self.users.is_allowed(normalized_data):
            msgToSubscribers = f"{data}는 등록되지 않은 사용자입니다."
            await self.broadcast_message(msgToSubscribers)
            self._reset_user_state(chat_id)
            msg = "등록되지 않은 사용자입니다."
        else:
            # Format phone number with hyphens for Korail API
            self.userDict[chat_id]["userInfo"]["korailId"] = format_phone(
                normalized_data
            )
            # 새 계정으로 로그인하는 중: 비밀번호 확인 전까지는 로그인한 계정이 없음
            self.userDict[chat_id]["userInfo"].pop("korailLogin", None)
            self.userDict[chat_id]["userInfo"]["ownerId"] = normalized_data
            self.userDict[chat_id]["userInfo"]["isAdmin"] = False
            self.userDict[chat_id]["lastAction"] = 3
            msg = Messages.Info.INPUT_PW
        await self.send_message(chat_id, msg)
        return None

    # 패스워드 입력 함수
    async def _input_pw(self, chat_id, data):
        self.userDict[chat_id]["userInfo"]["korailPw"] = data
        self.userDict[chat_id]["userInfo"].pop("korailLogin", None)
        username = self.userDict[chat_id]["userInfo"]["korailId"]
        password = self.userDict[chat_id]["userInfo"]["korailPw"]
        loginSuc, loginError = self._korail_login(username, password)
        if loginSuc:
            # 코레일이 확인한 계정만 /mytickets, 코레일 예약 취소에 씀
            self.userDict[chat_id]["userInfo"]["korailLogin"] = (username, password)
            owner_id = self.userDict[chat_id]["userInfo"].get("ownerId")
            if owner_id:
                # 웹에서 시작한 예약 결과도 이 채팅으로 받을 수 있도록 연결
                self.users.link_telegram(owner_id, chat_id)
            msg = Messages.Info.INPUT_DATE
            self.userDict[chat_id]["lastAction"] = 4
            await self.send_message(chat_id, msg, reply_markup=create_calendar())
        else:
            # 로그인 실패 시 비밀번호 재입력 또는 뒤로가기 선택지 제공
            msg = f"""로그인에 실패하였습니다.
사유 : {loginError}

로그인에 사용한 정보는 다음과 같습니다.
==============
아이디 : {username}
==============

비밀번호를 다시 입력하거나 "뒤로 돌아가기"를 선택해주세요.

5회 이상 로그인 실패할 경우, 홈페이지를 통해 비밀번호를 재설정하셔야합니다."""

            keyboard = [
                [InlineKeyboardButton("뒤로 돌아가기", callback_data="login_back")]
            ]
            reply_markup = InlineKeyboardMarkup(keyboard)
            await self.send_message(chat_id, msg, reply_markup=reply_markup)

        return None

    # 출발일 입력 함수 (직접 입력시)
    async def _input_date_str(self, chat_id, data):
        try:
            date = datetime.strptime(data, "%Y%m%d")
            await self._input_date(chat_id, date)
        except ValueError:
            msg = Messages.Error.INPUT_DATE_FAILURE
            await self.send_message(chat_id, msg, reply_markup=create_calendar())
            return None

    # 출발일 입력 함수 (캘린더 키보드 선택시)
    async def _input_date(self, chat_id, data: datetime):
        today = now_kst().date()
        if data.date() > today + timedelta(days=MAX_DAYS_AHEAD):
            msg = Messages.Error.INPUT_DATE_TOO_FAR
            await self.send_message(chat_id, msg, reply_markup=create_calendar())
        elif data.date() >= today:
            formatted_date = data.strftime("%Y년 %m월 %d일")
            self.userDict[chat_id]["trainInfo"]["depDate"] = data.strftime("%Y%m%d")
            self.userDict[chat_id]["lastAction"] = 5
            msg = (
                f"선택하신 날짜: {formatted_date}\n\n{Messages.Info.INPUT_SRC_STATION}"
            )
            await self.send_message(chat_id, msg)
        else:
            msg = Messages.Error.INPUT_DATE_FAILURE
            await self.send_message(chat_id, msg, reply_markup=create_calendar())
        return None

    async def _input_src_station(self, chat_id, data):
        await self._search_and_show_stations(chat_id, data, "station_src")
        return None

    async def _input_dst_station(self, chat_id, data):
        await self._search_and_show_stations(chat_id, data, "station_dst")
        return None

    async def _search_and_show_stations(self, chat_id, query, action, page=1):
        """역 이름 검색 후 인라인 키보드로 결과 표시"""
        result = await search_stations(query, page)
        stations = result["stations"]
        total = result["total"]

        if not stations:
            msg = Messages.Info.STATION_SEARCH_NO_RESULT.format(query=query)
            await self.send_message(chat_id, msg)
            return

        label = "출발역" if action == "station_src" else "도착역"
        msg = f"'{query}' 검색 결과 ({total}건)\n{label}을 선택해주세요."
        keyboard = create_station_keyboard(stations, action, query, page, total)
        await self.send_message(chat_id, msg, reply_markup=keyboard)

    async def _select_src_station(self, chat_id, station_name):
        """출발역 선택 완료 처리"""
        self.userDict[chat_id]["trainInfo"]["srcLocate"] = station_name
        self.userDict[chat_id]["lastAction"] = 6
        msg = f"선택하신 출발역: {station_name}\n\n{Messages.Info.INPUT_DST_STATION}"
        await self.send_message(chat_id, msg)

    async def _select_dst_station(self, chat_id, station_name):
        """도착역 선택 완료 처리"""
        train_info = self.userDict[chat_id]["trainInfo"]
        train_info["dstLocate"] = station_name
        # 구간이 정해지면 차편 선택을 처음부터 (다시 고른 경우 이전 구간의 차편이 남지 않게)
        train_info.update(
            {"trains": [], "trainType": "KTX", "includeNearby": False, "listId": None}
        )
        self.userDict[chat_id]["lastAction"] = 7
        await self._send_dep_time_options(
            chat_id, f"선택하신 도착역: {station_name}\n\n"
        )

    async def _send_dep_time_options(self, chat_id, prefix_msg=""):
        """차편 목록을 몇 시부터 볼지 선택"""
        now = now_kst()
        is_today = self.userDict[chat_id]["trainInfo"]["depDate"] == now.strftime(
            "%Y%m%d"
        )
        await self.send_message(
            chat_id,
            prefix_msg + Messages.Info.INPUT_DEP_TIME,
            reply_markup=create_time_keyboard(
                now.strftime("%H%M") if is_today else None
            ),
        )

    async def _input_dep_time(self, chat_id, data):
        state = self.userDict.get(chat_id, {})
        if state.get("lastAction") not in (7, 8):
            return None  # 이전 단계의 버튼 (예약 진행 중 등) - 무시
        if not is_valid_time(str(data)):
            await self.send_message(chat_id, Messages.Error.INPUT_DEP_TIME_FAILURE)
            return None
        state["lastAction"] = 8
        # 지나온 쪽의 시작 시각들 ("이전" 버튼용, 마지막이 지금 쪽)
        state["trainInfo"]["pages"] = [data]
        await self._show_trains(chat_id)
        return None

    async def _remind_train_list(self, chat_id, data):
        """차편 선택 중의 글자 입력: 시각이면 그 시각부터 다시 보여 줌"""
        if is_valid_time(str(data)):
            await self._input_dep_time(chat_id, data)
        else:
            await self.send_message(chat_id, Messages.Error.SELECT_TRAIN_BUTTON)

    async def _reselect_trains(self, chat_id):
        """확인 화면에서 차편 목록으로 돌아감 (고른 차편은 유지)"""
        state = self.userDict.get(chat_id, {})
        if state.get("lastAction") != 11:
            return None  # 이전 확인 화면의 버튼 (예약 진행 중 등) - 무시
        state["lastAction"] = 8
        await self._show_trains(chat_id)
        return None

    async def _show_trains(self, chat_id, message_id=None, notice=""):
        """지금 쪽의 차편을 조회해 보여 줌. message_id 가 있으면 그 메시지를 바꿈"""
        state = self.userDict[chat_id]
        train_info = state["trainInfo"]
        start = train_info["pages"][-1]
        list_id = next(self._list_ids)
        train_info["listId"] = list_id
        query = TrainQuery(
            datetime.strptime(train_info["depDate"], "%Y%m%d").date(),
            train_info["srcLocate"],
            train_info["dstLocate"],
            start,
            train_info["trainType"],
            train_info["includeNearby"],
        )
        try:
            result = await asyncio.to_thread(
                self.services.trains.search, state["userInfo"]["korailId"], query
            )
            listed, next_start = result.trains, result.next_start
            if not listed:
                notice = notice or "이 시각 이후에 출발하는 열차가 없습니다."
        except ServiceError as e:
            listed, next_start = [], None
            notice = e.message
        if train_info.get("listId") != list_id or state["lastAction"] != 8:
            return  # 조회하는 동안 다른 목록을 열었거나 대화가 바뀜
        train_info.update({"listed": listed, "nextStart": next_start})
        await self._render_trains(chat_id, message_id, notice)

    async def _render_trains(self, chat_id, message_id=None, notice=""):
        train_info = self.userDict[chat_id]["trainInfo"]
        selected = train_info["trains"]
        start = train_info["pages"][-1]
        lines = [
            f"{train_info['srcLocate']} → {train_info['dstLocate']}, "
            f"{format_dep_date(train_info['depDate'])} {start[:2]}:{start[2:]}부터",
            Messages.Info.SELECT_TRAINS,
        ]
        if selected:
            lines.append("고른 차편")
            lines += [f"{i}. {train_label(t)}" for i, t in enumerate(selected, 1)]
        if notice:
            lines.append(f"\n⚠️ {notice}")
        text = "\n".join(lines)
        markup = create_train_keyboard(train_info)
        if message_id is not None and await self._edit_message(
            chat_id, message_id, text, markup
        ):
            return
        await self.send_message(chat_id, text, reply_markup=markup)

    async def _edit_message(self, chat_id, message_id, text, reply_markup) -> bool:
        try:
            await self.app.bot.edit_message_text(
                text=text,
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=reply_markup,
            )
            return True
        except TelegramError as e:
            # 내용이 그대로면 바꿀 것이 없을 뿐이므로 새로 보내지 않음
            return "not modified" in str(e).lower()

    async def _handle_train_callback(self, chat_id, data, message_id=None):
        """차편 목록의 버튼 (trn;{목록 번호};{동작}[;{줄 번호}])"""
        _, list_id, action, *rest = data.split(";")
        state = self.userDict.get(chat_id, {})
        train_info = state.get("trainInfo", {})
        if state.get("lastAction") != 8 or str(train_info.get("listId")) != list_id:
            return None  # 이전 목록의 버튼 - 무시

        selected = train_info["trains"]
        if action == "pick":
            index = int(rest[0])
            if index >= len(train_info.get("listed", [])):
                return None  # 아직 조회 중인 목록
            train = TrainChoice(**train_info["listed"][index].model_dump())
            notice = ""
            if any(t.key == train.key for t in selected):
                train_info["trains"] = [t for t in selected if t.key != train.key]
            elif len(selected) >= MAX_TRAINS:
                notice = f"{MAX_TRAINS}편까지 고를 수 있습니다. 하나를 빼고 골라주세요."
            else:
                selected.append(train)
            await self._render_trains(chat_id, message_id, notice)
        elif action == "done":
            if selected:
                state["lastAction"] = 10
                await self._send_seat_type_options(chat_id)
        elif action == "time":
            state["lastAction"] = 7
            await self._send_dep_time_options(chat_id)
        else:
            notice = ""
            if action == "next" and train_info.get("nextStart"):
                train_info["pages"].append(train_info["nextStart"])
            elif action == "prev" and len(train_info["pages"]) > 1:
                train_info["pages"].pop()
            elif action == "type":
                train_info["trainType"] = (
                    "ALL" if train_info["trainType"] == "KTX" else "KTX"
                )
                if train_info["trainType"] == "KTX":
                    notice = self._drop_trains(
                        train_info, lambda t: t.train_type.startswith("KTX")
                    )
            elif action == "nearby":
                train_info["includeNearby"] = not train_info["includeNearby"]
                if not train_info["includeNearby"]:
                    route = (train_info["srcLocate"], train_info["dstLocate"])
                    notice = self._drop_trains(
                        train_info, lambda t: (t.dep_station, t.arr_station) == route
                    )
            # "refresh" 는 같은 조건으로 다시 조회
            await self._show_trains(chat_id, message_id, notice)
        return None

    @staticmethod
    def _drop_trains(train_info, keep) -> str:
        """목록 조건에 맞지 않게 된 차편을 선택에서 뺌. 안내 문구 반환"""
        kept = [t for t in train_info["trains"] if keep(t)]
        dropped = len(train_info["trains"]) - len(kept)
        train_info["trains"] = kept
        return (
            f"조건에 맞지 않는 차편 {dropped}편을 선택에서 뺐습니다." if dropped else ""
        )

    async def _send_seat_type_options(self, chat_id):
        """좌석 옵션 선택을 위해 인라인 키보드 전송"""
        keyboard = [
            [
                InlineKeyboardButton("일반실 우선 예약", callback_data="seat_type_1"),
                InlineKeyboardButton("일반실만 예약", callback_data="seat_type_2"),
            ],
            [
                InlineKeyboardButton("특실 우선 예약", callback_data="seat_type_3"),
                InlineKeyboardButton("특실만 예약", callback_data="seat_type_4"),
            ],
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        await self.send_message(
            chat_id=chat_id,
            text=Messages.Info.INPUT_SEAT_TYPE,
            reply_markup=reply_markup,
        )

    async def _input_seat_type(self, chat_id, data):
        special_options = {
            "seat_type_1": ("general", SEAT_TYPE_LABELS["general"]),
            "seat_type_2": ("general_only", SEAT_TYPE_LABELS["general_only"]),
            "seat_type_3": ("special", SEAT_TYPE_LABELS["special"]),
            "seat_type_4": ("special_only", SEAT_TYPE_LABELS["special_only"]),
        }

        if data in special_options:
            specialInfo, specialInfoShow = special_options[data]
            self.userDict[chat_id]["trainInfo"]["specialInfo"] = specialInfo
            self.userDict[chat_id]["trainInfo"]["specialInfoShow"] = specialInfoShow
            if specialInfo in WAITLIST_SEAT_TYPES:
                # 예약대기 사용 여부 선택 (13) 후 확인 (11)
                self.userDict[chat_id]["lastAction"] = 13
                await self._send_waitlist_options(chat_id)
            else:
                # 특실만 예약은 예약대기를 쓸 수 없음 (코레일 대기 여부가 일반실 기준)
                self._set_waitlist(chat_id, False)
                self.userDict[chat_id]["lastAction"] = 11
                await self._send_confirm_reserve(chat_id)
        else:
            # 잘못된 응답이면 키보드 다시 표시
            await self._send_seat_type_options(chat_id)

        return None

    async def _send_waitlist_options(self, chat_id):
        """예약대기 사용 여부 선택 (설명 포함)"""
        keyboard = [
            [
                InlineKeyboardButton("예약대기 사용", callback_data="waitlist_on"),
                InlineKeyboardButton("사용 안 함", callback_data="waitlist_off"),
            ],
        ]
        await self.send_message(
            chat_id=chat_id,
            text=Messages.Info.INPUT_WAITLIST,
            reply_markup=InlineKeyboardMarkup(keyboard),
        )

    def _set_waitlist(self, chat_id, enabled: bool):
        train_info = self.userDict[chat_id]["trainInfo"]
        train_info["allowWaitlist"] = enabled
        if enabled:
            train_info["waitlistShow"] = "사용 (모두 매진이면 일반실 예약대기 신청)"
        elif train_info.get("specialInfo") in WAITLIST_SEAT_TYPES:
            train_info["waitlistShow"] = "사용 안 함"
        else:
            train_info["waitlistShow"] = "사용 안 함 (특실만 예약)"

    async def _input_waitlist(self, chat_id, data):
        if self.userDict.get(chat_id, {}).get("lastAction") not in (13, 11):
            return None  # 이전 단계의 버튼 (예약 진행 중 등) - 무시
        if data == "waitlist_on" or is_affirmative(data):
            enabled = True
        elif data == "waitlist_off" or is_negative(data):
            enabled = False
        else:
            # 잘못된 응답이면 키보드 다시 표시
            await self._send_waitlist_options(chat_id)
            return None

        self._set_waitlist(chat_id, enabled)
        self.userDict[chat_id]["lastAction"] = 11
        await self._send_confirm_reserve(chat_id)
        return None

    async def _send_confirm_reserve(self, chat_id):
        train_info = self.userDict[chat_id]["trainInfo"]
        msg = Messages.Info.CONFIRM_DETAILS.format(
            depDate=train_info["depDate"],
            srcLocate=train_info["srcLocate"],
            dstLocate=train_info["dstLocate"],
            trains=self._selected_trains_text(train_info),
            specialInfoShow=train_info["specialInfoShow"],
            waitlistShow=train_info.get("waitlistShow", "사용 안 함"),
        )

        keyboard = [
            [
                InlineKeyboardButton("예", callback_data="confirm_yes"),
                InlineKeyboardButton("아니오", callback_data="confirm_no"),
            ],
            [
                InlineKeyboardButton(
                    "⬅️차편 다시 고르기", callback_data="reselect_trains"
                )
            ],
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        await self.send_message(
            chat_id=chat_id,
            text=msg,
            reply_markup=reply_markup,
        )

    @staticmethod
    def _selected_trains_text(train_info) -> str:
        return "\n".join(
            f"{i}. {train_label(t)}" for i, t in enumerate(train_info["trains"], 1)
        )

    def _chat_owner(self, chat_id) -> Owner | None:
        """이 채팅에서 로그인한 사용자 (재시작 후에는 DB의 텔레그램 연결 정보 사용)"""
        user_info = self.userDict.get(chat_id, {}).get("userInfo", {})
        owner_id = user_info.get("ownerId")
        if owner_id:
            return Owner(user_id=owner_id, is_admin=bool(user_info.get("isAdmin")))
        linked = self.users.owner_for_chat(chat_id)
        return Owner(user_id=linked) if linked else None

    def _active_reservations(self, chat_id):
        owner = self._chat_owner(chat_id)
        if owner and owner.is_admin:
            # 관리자는 본인(admin) 예약 + 이 채팅의 예약만 (전체는 /status, /cancelall)
            owner = Owner(user_id=ADMIN_USER_ID)
        return self.reservations.list(owner, chat_id=chat_id, active=True)

    async def _start_reserve(self, chat_id, data):
        try:
            if data == "confirm_yes":
                train_info = self.userDict[chat_id]["trainInfo"]
                user_info = self.userDict[chat_id]["userInfo"]
                owner = self._chat_owner(chat_id)
                if owner is None:
                    await self.send_message(
                        chat_id,
                        "로그인 정보가 없습니다. /start를 입력해 다시 시작해 주세요",
                    )
                    return

                request = ReservationRequest(
                    dep_date=train_info["depDate"],
                    src_station=train_info["srcLocate"],
                    dst_station=train_info["dstLocate"],
                    trains=train_info["trains"],
                    train_type=train_info["trainType"],
                    seat_type=train_info["specialInfo"],
                    allow_waitlist=train_info.get("allowWaitlist", False),
                    include_nearby=train_info.get("includeNearby", False),
                )
                reservation = await self.reservations.start(
                    owner,
                    request,
                    user_info["korailId"],
                    user_info["korailPw"],
                    origin="telegram",
                    chat_id=chat_id,
                )
                self.userDict[chat_id]["lastAction"] = 12
                logger.info(f"Started reservation {reservation.id} for chat {chat_id}")

                msg = Messages.Info.RESERVE_STARTED
                await self.send_message(chat_id, msg)
            elif data == "confirm_no":
                self._reset_user_state(chat_id)
                msg = Messages.Error.RESERVE_CANCELLED
                await self.send_message(chat_id, msg)
            else:
                msg = Messages.Error.INPUT_WRONG
                keyboard = [
                    [
                        InlineKeyboardButton("예", callback_data="confirm_yes"),
                        InlineKeyboardButton("아니오", callback_data="confirm_no"),
                    ]
                ]
                reply_markup = InlineKeyboardMarkup(keyboard)
                await self.send_message(chat_id, msg, reply_markup=reply_markup)
        except ValidationError as e:
            reason = e.errors()[0].get("msg", "").replace("Value error, ", "")
            await self.send_message(
                chat_id,
                f"입력값을 확인해주세요: {reason}\n/start를 입력해 다시 시작해 주세요",
            )
        except ServiceError as e:
            await self.send_message(chat_id, e.message)
        except Exception as e:
            await self.send_message(
                chat_id,
                "예약 시작 중 오류가 발생했습니다. /start를 입력해 다시 시작해 주세요",
            )
            logger.error(f"Error starting reservation, {chat_id}: {str(e)}")

    @staticmethod
    def _trains_summary(r) -> str:
        """1순위 차편과 나머지 편수 (시간 범위로 만든 이전 예약은 범위)"""
        if not r.trains:
            return (
                f"{r.dep_time[:2]}:{r.dep_time[2:]}~"
                f"{r.max_dep_time[:2]}:{r.max_dep_time[2:]}"
            )
        first = r.trains[0].dep_time
        rest = f" 외 {len(r.trains) - 1}편" if len(r.trains) > 1 else ""
        return f"{first[:2]}:{first[2:]}{rest}"

    async def _show_cancel_menu(self, chat_id):
        """Show list of ongoing reservations for user to cancel"""
        try:
            user_reservations = self._active_reservations(chat_id)

            if not user_reservations:
                await self.send_message(chat_id, "진행 중인 예약이 없습니다.")
                return False

            keyboard = []
            msg_lines = ["진행 중인 예약 목록:\n"]

            for idx, r in enumerate(user_reservations, 1):
                label = (
                    f"{idx}. {r.dep_date[4:6]}/{r.dep_date[6:]} "
                    f"{r.src_station}→{r.dst_station} "
                    f"{self._trains_summary(r)}"
                )
                msg_lines.append(label)
                keyboard.append(
                    [InlineKeyboardButton(label, callback_data=f"cancel_{r.id}")]
                )

            keyboard.append(
                [InlineKeyboardButton("🗑️ 모두 취소", callback_data="cancel_all")]
            )
            keyboard.append(
                [InlineKeyboardButton("⬅️ 뒤로가기", callback_data="cancel_back")]
            )

            reply_markup = InlineKeyboardMarkup(keyboard)
            msg = "\n".join(msg_lines)
            await self.send_message(chat_id, msg, reply_markup=reply_markup)
            return True

        except Exception as e:
            logger.error(f"Error showing cancel menu for {chat_id}: {e}")
            return False

    async def _cancel_reservation(self, chat_id, reservation_id=None):
        """Cancel specific reservation or all reservations for this chat

        Args:
            chat_id: User's chat ID
            reservation_id: Specific reservation to cancel. If None, cancel all.
        """
        try:
            owner = self._chat_owner(chat_id)
            if owner and owner.is_admin:
                owner = Owner(user_id=ADMIN_USER_ID)
            if reservation_id:
                await self.reservations.cancel(
                    reservation_id, owner=owner, chat_id=chat_id, source="telegram"
                )
                cancelled = 1
            else:
                cancelled = len(
                    await self.reservations.cancel_many(
                        owner=owner, chat_id=chat_id, source="telegram"
                    )
                )
                if cancelled == 0:
                    return False

            if chat_id in self.userDict and not self._active_reservations(chat_id):
                self._reset_user_state(chat_id)

            logger.info(f"Cancelled {cancelled} reservation(s) for chat_id: {chat_id}")
            return True

        except Exception as e:
            logger.error(f"Error cancelling reservation for {chat_id}: {e}")
            return False

    async def _already_doing(self, chat_id):
        train_info = self.userDict[chat_id]["trainInfo"]
        msg = Messages.Error.RESERVE_ALREADY_DOING.format(
            depDate=train_info["depDate"],
            srcLocate=train_info["srcLocate"],
            dstLocate=train_info["dstLocate"],
            trains=self._selected_trains_text(train_info),
            specialInfoShow=train_info["specialInfoShow"],
        )
        await self.send_message(chat_id, msg)

    async def cancel_func(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat_id = update.message.chat_id
        self.ensure_user_exists(chat_id)

        if not self._active_reservations(chat_id):
            msg = "진행중인 예약이 없습니다."
            await self.send_message(chat_id, msg)
            return None

        try:
            # Show cancel menu for user to choose
            await self._show_cancel_menu(chat_id)

        except Exception as e:
            print(f"예약 취소 메뉴 표시 중 오류 발생: {str(e)}")
            msg = "예약 취소 중 오류가 발생했습니다. 관리자에게 문의하세요."
            await self.send_message(chat_id, msg)

        return None

    async def subscribe_user(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat_id = update.message.chat_id
        self.ensure_user_exists(chat_id)
        if chat_id not in self.subscribes:
            self.subscribes.append(chat_id)
            data = "열차 이용정보 구독 설정이 완료되었습니다."
        else:
            data = "이미 구독했습니다."
        await self.send_message(chat_id, data)

    async def broadcast_message(self, data):
        """Send message to all subscribers"""
        for chat_id in self.subscribes:
            await self.send_message(chat_id, data)

    def _register_admin_chat(self, chat_id) -> None:
        health = getattr(self.services, "korail_health", None)
        if health is None:
            return
        try:
            health.add_alert_chat(chat_id)
        except Exception as e:
            logger.error(f"Failed to register the admin chat: {e}")

    async def alert_admins(self, text) -> int:
        """운영 알림을 관리자 대화(관리자 비밀번호로 로그인한 적이 있는 대화)에 보냄. 받은 대화 수 반환"""
        health = getattr(self.services, "korail_health", None)
        if health is None:
            return 0
        delivered = 0
        for chat_id in health.alert_chats():
            if await self.send_message(chat_id, text) is not None:
                delivered += 1
        return delivered

    async def get_status_info(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat_id = update.message.chat_id
        self.ensure_user_exists(chat_id)
        if not self._is_admin_chat(chat_id):
            # 일반 사용자는 본인 예약만 (다른 사용자의 전화번호를 보여주지 않음)
            mine = self._active_reservations(chat_id)
            await self.send_message(
                chat_id, f"진행 중인 내 예약은 {len(mine)}개입니다."
            )
            return
        active = self.reservations.list(
            Owner(user_id=ADMIN_USER_ID, is_admin=True), active=True, scope_all=True
        )
        usersKorailIds = sorted({format_phone(r.owner_id) for r in active})
        data = f"총 {len(active)}개의 예약이 실행중입니다. 이용중인 사용자 : {usersKorailIds}"
        await self.send_message(chat_id, data)

    async def cancel_all(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat_id = update.message.chat_id
        self.ensure_user_exists(chat_id)
        # 텔레그램·웹의 모든 사용자 예약을 취소하므로 관리자만
        if not await self._require_admin(chat_id):
            return
        admin = Owner(user_id=ADMIN_USER_ID, is_admin=True)
        active = self.reservations.list(admin, active=True, scope_all=True)
        usersKorailIds = sorted({format_phone(r.owner_id) for r in active})

        # 사용자에게는 deliver()에서 RESERVE_CANCELLED_BY_ADMIN 메시지가 전송됨
        cancelled = await self.reservations.cancel_many(
            owner=admin, scope_all=True, source="admin"
        )

        dataForManager = f"총 {len(cancelled)}/{len(active)}개의 진행중인 예약을 종료했습니다. 이용중이던 사용자 : {usersKorailIds}"
        await self.send_message(chat_id, dataForManager)

    async def get_all_users(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat_id = update.message.chat_id
        self.ensure_user_exists(chat_id)
        if not await self._require_admin(chat_id):
            return
        allUsers = [user["userInfo"]["korailId"] for user in dict.values(self.userDict)]
        data = f"총 {len(allUsers)}명의 유저가 있습니다 : {allUsers}"
        await self.send_message(chat_id, data)

    async def return_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat_id = update.message.chat_id
        self.ensure_user_exists(chat_id)
        msg = """
- 예약 시작 : /start
- 예약 상태 확인 : /status
- 예약 진행 취소 : /cancel
        """
        await self.send_message(chat_id, msg)

    # ------------------------------------------------------------------ 사용자 관리 (관리자)

    def _is_admin_chat(self, chat_id) -> bool:
        return bool(self.userDict.get(chat_id, {}).get("userInfo", {}).get("isAdmin"))

    async def _require_admin(self, chat_id) -> bool:
        if self._is_admin_chat(chat_id):
            return True
        await self.send_message(
            chat_id,
            "관리자만 사용할 수 있는 명령입니다. /start 후 관리자 비밀번호로 로그인해주세요.",
        )
        return False

    async def list_registered_users(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ):
        chat_id = update.message.chat_id
        self.ensure_user_exists(chat_id)
        if not await self._require_admin(chat_id):
            return
        users = self.users.list()
        lines = [f"등록된 사용자 {len(users)}명"]
        for u in users:
            state = "" if u.is_active else " (비활성)"
            linked = " 📱" if u.telegram_chat_id else ""
            lines.append(f"- {format_phone(u.id)} {u.name or ''}{state}{linked}")
        await self.send_message(chat_id, "\n".join(lines))

    async def add_registered_user(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ):
        """/adduser 010-1234-5678 [이름]"""
        chat_id = update.message.chat_id
        self.ensure_user_exists(chat_id)
        if not await self._require_admin(chat_id):
            return
        args = list(getattr(context, "args", None) or [])
        if not args:
            await self.send_message(chat_id, "사용법: /adduser 010-1234-5678 [이름]")
            return
        try:
            user = self.users.create(args[0], " ".join(args[1:]) or None)
            msg = f"{format_phone(user.id)} 사용자를 등록했습니다."
        except ServiceError as e:
            msg = e.message
        await self.send_message(chat_id, msg)

    async def delete_registered_user(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ):
        """/deluser 010-1234-5678"""
        chat_id = update.message.chat_id
        self.ensure_user_exists(chat_id)
        if not await self._require_admin(chat_id):
            return
        args = list(getattr(context, "args", None) or [])
        if not args:
            await self.send_message(chat_id, "사용법: /deluser 010-1234-5678")
            return
        try:
            self.users.delete(args[0])
            self.services.auth.revoke_user_sessions(normalize_phone(args[0]))
            msg = f"{format_phone(args[0])} 사용자를 삭제했습니다."
        except ServiceError as e:
            msg = e.message
        await self.send_message(chat_id, msg)

    # ------------------------------------------------------------------ 예약 후 관리

    async def _handle_korail_cancel_callback(self, chat_id, callback_data):
        """성공 메시지의 '코레일 예약 취소' 버튼 (kcancel_{예약 id})

        그 예약의 코레일 예약번호로 /mytickets 와 같은 확인·취소 흐름을 탄다.
        kcancel_yes_/kcancel_no 는 예전에 보낸 확인 메시지의 버튼
        """
        if callback_data == "kcancel_no":
            await self._handle_my_tickets_callback(chat_id, "kres_n")
            return
        if self._chat_korail_login(chat_id) is None:
            await self.send_message(chat_id, Messages.Info.KORAIL_NEEDS_LOGIN)
            return
        confirmed = callback_data.startswith("kcancel_yes_")
        reservation_id = callback_data.removeprefix(
            "kcancel_yes_" if confirmed else "kcancel_"
        )
        try:
            r = self.reservations.get(
                reservation_id, owner=self._chat_owner(chat_id), chat_id=chat_id
            )
        except ServiceError as e:
            await self.send_message(chat_id, e.message)
            return
        if r.korail_cancelled_at is not None:
            await self.send_message(chat_id, "이미 코레일에서 취소한 예약입니다.")
        elif r.status != ReservationStatus.SUCCESS or not r.korail_rsv_id:
            await self.send_message(
                chat_id, "코레일에서 취소할 수 있는 예약이 아닙니다."
            )
        elif confirmed:
            await self._cancel_my_ticket(chat_id, r.korail_rsv_id)
        else:
            await self._confirm_my_ticket_cancel(
                chat_id,
                r.korail_rsv_id,
                fallback=(f"{self._route(r)}\n{r.result_text or ''}", r.waitlisted),
            )

    @staticmethod
    def _route(r) -> str:
        return f"{r.dep_date[4:6]}/{r.dep_date[6:]} {r.src_station}→{r.dst_station}"

    @staticmethod
    def _kst_hhmm(value) -> str:
        """DB 시각(naive UTC)을 KST HH:MM 으로"""
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(KST).strftime("%H:%M")

    async def _deliver_management(self, event: ReservationEvent) -> None:
        """결제 기한 알림, 다른 채널(웹)에서 한 코레일 예약 취소 알림"""
        r = event.reservation
        reply_markup = None
        if event.kind == "payment_reminder" and r.pay_deadline:
            msg = Messages.Info.PAYMENT_REMINDER.format(
                deadline=format_deadline(r.pay_deadline),
                reserveInfo=self._result_html(r),
            )
            reply_markup = InlineKeyboardMarkup([[self._pay_button()]])
        elif event.kind == "korail_cancelled" and event.source != "telegram":
            msg = html.escape(f"{self._route(r)}\n{Messages.Info.KORAIL_CANCELLED}")
        else:
            return
        for chat_id in self._notification_targets(event):
            await self.send_message(
                chat_id, msg, reply_markup=reply_markup, parse_mode=ParseMode.HTML
            )

    # ------------------------------------------------------------------ 내 코레일 예약·승차권

    async def my_tickets(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """/mytickets: 코레일 계정에 지금 있는 결제 전 예약과 발권된 승차권"""
        chat_id = update.message.chat_id
        self.ensure_user_exists(chat_id)
        await self._show_my_tickets(chat_id)

    def _chat_korail_login(self, chat_id):
        """이 대화에서 코레일 로그인에 성공한 (아이디, 비밀번호). 없으면 None

        korailId/korailPw 는 로그인 확인 전에 입력값으로 채워지므로 쓰지 않음 (틀린 비밀번호로
        남의 계정 캐시를 보거나 남의 계정에 로그인 실패를 쌓지 않도록). 비밀번호는 메모리에만 있음
        """
        user_info = self.userDict.get(chat_id, {}).get("userInfo", {})
        return user_info.get("korailLogin")

    def korail_passwords(self, korail_id: str) -> list[str]:
        """이 코레일 계정으로 로그인에 성공한 대화들의 비밀번호 (결제 기한 알림 전 결제 여부 확인)"""
        key = account_key(korail_id)
        passwords = []
        for state in list(self.userDict.values()):
            login = state.get("userInfo", {}).get("korailLogin")
            if login and account_key(login[0]) == key and login[1] not in passwords:
                passwords.append(login[1])
        return passwords

    def forget_korail_password(self, korail_id: str, password: str) -> None:
        """코레일이 거절한 비밀번호로 확인된 대화 로그인을 지움 (/mytickets 등은 다시 /start)"""
        key = account_key(korail_id)
        for state in list(self.userDict.values()):
            user_info = state.get("userInfo", {})
            login = user_info.get("korailLogin")
            if login and account_key(login[0]) == key and login[1] == password:
                user_info.pop("korailLogin", None)

    async def _show_my_tickets(self, chat_id, refresh=False):
        login = self._chat_korail_login(chat_id)
        if login is None:
            await self.send_message(chat_id, Messages.Info.KORAIL_NEEDS_LOGIN)
            return
        korail_id, korail_pw = login
        account = self.services.korail_account
        data = None if refresh else account.cached(korail_id)
        if data is None:
            await self.send_message(chat_id, Messages.Info.MYTICKETS_LOADING)
            try:
                # 코레일 요청(블로킹)과 출구 순서 대기는 스레드에서
                data = await asyncio.to_thread(
                    account.overview, korail_id, korail_pw, refresh
                )
            except ServiceError as e:
                await self.send_message(chat_id, e.message)
                return
            except Exception as e:
                logger.error(f"/mytickets failed for chat {chat_id}: {e}")
                await self.send_message(
                    chat_id,
                    "코레일 예약·승차권을 불러오지 못했습니다. 잠시 후 다시 시도해주세요.",
                )
                return
        await self.send_message(
            chat_id,
            self._my_tickets_message(data),
            reply_markup=self._my_tickets_keyboard(data),
        )

    @staticmethod
    def _mark(index: int) -> str:
        """①②③ (20개 넘으면 21.)"""
        return chr(0x2460 + index) if index < 20 else f"{index + 1}."

    @staticmethod
    def _train_line(item) -> str:
        try:
            day = datetime.strptime(item.dep_date, "%Y%m%d")
            date = f"{day.month}/{day.day}({'월화수목금토일'[day.weekday()]})"
        except ValueError:
            date = item.dep_date
        return (
            f"{item.train_type} {item.train_no.lstrip('0') or item.train_no}  {date} "
            f"{item.dep_time[:2]}:{item.dep_time[2:]}→{item.arr_time[:2]}:{item.arr_time[2:]}"
        )

    def _my_tickets_message(self, data) -> str:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        lines = [
            "🎫 내 코레일 예약·승차권",
            f"{data.korail_id} · {self._kst_hhmm(data.fetched_at)} 조회",
            "",
            f"💳 결제 대기 {len(data.reservations)}건",
        ]
        for i, r in enumerate(data.reservations[:MYTICKETS_MAX_ITEMS]):
            lines.append(f"{self._mark(i)} {self._train_line(r)}")
            lines.append(
                f"    {r.dep_station}→{r.arr_station} · {r.price:,}원 · {r.seat_count}석"
            )
            source = "코레일봇 예약" if r.reservation_id else "직접 예약"
            if r.waiting:
                lines.append(f"    🕒 예약대기 (좌석 배정 대기 중) · {source}")
            elif r.pay_deadline:
                minutes = int((r.pay_deadline - now).total_seconds() // 60)
                left = f"{minutes}분 남음" if minutes >= 0 else "기한 지남"
                lines.append(
                    f"    ⏰ {self._kst_hhmm(r.pay_deadline)}까지 결제 ({left}) · {source}"
                )
            else:
                lines.append(f"    {source}")
        if not data.reservations:
            lines.append("결제를 기다리는 예약이 없습니다.")
        lines += self._more_items(data.reservations)
        lines += ["", f"✅ 발권 완료 {len(data.tickets)}건"]
        offset = min(len(data.reservations), MYTICKETS_MAX_ITEMS)
        for i, t in enumerate(data.tickets[:MYTICKETS_MAX_ITEMS]):
            lines.append(f"{self._mark(offset + i)} {self._train_line(t)}")
            lines.append(
                f"    {t.dep_station}→{t.arr_station} · {t.car_no}호차 {t.seats} · {t.price:,}원"
            )
        if not data.tickets:
            lines.append("발권한 승차권이 없습니다.")
        lines += self._more_items(data.tickets)
        lines += ["", Messages.Info.MYTICKETS_FOOTER]
        return "\n".join(lines)

    @staticmethod
    def _more_items(items) -> list[str]:
        hidden = len(items) - MYTICKETS_MAX_ITEMS
        return [Messages.Info.MYTICKETS_MORE.format(count=hidden)] if hidden > 0 else []

    def _my_tickets_keyboard(self, data):
        cancel_buttons, seen = [], set()
        for i, r in enumerate(data.reservations[:MYTICKETS_MAX_ITEMS]):
            # 환승 예약은 구간마다 항목이 있지만 예약번호는 하나 (취소도 한 번)
            if r.rsv_id in seen:
                continue
            seen.add(r.rsv_id)
            cancel_buttons.append(
                InlineKeyboardButton(
                    f"❌ {self._mark(i)} {'예약대기 취소' if r.waiting else '예약 취소'}",
                    callback_data=f"kres_c_{r.rsv_id}",
                )
            )
        rows = [cancel_buttons[i : i + 2] for i in range(0, len(cancel_buttons), 2)]
        if any(not r.waiting for r in data.reservations):
            rows.append([self._pay_button()])
        rows.append([InlineKeyboardButton("🔄 새로고침", callback_data="kres_r")])
        return InlineKeyboardMarkup(rows)

    async def _handle_my_tickets_callback(self, chat_id, callback_data):
        self.ensure_user_exists(chat_id)
        if callback_data == "kres_r":
            await self._show_my_tickets(chat_id, refresh=True)
        elif callback_data == "kres_l":
            await self._show_my_tickets(chat_id)
        elif callback_data == "kres_n":
            await self.send_message(chat_id, "코레일 예약 취소를 그만두었습니다.")
        elif callback_data.startswith("kres_c_"):
            await self._confirm_my_ticket_cancel(
                chat_id, callback_data.removeprefix("kres_c_")
            )
        elif callback_data.startswith("kres_y_"):
            await self._cancel_my_ticket(chat_id, callback_data.removeprefix("kres_y_"))

    def _cached_reservation(self, chat_id, rsv_id):
        login = self._chat_korail_login(chat_id)
        data = self.services.korail_account.cached(login[0]) if login else None
        return next(
            (r for r in (data.reservations if data else []) if r.rsv_id == rsv_id), None
        )

    async def _confirm_my_ticket_cancel(self, chat_id, rsv_id, fallback=None):
        """fallback: 최근 목록에 없을 때 보여 줄 (내용, 예약대기 여부)"""
        r = self._cached_reservation(chat_id, rsv_id)
        if r is None:
            detail, waiting = fallback or (f"예약번호 {rsv_id}", False)
        else:
            detail = (
                f"{self._train_line(r)}\n"
                f"{r.dep_station}→{r.arr_station} · {r.price:,}원 · {r.seat_count}석"
            )
            waiting = r.waiting
        question = (
            "코레일에서 이 예약대기를 취소할까요?"
            if waiting
            else "코레일에서 이 예약을 취소할까요?"
        )
        keyboard = [
            [
                InlineKeyboardButton(
                    "예, 취소합니다", callback_data=f"kres_y_{rsv_id}"
                ),
                InlineKeyboardButton("아니오", callback_data="kres_n"),
            ]
        ]
        await self.send_message(
            chat_id,
            f"{question}\n\n{detail}\n\n취소한 좌석은 되돌릴 수 없습니다.",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )

    async def _cancel_my_ticket(self, chat_id, rsv_id):
        login = self._chat_korail_login(chat_id)
        if login is None:
            await self.send_message(chat_id, Messages.Info.KORAIL_NEEDS_LOGIN)
            return
        r = self._cached_reservation(chat_id, rsv_id)
        try:
            await self.reservations.cancel_korail_rsv(
                login[0], login[1], rsv_id, source="telegram"
            )
        except ServiceError as e:
            await self.send_message(chat_id, e.message)
            return
        except Exception as e:
            logger.error(f"Korail cancel failed for {rsv_id}: {e}")
            await self.send_message(
                chat_id,
                "코레일 예약 취소 중 오류가 발생했습니다. 잠시 후 다시 시도해주세요.",
            )
            return
        detail = f"\n{self._train_line(r)} {r.dep_station}→{r.arr_station}" if r else ""
        await self.send_message(
            chat_id,
            f"✅ {Messages.Info.KORAIL_CANCELLED}{detail}",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("📋 목록 보기", callback_data="kres_l")]]
            ),
        )

    # ------------------------------------------------------------------ 알림 채널

    def _notification_targets(self, event: ReservationEvent) -> set:
        targets = set()
        if event.chat_id:
            targets.add(event.chat_id)
        linked = self.users.telegram_target(event.reservation.owner_id)
        if linked:
            targets.add(linked)
        return targets

    @staticmethod
    def _pay_button() -> InlineKeyboardButton:
        return InlineKeyboardButton(
            "💳 코레일에서 결제하기", url=Messages.Info.KORAIL_PAYMENT_URL
        )

    @staticmethod
    def _result_html(r) -> str:
        """예약한 열차 정보 (HTML). 결과 문구를 못 읽으면 고른 구간과 원문 그대로"""
        info = parse_result_text(r.result_text)
        if info is None:
            return html.escape(
                f"{TelegramBot._route(r)}\n{r.result_text or ''}".strip()
            )
        return (
            f"🚄 <b>{html.escape(info.train)}</b> · {format_dep_date(r.dep_date)}\n"
            f"<b>{html.escape(info.route)}</b>\n"
            f"{info.fare} · {info.seats}"
        )

    @staticmethod
    def _notification_message(event: ReservationEvent) -> str | None:
        """예약 종료 알림 (HTML 서식)"""
        r = event.reservation
        status = r.status
        if status == ReservationStatus.SUCCESS:
            info = TelegramBot._result_html(r)
            if r.include_nearby:
                info += f"\n{Messages.Info.NEARBY_NOTE}"
            if r.waitlisted:
                msg = Messages.Info.WAITLIST_SUCCESS.format(reserveInfo=info)
            else:
                msg = Messages.Info.RESERVE_SUCCESS.format(
                    reserveInfo=info,
                    deadline=(
                        f"{format_deadline(r.pay_deadline)}까지"
                        if r.pay_deadline
                        else "20분 안에"
                    ),
                )
            # 구간·날짜는 열차 정보에 있으므로 어디서 시작한 예약인지만 덧붙임
            return f"[웹 예약]\n{msg}" if r.origin == "web" else msg
        elif status == ReservationStatus.FAILED:
            msg = Messages.Error.RESERVE_FAILED
        elif status == ReservationStatus.ERROR:
            msg = Messages.Error.RESERVE_WRONG
            if r.error:
                msg += f"\n(사유: {r.error})"
        elif status == ReservationStatus.CANCELLED:
            if event.source == "admin":
                msg = Messages.Error.RESERVE_CANCELLED_BY_ADMIN
            else:
                msg = Messages.Info.RESERVE_FINISHED
        else:
            return None

        if r.origin == "web" or status == ReservationStatus.CANCELLED:
            route = (
                f"[{'웹' if r.origin == 'web' else '텔레그램'} 예약] "
                f"{r.dep_date[4:6]}/{r.dep_date[6:]} {r.src_station}→{r.dst_station}"
            )
            msg = f"{route}\n{msg}"
        return html.escape(msg)

    async def deliver(self, event: ReservationEvent) -> None:
        """예약이 종료되면 텔레그램으로 결과 전송 (Notifier 채널)"""
        if event.kind != "status":
            await self._deliver_management(event)
            return
        if not event.is_terminal_change:
            return
        # 텔레그램에서 직접 취소한 경우 이미 응답했으므로 생략
        if (
            event.reservation.status == ReservationStatus.CANCELLED
            and event.source == "telegram"
        ):
            return
        msg = self._notification_message(event)
        if not msg:
            return
        r = event.reservation
        rows = []
        if r.status == ReservationStatus.SUCCESS and not r.waitlisted:
            rows.append([self._pay_button()])
        if r.korail_cancellable:
            rows.append(
                [
                    InlineKeyboardButton(
                        "코레일 예약 취소", callback_data=f"kcancel_{r.id}"
                    )
                ]
            )
        reply_markup = InlineKeyboardMarkup(rows) if rows else None
        for chat_id in self._notification_targets(event):
            await self.send_message(
                chat_id, msg, reply_markup=reply_markup, parse_mode=ParseMode.HTML
            )
            state = self.userDict.get(chat_id)
            if (
                state
                and state.get("lastAction") == 12
                and not self._active_reservations(chat_id)
            ):
                self._reset_user_state(chat_id)
