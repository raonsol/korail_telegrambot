"""
Unit tests for Korail API client (korail_client.py)
"""

import pytest
from unittest.mock import Mock, patch
from datetime import datetime
from pykorail import (
    TrainType,
    ReserveOption,
    SoldOutError,
    NoResultsError,
    LoginFailedError,
    NeedToLoginError,
    PasswordChangeRequiredError,
    StationNotFoundError,
    PastDepartureError,
    HttpStatusError,
    AccessRestrictedError,
)
from tests.trains import choice, found


class TestReserveHandler:
    """Test ReserveHandler class"""

    @pytest.fixture
    def reserve_handler(self):
        """Create a ReserveHandler instance for testing"""
        from telegramBot.korail_client import ReserveHandler

        return ReserveHandler()

    def test_login_success(self, reserve_handler, mock_korail_client):
        """Test successful login"""
        with patch("telegramBot.korail_client.Korail", return_value=mock_korail_client):
            result = reserve_handler.login("test_user", "test_password")

            assert result is True
            assert reserve_handler.korail_client is not None
            assert reserve_handler.username == "test_user"
            assert reserve_handler.password == "test_password"
            mock_korail_client.login.assert_called_once_with(
                "test_user", "test_password"
            )

    def test_login_failure(self, reserve_handler):
        """Test failed login (pykorail raises LoginFailedError)"""
        mock_client = Mock()
        mock_client.login = Mock(side_effect=LoginFailedError("비밀번호 오류"))

        with patch("telegramBot.korail_client.Korail", return_value=mock_client):
            result = reserve_handler.login("test_user", "wrong_password")

            assert result is False
            assert reserve_handler.korail_client is None
            mock_client.close.assert_called_once()

    def test_login_failure_reason_uses_korail_message(self, reserve_handler):
        """A pykorail/Korail message is kept as the failure reason, without '(None)'"""
        msg = "휴대폰 번호로 로그인하려면 하이픈을 넣어야 합니다: '01012345678' 대신 '010-1234-5678'"
        mock_client = Mock()
        mock_client.login = Mock(side_effect=LoginFailedError(msg))

        with patch("telegramBot.korail_client.Korail", return_value=mock_client):
            assert reserve_handler.login("01012345678", "pw") is False

        assert reserve_handler.loginError == msg
        assert "(None)" not in reserve_handler.loginError

    def test_login_failure_reason_without_server_reason(self, reserve_handler):
        """pykorail's fallback text (no server reason/code) is not shown as a password error"""
        mock_client = Mock()
        mock_client.login = Mock(
            side_effect=LoginFailedError(
                "아이디 또는 비밀번호가 올바르지 않습니다", None
            )
        )

        with patch("telegramBot.korail_client.Korail", return_value=mock_client):
            assert reserve_handler.login("me@example.com", "pw") is False

        assert "사유 없이 로그인을 거부" in reserve_handler.loginError

    def test_login_failure_reason_with_server_code(self, reserve_handler):
        """A real server rejection (with code) keeps the server message"""
        mock_client = Mock()
        mock_client.login = Mock(
            side_effect=LoginFailedError(
                "로그인 정보를 다시 확인해 주세요.", "WRR000101"
            )
        )

        with patch("telegramBot.korail_client.Korail", return_value=mock_client):
            assert reserve_handler.login("me@example.com", "pw") is False

        assert reserve_handler.loginError == "로그인 정보를 다시 확인해 주세요."

    def test_login_failure_for_password_change_notice(self, reserve_handler):
        """A password change notice is not a wrong password and is flagged separately"""
        from telegramBot.korail_client import PASSWORD_CHANGE_MESSAGE

        mock_client = Mock()
        mock_client.login = Mock(
            side_effect=PasswordChangeRequiredError(
                "비밀번호를 변경해주세요", "WRC000420"
            )
        )

        with patch("telegramBot.korail_client.Korail", return_value=mock_client):
            assert reserve_handler.login("010-1234-5678", "pw") is False

        assert reserve_handler.loginPasswordChange is True
        assert reserve_handler.loginBlocked is False
        assert reserve_handler.loginError == PASSWORD_CHANGE_MESSAGE
        mock_client.close.assert_called_once()

        # 다음 로그인이 다른 이유로 실패하면 플래그가 풀림
        mock_client.login = Mock(side_effect=LoginFailedError("x", "WRR000101"))
        with patch("telegramBot.korail_client.Korail", return_value=mock_client):
            assert reserve_handler.login("010-1234-5678", "pw") is False
        assert reserve_handler.loginPasswordChange is False

    def test_login_failure_reason_for_http_rejection(self, reserve_handler):
        """A non-block HTTP rejection (e.g. 502) is not shown as a password/network error"""
        mock_client = Mock()
        mock_client.login = Mock(side_effect=HttpStatusError(502, "Bad Gateway"))

        with patch("telegramBot.korail_client.Korail", return_value=mock_client):
            assert reserve_handler.login("test_user", "test_password") is False

        assert (
            reserve_handler.loginError
            == "코레일 서버가 요청을 거절했습니다: Bad Gateway"
        )
        assert reserve_handler.loginBlocked is False
        mock_client.close.assert_called_once()

    def test_login_failure_reason_for_network_error(self, reserve_handler):
        """Non-Korail errors get a generic reason instead of raw exception text"""
        mock_client = Mock()
        mock_client.login = Mock(side_effect=ConnectionError("proxy refused"))

        with patch("telegramBot.korail_client.Korail", return_value=mock_client):
            assert reserve_handler.login("test_user", "test_password") is False

        assert "코레일 서버에 연결하지 못했습니다" in reserve_handler.loginError

    def test_login_success_clears_failure_reason(
        self, reserve_handler, mock_korail_client
    ):
        """A successful login clears the previous failure reason"""
        reserve_handler.loginError = "이전 실패"

        with patch("telegramBot.korail_client.Korail", return_value=mock_korail_client):
            assert reserve_handler.login("test_user", "test_password") is True

        assert reserve_handler.loginError == ""

    def test_relogin_failure_keeps_previous_client(self, reserve_handler):
        """A failed re-login keeps the existing session instead of dropping it"""
        previous_client = Mock()
        reserve_handler.korail_client = previous_client
        failing_client = Mock()
        failing_client.login = Mock(side_effect=LoginFailedError())

        with patch("telegramBot.korail_client.Korail", return_value=failing_client):
            assert reserve_handler.login("test_user", "test_password") is False

        assert reserve_handler.korail_client is previous_client
        previous_client.close.assert_not_called()

    def test_relogin_success_replaces_previous_client(
        self, reserve_handler, mock_korail_client
    ):
        """A successful re-login closes and replaces the previous session"""
        previous_client = Mock()
        reserve_handler.korail_client = previous_client

        with patch("telegramBot.korail_client.Korail", return_value=mock_korail_client):
            assert reserve_handler.login("test_user", "test_password") is True

        previous_client.close.assert_called_once()
        assert reserve_handler.korail_client is mock_korail_client

    def test_close(self, reserve_handler, mock_korail_client):
        """Test close releases the Korail client"""
        reserve_handler.korail_client = mock_korail_client

        reserve_handler.close()

        mock_korail_client.close.assert_called_once()
        assert reserve_handler.korail_client is None

    def test_reserve_single_attempt_success(
        self, reserve_handler, mock_korail_client, sample_train_data
    ):
        """Test reserve_single_attempt with successful reservation"""
        mock_reservation = Mock()
        mock_korail_client.trains.search = Mock(return_value=[found(seat=True)])
        mock_korail_client.reservations.create = Mock(return_value=mock_reservation)
        reserve_handler.korail_client = mock_korail_client

        result = reserve_handler.reserve_single_attempt(
            depDate="20991231",
            srcLocate="서울",
            dstLocate="부산",
            trainType=TrainType.KTX,
            special=ReserveOption.GENERAL_FIRST,
            trains=[choice()],
        )

        assert result["success"] is True
        assert result["result"] == mock_reservation
        assert result["error"] is None

    def test_reserve_single_attempt_no_trains(
        self, reserve_handler, mock_korail_client
    ):
        """Test reserve_single_attempt with no available trains"""
        mock_korail_client.trains.search = Mock(return_value=[])
        reserve_handler.korail_client = mock_korail_client

        result = reserve_handler.reserve_single_attempt(
            depDate="20991231",
            srcLocate="서울",
            dstLocate="부산",
            trainType=TrainType.KTX,
            special=ReserveOption.GENERAL_FIRST,
            trains=[choice()],
        )

        assert result["success"] is False
        assert result["result"] is None
        assert result["error"] == "No trains available"

    def test_reserve_single_attempt_all_sold_out(
        self, reserve_handler, mock_korail_client, sample_train_data
    ):
        """Test reserve_single_attempt when all trains are sold out"""
        mock_korail_client.trains.search = Mock(return_value=[found(seat=True)])
        mock_korail_client.reservations.create = Mock(side_effect=SoldOutError())
        reserve_handler.korail_client = mock_korail_client

        result = reserve_handler.reserve_single_attempt(
            depDate="20991231",
            srcLocate="서울",
            dstLocate="부산",
            trainType=TrainType.KTX,
            special=ReserveOption.GENERAL_FIRST,
            trains=[choice()],
        )

        assert result["success"] is False
        assert result["result"] is None
        assert result["error"] == "All trains sold out"

    @pytest.mark.parametrize(
        "error",
        [
            StationNotFoundError(["광주열분"], ["광주", "광주송정"]),
        ],
    )
    def test_reserve_single_attempt_fatal_error(
        self, reserve_handler, mock_korail_client, error
    ):
        """Errors that retrying cannot fix are flagged as fatal"""
        mock_korail_client.trains.search = Mock(side_effect=error)
        reserve_handler.korail_client = mock_korail_client

        result = reserve_handler.reserve_single_attempt(
            depDate="20991231",
            srcLocate="광주열분",
            dstLocate="부산",
            trainType=TrainType.KTX,
            special=ReserveOption.GENERAL_FIRST,
            trains=[choice()],
        )

        assert result["success"] is False
        assert result["fatal"] is True
        assert result["error"] == str(error)

    def test_reserve_single_attempt_app_outdated_is_fatal(
        self, reserve_handler, mock_korail_client
    ):
        """코레일 앱 버전·보안 정책 변경(-8204)은 재시도해도 같으므로 바로 중단"""
        from pykorail import KorailError

        from telegramBot.korail_client import APP_OUTDATED_MESSAGE

        mock_korail_client.trains.search = Mock(
            side_effect=KorailError("최신 버전으로 업데이트해 주세요.", "-8204")
        )
        reserve_handler.korail_client = mock_korail_client

        result = reserve_handler.reserve_single_attempt(
            depDate="20991231", srcLocate="서울", dstLocate="부산", trains=[choice()]
        )

        assert result["fatal"] is True
        assert result["error"] == APP_OUTDATED_MESSAGE

    def test_other_korail_error_is_not_fatal(self, reserve_handler, mock_korail_client):
        from pykorail import KorailError

        mock_korail_client.trains.search = Mock(
            side_effect=KorailError("일시적인 오류입니다.", "-9999")
        )
        reserve_handler.korail_client = mock_korail_client

        result = reserve_handler.reserve_single_attempt(
            depDate="20991231", srcLocate="서울", dstLocate="부산", trains=[choice()]
        )

        assert "fatal" not in result
        assert result["error"] == "일시적인 오류입니다. (-9999)"

    def test_login_app_outdated_reason(self, reserve_handler):
        from pykorail import KorailError

        from telegramBot.korail_client import APP_OUTDATED_MESSAGE

        mock_client = Mock()
        mock_client.login = Mock(
            side_effect=KorailError("최신 버전으로 업데이트해 주세요.", "-8204")
        )
        with patch("telegramBot.korail_client.Korail", return_value=mock_client):
            assert reserve_handler.login("010-1234-5678", "pw") is False
        assert reserve_handler.loginError == APP_OUTDATED_MESSAGE
        assert reserve_handler.loginBlocked is False


BLOCK_MESSAGE = "매크로 등 미허가 도구 사용 시 이용이 제한될 수 있습니다."


def _block(status=403):
    return AccessRestrictedError(status, BLOCK_MESSAGE, "-2000")


class TestKorailBlockLogging:
    """Korail server block responses (code -2000) are written to the server log"""

    def test_proxy_applies_only_to_korail_session(self):
        """The proxy reaches the curl_cffi session pykorail actually sends with
        (pykorail 0.4.0+ wraps it in IdempotentSession). Re-check this when upgrading pykorail.
        """
        from curl_cffi import Session
        from telegramBot.korail_client import create_korail_client

        client = create_korail_client("socks5h://user:pw@100.64.0.2:1080")
        try:
            sent_with = client._api._session._session
            assert isinstance(sent_with, Session)
            assert sent_with.proxies == {
                "http": "socks5h://user:pw@100.64.0.2:1080",
                "https": "socks5h://user:pw@100.64.0.2:1080",
            }
        finally:
            client.close()

        direct = create_korail_client()
        try:
            assert not direct._api._session._session.proxies
        finally:
            direct.close()

    def test_vendored_pykorail_is_patched_for_app_7_1_5(self):
        """The vendored wheel is our local patch (0.6.1+korail715): app version 7.1.5 and a
        declaration token whose envelope ends at ``iid``. Since about 2026-12-22 Korail answers
        403 / code -2000 to tokens that still carry mf/bd/sl/sb/kl/ec (checked against the
        real server on 2026-12-26). Re-check this when repacking the wheel."""
        import pykorail
        from pykorail import constants
        from pykorail.auth.dynapath import DeclarationDynaPathEngine

        assert pykorail.__version__ == "0.6.1+korail715"
        assert constants.APP_DISPLAY_VERSION == "7.1.5"
        assert constants.DYNAPATH_SDK_VERSION == "2.0.3"

        envelope = DeclarationDynaPathEngine()._plaintext(
            1, 1766745600000, b"0123456789abcdef"
        )
        fields = [part.split("=")[0] for part in envelope.decode("latin1").split("&")]
        assert fields == ["!v", "es", "ts", "st", "sv", "ai", "os", "dm", "iid"]
        assert b"&sv=2.0.3&ai=korailplus&" in envelope

    def test_pykorail_model_fields_we_read(self):
        """Contract with the pinned pykorail: attribute names read from its models
        (0.6 renamed rsv_id -> pnr_no and seat_no_count -> seat_count; the old names
        warn and go away in the next release). Re-check this when upgrading pykorail."""
        import dataclasses
        from pykorail import Reservation, Ticket, Train

        def names(model):
            return {f.name for f in dataclasses.fields(model)}

        assert {
            "pnr_no",
            "seat_count",
            "buy_limit_date",
            "buy_limit_time",
            "price",
            "train",
        } <= names(Reservation)
        assert isinstance(Reservation.is_waiting, property)
        assert {
            "pnr_no",
            "seat_count",
            "seat_no",
            "seat_no_end",
            "car_no",
            "price",
            "train",
        } <= names(Ticket)
        assert {
            "train_no",
            "train_type_name",
            "dep_date",
            "dep_time",
            "arr_time",
            "dep_name",
            "arr_name",
            "dep_code",
            "arr_code",
        } <= names(Train)

    def test_proxy_fails_loudly_if_pykorail_session_changes(self):
        """If pykorail's session layout changes, refuse instead of silently going direct"""
        from telegramBot.korail_client import create_korail_client

        client = Mock()
        client._api._session._session = object()
        with patch("telegramBot.korail_client.Korail", return_value=client):
            with pytest.raises(RuntimeError):
                create_korail_client("socks5h://h:1080")

    def test_handler_uses_its_egress(self):
        from telegramBot.korail_client import ReserveHandler

        handler = ReserveHandler("socks5h://h:1080", "home1")
        with patch("telegramBot.korail_client.create_korail_client") as create:
            handler.login("010-1234-5678", "pw")
        create.assert_called_once_with("socks5h://h:1080", device=None)

    def test_blocked_login(self, caplog):
        import logging
        from telegramBot.korail_client import BLOCKED_LOGIN_MESSAGE, ReserveHandler

        handler = ReserveHandler(egress_id="home1")
        client = Mock()
        client.login.side_effect = _block()
        with patch(
            "telegramBot.korail_client.create_korail_client", return_value=client
        ):
            with caplog.at_level(logging.ERROR, logger="telegramBot.korail_client"):
                assert handler.login("010-1234-5678", "pw") is False
        assert handler.loginBlocked is True
        assert handler.loginError == BLOCKED_LOGIN_MESSAGE
        client.close.assert_called_once()
        log = caplog.text
        assert "코레일 서버 차단 응답" in log
        assert "status=403" in log
        assert "code=-2000" in log
        assert "단계=로그인" in log
        assert "출구=home1" in log
        assert BLOCK_MESSAGE in log

        # 비밀번호 오류는 차단이 아님
        caplog.clear()
        client.login.side_effect = LoginFailedError("x", "WRR000101")
        with patch(
            "telegramBot.korail_client.create_korail_client", return_value=client
        ):
            with caplog.at_level(logging.ERROR, logger="telegramBot.korail_client"):
                assert handler.login("010-1234-5678", "pw") is False
        assert handler.loginBlocked is False
        assert "코레일 서버 차단 응답" not in caplog.text

    @pytest.mark.parametrize("stage", ["조회", "예약"])
    def test_blocked_attempt(self, stage, caplog):
        import logging
        from telegramBot.korail_client import ReserveHandler

        handler = ReserveHandler()
        handler.korail_client = Mock()
        train = found(seat=True)
        if stage == "조회":
            handler.korail_client.trains.search.side_effect = _block()
        else:
            handler.korail_client.trains.search.return_value = [train]
            handler.korail_client.reservations.create.side_effect = _block()
        with caplog.at_level(logging.ERROR, logger="telegramBot.korail_client"):
            result = handler.reserve_single_attempt(
                "20990101", "서울", "부산", [choice()]
            )
        assert result["success"] is False
        assert result["blocked"] is True
        assert f"단계={stage}" in caplog.text
        assert "출구=direct" in caplog.text

    def test_logged_out_attempt_needs_login(self):
        """P058 is flagged by type: its server text may not mention login"""
        from telegramBot.korail_client import ReserveHandler

        handler = ReserveHandler()
        handler.korail_client = Mock()
        handler.korail_client.trains.search.side_effect = NeedToLoginError(
            "로그아웃되었습니다", "P058"
        )
        result = handler.reserve_single_attempt("20990101", "서울", "부산", [choice()])
        assert result["success"] is False
        assert result["needs_login"] is True
        assert "P058" in result["error"]

    def test_other_http_rejection_is_not_a_block(self, caplog):
        """A non-block HTTP error (e.g. 502) is retried as a normal failure, not logged as a block"""
        import logging
        from telegramBot.korail_client import ReserveHandler

        handler = ReserveHandler()
        handler.korail_client = Mock()
        handler.korail_client.trains.search.side_effect = HttpStatusError(502, "x")
        with caplog.at_level(logging.ERROR, logger="telegramBot.korail_client"):
            result = handler.reserve_single_attempt(
                "20990101", "서울", "부산", [choice()]
            )
        assert result["success"] is False
        assert "blocked" not in result
        assert "코레일 서버 차단 응답" not in caplog.text

    @pytest.mark.parametrize("status", [403, 200])
    def test_pykorail_raises_access_restricted_for_block_body(self, status):
        """Contract with the pinned pykorail: a -2000 body raises AccessRestrictedError
        whatever the HTTP status, and normal Korail failures do not.
        Re-check this when upgrading pykorail - block detection relies on it."""
        import json
        from pykorail import Korail

        client = Korail()
        try:
            block = {"code": -2000, "id": "trace", "message": BLOCK_MESSAGE}
            with pytest.raises(AccessRestrictedError) as exc:
                client._api._parse(
                    Mock(status_code=status, text=json.dumps(block, ensure_ascii=False))
                )
            assert exc.value.status_code == status
            assert exc.value.code == "-2000"

            payload = {"strResult": "FAIL", "h_msg_cd": "WRR000101", "h_msg_txt": "x"}
            response = Mock(status_code=status, text=json.dumps(payload))
            assert client._api._parse(response) == payload
        finally:
            client.close()


class TestChosenTrains:
    """고른 차편(우선순위 순)만 예약. 코레일은 조회 한 번에 한 쪽(보통 10편)만 줌"""

    @staticmethod
    def _handler(pages, create=None):
        from telegramBot.korail_client import ReserveHandler

        handler = ReserveHandler()
        handler.korail_client = Mock()
        handler.korail_client.trains.search = Mock(side_effect=pages)
        handler.korail_client.reservations.create = Mock(
            side_effect=create or (lambda train, option: f"reserved {train.train_no}")
        )
        return handler

    @staticmethod
    def _attempt(handler, trains, **kwargs):
        return handler.reserve_single_attempt(
            "20991231", "서울", "부산", trains, **kwargs
        )

    @staticmethod
    def _searched(handler):
        return [
            c.kwargs["depart_after"].strftime("%H%M")
            for c in handler.korail_client.trains.search.call_args_list
        ]

    def test_never_reserves_a_train_that_was_not_chosen(self):
        handler = self._handler([[found(no="1", seat=True), found("0910", no="2")]])

        result = self._attempt(handler, [choice("0910", no="2")])

        assert result["error"] == "All trains sold out"
        handler.korail_client.reservations.create.assert_not_called()

    def test_first_choice_wins_over_an_earlier_train(self):
        page = [found(no="1", seat=True), found("1000", no="2", seat=True)]
        handler = self._handler([page])

        result = self._attempt(handler, [choice("1000", no="2"), choice(no="1")])

        assert result["result"] == "reserved 2"
        # 가까운 차편은 가장 이른 시각부터 한 번만 조회
        assert self._searched(handler) == ["0900"]

    def test_checks_a_later_first_choice_before_reserving_the_second(self):
        pages = [
            [found(no="1", seat=True), found("1000", no="9")],
            [found("1800", no="2", seat=True)],
        ]
        handler = self._handler(pages)

        result = self._attempt(handler, [choice("1800", no="2"), choice(no="1")])

        assert result["result"] == "reserved 2"
        assert self._searched(handler) == ["0900", "1800"]

    def test_reserves_first_choice_without_searching_the_rest(self):
        handler = self._handler([[found(no="1", seat=True), found("1000", no="9")]])

        result = self._attempt(handler, [choice(no="1"), choice("1800", no="2")])

        assert result["result"] == "reserved 1"
        assert self._searched(handler) == ["0900"]

    def test_falls_back_when_first_choice_sells_out(self):
        page = [found(no="1", seat=True), found("1000", no="2", seat=True)]
        handler = self._handler([page], create=[SoldOutError(), "second"])

        result = self._attempt(handler, [choice(no="1"), choice("1000", no="2")])

        assert result["result"] == "second"

    def test_seat_on_a_lower_choice_beats_waitlist(self):
        page = [found(no="1", waitlist=True), found("1000", no="2", seat=True)]
        handler = self._handler([page])

        result = self._attempt(
            handler, [choice(no="1"), choice("1000", no="2")], allowWaitlist=True
        )

        assert result["result"] == "reserved 2"

    def test_waitlist_follows_priority(self):
        page = [found(no="1", waitlist=True), found("1000", no="2", waitlist=True)]
        handler = self._handler([page])

        self._attempt(
            handler, [choice("1000", no="2"), choice(no="1")], allowWaitlist=True
        )

        created = handler.korail_client.reservations.create.call_args
        assert created.args[0] is page[1]
        assert created.kwargs["option"] == ReserveOption.GENERAL_ONLY

    def test_missing_train_does_not_block_the_others(self):
        handler = self._handler(
            [[found("0930", no="9")], [found("1000", no="2", seat=True)]]
        )

        result = self._attempt(handler, [choice(no="1"), choice("1000", no="2")])

        assert result["result"] == "reserved 2"

    def test_no_trains_after_this_time(self):
        handler = self._handler([NoResultsError()])

        result = self._attempt(handler, [choice(no="1"), choice("1800", no="2")])

        assert result["error"] == "No trains available"
        assert self._searched(handler) == ["0900"]

    def test_matches_station_pair_in_nearby_search(self):
        page = [found(seat=True), found(seat=True, src="용산")]
        handler = self._handler([page])

        self._attempt(handler, [choice(dep_station="용산")], includeNearby=True)

        assert handler.korail_client.reservations.create.call_args.args[0] is page[1]
        search = handler.korail_client.trains.search.call_args
        assert search.kwargs["include_nearby_stations"] is True

    def test_train_number_ignores_leading_zeros(self):
        handler = self._handler([[found(no="00015", seat=True)]])
        assert self._attempt(handler, [choice(no="015")])["success"] is True

    def test_departed_trains_are_skipped(self):
        from freezegun import freeze_time

        handler = self._handler([[found("1100", no="2", seat=True)]])
        # 2099-12-31 10:00 KST
        with freeze_time("2099-12-31 01:00:00"):
            result = self._attempt(handler, [choice(no="1"), choice("1100", no="2")])

        assert result["result"] == "reserved 2"
        assert self._searched(handler) == ["1100"]

    @pytest.mark.parametrize("raced", [False, True])
    def test_all_departed_is_fatal(self, raced):
        """시계로 확인했든, 조회하는 사이에 출발했든(pykorail 이 거부) 바로 마침"""
        from freezegun import freeze_time

        from telegramBot.korail_client import ALL_DEPARTED_MESSAGE

        now = datetime(2099, 12, 31, 9)
        handler = self._handler([PastDepartureError(now, now)])
        with freeze_time("2098-01-01" if raced else "2099-12-31 01:00:00"):
            result = self._attempt(handler, [choice()])

        assert result["fatal"] is True
        assert result["error"] == ALL_DEPARTED_MESSAGE
        assert len(self._searched(handler)) == int(raced)

    def test_waits_for_egress_only_before_the_second_search(self):
        calls = []
        pages = [[found(no="1")], [found("1200", no="2")], [found("1800", no="3")]]
        handler = self._handler(pages)

        self._attempt(
            handler,
            [choice(no="1"), choice("1200", no="2"), choice("1800", no="3")],
            beforePage=lambda: calls.append(1) or True,
        )

        # 첫 조회는 호출 측이 시도 전에 이미 간격을 지켰음
        assert len(calls) == 2

    def test_before_page_can_stop_the_attempt(self):
        handler = self._handler([[found(no="1", waitlist=True)]])

        result = self._attempt(
            handler,
            [choice(no="1"), choice("1800", no="2")],
            allowWaitlist=True,
            beforePage=lambda: False,
        )

        assert result["success"] is False
        assert result["stopped"] is True
        # 멈췄으면 앞에서 본 차편의 예약대기도 신청하지 않음
        handler.korail_client.reservations.create.assert_not_called()

    def test_block_on_a_later_search(self):
        handler = self._handler([[found(no="1")], _block()])

        result = self._attempt(handler, [choice(no="1"), choice("1800", no="2")])

        assert result["blocked"] is True
