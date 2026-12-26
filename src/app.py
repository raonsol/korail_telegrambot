import os
import logging

from config import web_settings as settings
from core.log_redaction import install_log_redaction
from core.services import build_services
from web.factory import create_app

# Configure logging
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
# 텔레그램 API 주소에 든 봇 토큰이 로그에 남지 않게 (httpx 요청 로그 끄기 + 모든 로그에서 가림)
install_log_redaction()
logger = logging.getLogger(__name__)


# Check if Celery should be used via environment variable
use_celery = os.getenv("USE_CELERY", "false").lower() == "true"

if use_celery:
    logger.info("Using Celery for background tasks")
else:
    logger.info("Using subprocess for background tasks")

services = build_services(settings, use_celery)

bot = None
if settings.enable_telegram:
    from telegramBot.bot import TelegramBot

    bot_token = settings.bot_token
    if not bot_token:
        logger.error("Bot token not found in environment variables")
        raise ValueError("Bot token is required")
    logger.info(f"Using bot id {bot_token.split(':', 1)[0]}")

    bot = TelegramBot(bot_token, services)
    services.notifier.add(bot)
    services.auth.alert = bot.broadcast_message
    # 코레일 통신 점검 실패·복구 알림은 관리자 비밀번호로 로그인한 대화로
    services.korail_health.alert = bot.alert_admins
    # 결제 기한 알림 전 결제 여부 확인에 텔레그램 대화의 로그인도 사용
    services.reservations.korail_passwords.append(bot.korail_passwords)
    services.reservations.korail_password_rejected.append(bot.forget_korail_password)

if not (settings.enable_telegram or settings.enable_webapp):
    logger.warning("Both ENABLE_TELEGRAM and ENABLE_WEBAPP are disabled")

app = create_app(settings, services, bot)


if __name__ == "__main__":
    # Server will be run using the make run command, not inside app.py
    pass
