"""ORM 모델"""

from datetime import datetime
from typing import Optional

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, Integer, String, Text, false
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base, utcnow


class User(Base):
    """예약 서비스를 이용할 수 있는 사용자 (기존 ALLOW_LIST 대체)"""

    __tablename__ = "users"

    # 코레일 로그인 ID (core.schemas.account_key): 하이픈 없는 전화번호
    # 관리자 코레일 계정(ADMIN_KORAIL_ID)은 이메일·회원번호일 수 있음
    id: Mapped[str] = mapped_column(String(50), primary_key=True)
    name: Mapped[Optional[str]] = mapped_column(String(50))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    telegram_chat_id: Mapped[Optional[int]] = mapped_column(BigInteger, index=True)
    telegram_notify: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    # 코레일 접속에 쓰는 기기 신원 (pykorail 기기 프로파일 id + 합성 Android ID)
    # 처음 코레일 로그인할 때 발급해 계속 재사용. 여러 계정이 같은 Android ID를 쓰면 코레일이 차단함
    korail_device_profile: Mapped[Optional[str]] = mapped_column(String(40))
    korail_android_id: Mapped[Optional[str]] = mapped_column(
        String(16), unique=True, index=True
    )


class WebSession(Base):
    """웹 로그인 세션 (쿠키에는 토큰 원문, DB에는 해시만 저장)"""

    __tablename__ = "web_sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # sha256(token)
    user_id: Mapped[str] = mapped_column(String(20), index=True)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    korail_id: Mapped[str] = mapped_column(String(50))
    korail_pw_enc: Mapped[str] = mapped_column(Text)
    csrf_token: Mapped[str] = mapped_column(String(64))
    remember: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Reservation(Base):
    """예약 작업 (진행 중 + 30일 이력)"""

    __tablename__ = "reservations"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(20), index=True)
    origin: Mapped[str] = mapped_column(String(10))  # telegram | web
    chat_id: Mapped[Optional[int]] = mapped_column(BigInteger, index=True)
    korail_id: Mapped[str] = mapped_column(String(50))

    dep_date: Mapped[str] = mapped_column(String(8))  # YYYYMMDD
    src_station: Mapped[str] = mapped_column(String(30))
    dst_station: Mapped[str] = mapped_column(String(30))
    dep_time: Mapped[str] = mapped_column(String(4))  # HHMM
    max_dep_time: Mapped[str] = mapped_column(String(4))  # HHMM
    # 고른 차편 목록 (우선순위 순, schemas.TrainChoice). dep_time/max_dep_time 은 그중 가장
    # 이른/늦은 출발 시각. NULL = 차편 선택 이전에 시간 범위로 만든 예약
    trains: Mapped[Optional[list]] = mapped_column(JSON(none_as_null=True))
    train_type: Mapped[str] = mapped_column(String(10))
    seat_type: Mapped[str] = mapped_column(String(20))
    # 모두 매진이면 예약대기를 신청할지 (사용자 선택)
    allow_waitlist: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false()
    )
    # 인근역(코레일 앱의 "인접역") 출발·도착 열차도 예약할지 (사용자 선택)
    include_nearby: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false()
    )

    status: Mapped[str] = mapped_column(String(12), index=True)
    runner: Mapped[str] = mapped_column(String(12))  # subprocess | celery
    runner_ref: Mapped[Optional[str]] = mapped_column(String(64))
    callback_token_hash: Mapped[str] = mapped_column(String(64))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    result_text: Mapped[Optional[str]] = mapped_column(Text)
    # 좌석 대신 예약대기를 신청해 성공한 경우 (결제 기한 없음, 좌석 배정 시 코레일이 알림)
    waitlisted: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false()
    )
    error: Mapped[Optional[str]] = mapped_column(Text)
    # 예약 성공 시 코레일 예약번호와 결제 기한 (예약 후 관리: 코레일 예약 취소, 결제 기한 알림)
    # "이미 같은 예약이 있음"으로 끝난 경우에는 없음
    korail_rsv_id: Mapped[Optional[str]] = mapped_column(String(20), index=True)
    pay_deadline: Mapped[Optional[datetime]] = mapped_column(DateTime)  # UTC
    pay_reminded_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    korail_cancelled_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    # 코레일 발권 목록에서 확인한 시각 (결제 완료 - 결제 기한 알림을 보내지 않음)
    korail_paid_at: Mapped[Optional[datetime]] = mapped_column(DateTime)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime)


class PushSubscription(Base):
    """Web Push 구독 정보"""

    __tablename__ = "push_subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(20), index=True)
    endpoint: Mapped[str] = mapped_column(String(1024), unique=True)
    p256dh: Mapped[str] = mapped_column(String(255))
    auth: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AppSetting(Base):
    """관리자 화면에서 바꾼 운영 설정 (없으면 환경변수·코드 기본값, core/app_settings.py)"""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(50), primary_key=True)
    value: Mapped[str] = mapped_column(Text)  # JSON
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class KorailCheck(Base):
    """코레일 통신 점검 기록 (core/korail_health.py, 30일 보관)"""

    __tablename__ = "korail_checks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trigger: Mapped[str] = mapped_column(String(10))  # scheduled | manual
    check_date: Mapped[str] = mapped_column(String(8), index=True)  # KST YYYYMMDD
    started_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    finished_at: Mapped[datetime] = mapped_column(DateTime)
    # ok | failed | retry (처음 실패 - 몇 분 뒤 다시 확인하고 확정)
    status: Mapped[str] = mapped_column(String(10))
    attempts: Mapped[int] = mapped_column(Integer, default=1)
    failed_step: Mapped[Optional[str]] = mapped_column(String(10))  # search | login
    error_code: Mapped[Optional[str]] = mapped_column(String(40))
    error_message: Mapped[Optional[str]] = mapped_column(Text)
    search_ms: Mapped[Optional[int]] = mapped_column(Integer)
    login_ms: Mapped[Optional[int]] = mapped_column(Integer)
    # 로그인을 확인하지 않은 사유: no_password | blocked | rejected | not_reached
    login_skipped: Mapped[Optional[str]] = mapped_column(String(20))
    # 코레일이 거절한 비밀번호의 지문 (HMAC) - 같은 비밀번호로 다시 로그인하지 않음 (5회 실패 시 잠금)
    login_rejected_fp: Mapped[Optional[str]] = mapped_column(String(64))
    alert: Mapped[Optional[str]] = mapped_column(String(10))  # failure | recovery


class AdminChat(Base):
    """운영 알림(코레일 통신 점검)을 받는 텔레그램 대화 - 봇에서 관리자 비밀번호로 로그인한 대화"""

    __tablename__ = "admin_chats"

    chat_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
