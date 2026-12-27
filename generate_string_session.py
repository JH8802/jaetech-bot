"""
텔레그램에 새로 로그인해서 TELETHON_STRING_SESSION 값을 만드는 스크립트.

언제 쓰나: 텔레그램에서 '다른 모든 세션 종료'를 했거나 계정 문제로 봇 로그인이 풀렸을 때.
사용법: python generate_string_session.py
결과: 세션 값은 화면에 표시하지 않고 클립보드에만 복사한다.
      (이 값이 있으면 비밀번호 없이 계정에 접속할 수 있으므로 절대 공유 금지)
"""
import asyncio
import getpass
import os
import subprocess
import sys

from telethon import TelegramClient
from telethon.sessions import StringSession

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def copy_to_clipboard(text):
    command = {"win32": ["clip"], "darwin": ["pbcopy"]}.get(sys.platform)
    if not command:
        return False
    try:
        subprocess.run(command, input=text.encode("ascii"), check=True)
        return True
    except (OSError, subprocess.CalledProcessError):
        return False


def ask_api_id():
    value = os.getenv("TELEGRAM_API_ID") or ""
    while not value.strip().isdigit():
        value = input("TELEGRAM_API_ID (숫자): ")
    return int(value.strip())


async def main():
    api_id = ask_api_id()
    api_hash = os.getenv("TELEGRAM_API_HASH") or input("TELEGRAM_API_HASH: ").strip()

    client = TelegramClient(StringSession(), api_id, api_hash, device_model="jaetech-bot")
    try:
        await client.start(
            phone=lambda: input("전화번호 (예: +821012345678): ").strip(),
            code_callback=lambda: input("텔레그램 앱으로 온 로그인 코드: ").strip(),
            password=lambda: getpass.getpass("2단계 인증 비밀번호 (입력해도 화면에 안 보임): "),
        )
        session = client.session.save()
    finally:
        await client.disconnect()

    print("\n✅ 로그인 성공")
    if copy_to_clipboard(session):
        print("새 세션 값이 클립보드에 복사됐습니다. 아래 두 곳에 Ctrl+V로 붙여넣으세요.")
    else:
        print("클립보드 복사가 안 돼서 화면에 표시합니다. 다른 사람에게 보여주지 마세요.\n")
        print(session + "\n")
    print("  1) Railway → jaetech-bot → Variables → TELETHON_STRING_SESSION")
    print("  2) GitHub → jaetech-bot → Settings → Secrets and variables → Actions → TELETHON_STRING_SESSION")


if __name__ == "__main__":
    asyncio.run(main())
