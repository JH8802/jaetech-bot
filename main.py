import asyncio
from contextlib import asynccontextmanager
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from telethon import TelegramClient
from telethon.sessions import StringSession
from telegram import Bot
from summarizer import select_important, summarize, summarize_for_threads, reset_api_counter
from config import CHANNELS
from dotenv import load_dotenv
import os
import json
from datetime import datetime, timezone, timedelta

load_dotenv()

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
CHANNEL_ID = os.getenv("TELEGRAM_CHANNEL_ID")
API_ID_STR = os.getenv("TELEGRAM_API_ID")
API_HASH = os.getenv("TELEGRAM_API_HASH")
ADMIN_CHAT_ID = os.getenv("TELEGRAM_ADMIN_CHAT_ID")  # 쓰레드 초안을 받을 개인 chat_id (선택)

if not all([BOT_TOKEN, CHANNEL_ID, API_ID_STR, API_HASH]):
    missing = [name for name, val in {
        "TELEGRAM_BOT_TOKEN": BOT_TOKEN,
        "TELEGRAM_CHANNEL_ID": CHANNEL_ID,
        "TELEGRAM_API_ID": API_ID_STR,
        "TELEGRAM_API_HASH": API_HASH,
    }.items() if not val]
    raise ValueError(f"❌ .env 파일에 다음 값이 없습니다: {', '.join(missing)}")

try:
    API_ID = int(API_ID_STR)
except ValueError:
    raise ValueError(f"❌ TELEGRAM_API_ID는 숫자여야 합니다. 현재 값: {API_ID_STR}")

# ✅ Railway는 재배포할 때마다 파일이 초기화되므로, 로그인 정보를
#    파일(session.session) 대신 환경변수 문자열(StringSession)로 보관한다.
STRING_SESSION = os.getenv("TELETHON_STRING_SESSION")

if not STRING_SESSION and not os.path.exists("session.session"):
    print("⚠️ TELETHON_STRING_SESSION 환경변수가 없습니다. Railway Variables에 등록해야 수집이 동작합니다.")


def make_client():
    """텔레그램 수집용 클라이언트. 환경변수 문자열 세션을 우선 사용."""
    if STRING_SESSION:
        return TelegramClient(StringSession(STRING_SESSION), API_ID, API_HASH)
    return TelegramClient("session", API_ID, API_HASH)  # PC 로컬 테스트용 (파일 세션)


@asynccontextmanager
async def open_client():
    """수집용 클라이언트를 열고, 어떤 경우에도 반드시 연결을 닫는다.

    `async with TelegramClient(...)`를 바로 쓰면 로그인이 풀렸을 때 전화번호 입력을
    기다리다 실패하면서 연결이 닫히지 않는다. 그 연결이 뒤에서 무한 재접속을 반복하므로
    로그인 여부를 먼저 확인하고, 풀려 있으면 바로 종료한다.
    """
    client = make_client()
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise RuntimeError(
                "텔레그램 로그인이 풀렸습니다. generate_string_session.py로 새 세션을 만들어 "
                "TELETHON_STRING_SESSION 값을 교체하세요."
            )
        yield client
    finally:
        await client.disconnect()


async def startup_check():
    """시작할 때 연결 상태를 로그로 남긴다. (발행 없음, AI 비용 없음)"""
    try:
        async with open_client():
            print("✅ 점검: 텔레그램 수집 계정 로그인 정상")
    except Exception as e:
        print(f"❌ 점검: 수집 계정 문제 - {type(e).__name__}: {e}")

    # 토큰 오류 메시지에는 토큰 값이 섞일 수 있어 오류 종류만 출력한다.
    try:
        async with Bot(token=BOT_TOKEN) as bot:
            print("✅ 점검: 봇 토큰 정상")
            member = await bot.get_chat_member(chat_id=CHANNEL_ID, user_id=bot.id)
            can_post = member.status == "creator" or getattr(member, "can_post_messages", False)
            if can_post:
                print("✅ 점검: 채널 발행 권한 정상")
            else:
                print(f"❌ 점검: 채널 발행 권한 없음 (현재 상태: {member.status})")
    except Exception as e:
        print(f"❌ 점검: 봇 토큰 또는 채널 권한 문제 - {type(e).__name__}")


LAST_CHECK_FILE = "last_check.json"


def get_last_check():
    try:
        with open(LAST_CHECK_FILE, "r") as f:
            data = json.load(f)
            return datetime.fromisoformat(data["last_check"])
    except (FileNotFoundError, json.JSONDecodeError, KeyError):
        print("📌 last_check 없음 → 최근 10시간 메시지만 수집합니다.")
        return datetime.now(timezone.utc) - timedelta(hours=10)


def save_last_check():
    with open(LAST_CHECK_FILE, "w") as f:
        json.dump({"last_check": datetime.now(timezone.utc).isoformat()}, f)


LAST_THREADS_CHECK_FILE = "last_threads_check.json"


def get_last_threads_check():
    try:
        with open(LAST_THREADS_CHECK_FILE, "r") as f:
            data = json.load(f)
            return datetime.fromisoformat(data["last_check"])
    except (FileNotFoundError, json.JSONDecodeError, KeyError):
        return datetime.now(timezone.utc) - timedelta(hours=6)


def save_last_threads_check():
    with open(LAST_THREADS_CHECK_FILE, "w") as f:
        json.dump({"last_check": datetime.now(timezone.utc).isoformat()}, f)


async def job():
    print(f"🔄 콘텐츠 수집 & 발행 시작... ({datetime.now().strftime('%H:%M')})")

    reset_api_counter()

    bot = Bot(token=BOT_TOKEN)
    last_check = get_last_check()

    try:
        async with open_client() as client:
            messages = []
            for channel in CHANNELS:
                try:
                    async for message in client.iter_messages(channel, limit=30):
                        if not message.text:
                            continue
                        if last_check and message.date <= last_check:
                            break
                        messages.append({
                            "channel": channel,
                            "text": message.text
                        })
                except Exception as e:
                    print(f"❌ {channel} 수집 실패: {e}")

        save_last_check()

        print(f"📨 새 메시지 {len(messages)}개 수집됨")

        selected_messages = select_important(messages)
        print(f"⭐ 최종 선별: {len(selected_messages)}개")

        published = 0
        for msg in selected_messages:
            summary = summarize(msg["channel"], msg["text"])
            if summary:
                await bot.send_message(chat_id=CHANNEL_ID, text=summary)
                print(f"✅ 발행: {msg['channel']}")
                published += 1
                await asyncio.sleep(2)

        if published == 0:
            print("📭 발행할 중요 메시지 없음")
        else:
            print(f"🎉 총 {published}개 발행 완료!")

    except Exception as e:
        print(f"❌ 오류 발생: {e}")


async def threads_job():
    """텔레그램 발행과 별개로, 쓰레드 SNS용 초안을 만들어 관리자에게 DM으로 보낸다.
    실제 쓰레드 게시(마스코트 첨부 포함)는 본인이 직접 한다."""
    print(f"🧵 쓰레드 초안 생성 시작... ({datetime.now().strftime('%H:%M')})")

    if not ADMIN_CHAT_ID:
        print("⚠️ TELEGRAM_ADMIN_CHAT_ID가 설정되지 않아 쓰레드 초안 발송을 건너뜁니다.")
        return

    reset_api_counter()
    bot = Bot(token=BOT_TOKEN)
    last_check = get_last_threads_check()

    try:
        async with open_client() as client:
            messages = []
            for channel in CHANNELS:
                try:
                    async for message in client.iter_messages(channel, limit=30):
                        if not message.text:
                            continue
                        if last_check and message.date <= last_check:
                            break
                        messages.append({
                            "channel": channel,
                            "text": message.text
                        })
                except Exception as e:
                    print(f"❌ {channel} 수집 실패: {e}")

        save_last_threads_check()

        selected_messages = select_important(messages)

        if not selected_messages:
            print("📭 쓰레드용으로 쓸 만한 소식 없음")
            return

        # 여러 개 선별돼도 쓰레드용은 대표 1건만 사용 (증권사 채널이 있으면 우선)
        pick = selected_messages[0]
        draft = summarize_for_threads(pick["channel"], pick["text"])

        if draft:
            await bot.send_message(
                chat_id=ADMIN_CHAT_ID,
                text=f"🧵 쓰레드 초안 ({datetime.now().strftime('%H:%M')})\n\n{draft}"
            )
            print(f"✅ 쓰레드 초안 전송 완료: {pick['channel']}")
        else:
            print("📭 쓰레드 초안 요약 실패 또는 SKIP")

    except Exception as e:
        print(f"❌ 쓰레드 초안 생성 오류: {e}")


async def main():
    scheduler = AsyncIOScheduler(timezone="Asia/Seoul")

    times = [
        (7, 30), (8, 40),
        (9, 30), (11, 30), (13, 30),
        (15, 40), (18, 0), (21, 0)
    ]

    for hour, minute in times:
        # ✅ 수정 2: max_instances=1 → 실행이 겹치지 않음
        scheduler.add_job(job, "cron", hour=hour, minute=minute, max_instances=1)

    # 쓰레드 초안 발송 시간 (오전 8시 / 점심 12시 / 저녁 6시)
    # 18:00은 위 텔레그램 발행 시간과 겹쳐 같은 세션 파일 충돌이 날 수 있어 18:03으로 3분 늦춤
    threads_times = [(8, 0), (12, 0), (18, 3)]

    for hour, minute in threads_times:
        scheduler.add_job(threads_job, "cron", hour=hour, minute=minute, max_instances=1)

    scheduler.start()
    print("🚀 재테크 인사이트 봇 가동 시작!")
    print(f"📅 텔레그램 채널: 하루 {len(times)}회 자동 발행 예약 완료")
    print(f"🧵 쓰레드 초안 DM: 하루 {len(threads_times)}회 예약 완료 (08:00 / 12:00 / 18:03)")

    await startup_check()

    # 재배포할 때마다 즉시 실행하면 last_check.json이 초기화된 상태라 같은 소식이 중복 발행되고
    # API 비용이 늘어난다. 테스트할 때만 Railway Variables에 RUN_ON_START=1 을 넣어 사용한다.
    if os.getenv("RUN_ON_START") == "1":
        print("▶️ RUN_ON_START=1 → 시작 직후 1회 즉시 실행")
        await job()

    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
