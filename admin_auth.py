"""
관리자 인증 (설계서의 관리자 인증 요구사항).

- 비밀번호는 해시로 비교한다. 배포 설정(Secrets/.env)에는 원문 대신 해시(ADMIN_PASSWORD_HASH)를 둘 수 있고,
  해시가 없으면 ADMIN_PASSWORD 원문을 읽어 같은 방식으로 해시한 뒤 비교한다.
- 비교는 hmac.compare_digest로 해서 글자를 몇 개 맞혔는지가 응답 시간으로 드러나지 않게 한다.
- 연속 실패 잠금: 5번 연달아 틀리면 5분 동안 로그인을 막는다.
  (서버 전체에서 공유하므로 새로 고침이나 새 창으로 우회할 수 없다)
- 자동 로그아웃: 로그인 뒤 30분 동안 관리자 화면에서 아무 동작이 없으면 다시 로그인하게 한다.

해시 만들기 (프로젝트 폴더에서):
    python admin_auth.py
    → 비밀번호를 입력하면 ADMIN_PASSWORD_HASH=... 한 줄이 나온다. 이것을 Secrets나 .env에 넣고 ADMIN_PASSWORD는 지운다.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import threading
import time

SALT = b"epl-admin"
ITERATIONS = 100_000
MAX_FAILS = 5
LOCK_SECONDS = 5 * 60
IDLE_TIMEOUT = 30 * 60

_lock = threading.Lock()
_state = {"fails": 0, "locked_until": 0.0}


def hash_password(password: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), SALT, ITERATIONS).hex()


def expected_hash() -> str | None:
    """설정된 관리자 비밀번호의 해시. 설정이 없으면 None."""
    h = (os.getenv("ADMIN_PASSWORD_HASH") or "").strip().lower()
    if h:
        return h
    raw = os.getenv("ADMIN_PASSWORD") or ""
    return hash_password(raw) if raw else None


def lock_remaining(now: float | None = None) -> int:
    """잠금이 풀리기까지 남은 초 (잠겨 있지 않으면 0)."""
    now = time.time() if now is None else now
    with _lock:
        return max(0, int(_state["locked_until"] - now + 0.999))


def try_login(password: str, expected: str | None = None, now: float | None = None) -> tuple[bool, str]:
    """(성공 여부, 안내 문구). 잠겨 있으면 비밀번호를 확인하지 않는다."""
    now = time.time() if now is None else now
    expected = expected if expected is not None else expected_hash()
    if not expected:
        return False, "관리자 비밀번호가 설정되어 있지 않습니다."
    with _lock:
        if now < _state["locked_until"]:
            remain = int(_state["locked_until"] - now + 59) // 60
            return False, f"로그인에 연속으로 실패해 잠겨 있습니다. 약 {remain}분 뒤에 다시 시도하세요."
        if hmac.compare_digest(hash_password(password or ""), expected):
            _state["fails"] = 0
            return True, ""
        _state["fails"] += 1
        if _state["fails"] >= MAX_FAILS:
            _state.update(fails=0, locked_until=now + LOCK_SECONDS)
            return False, f"비밀번호를 {MAX_FAILS}번 틀려 {LOCK_SECONDS // 60}분 동안 로그인을 잠갔습니다."
        return False, f"비밀번호가 맞지 않습니다. ({_state['fails']}/{MAX_FAILS}번 실패)"


def session_expired(last_active: float | None, now: float | None = None) -> bool:
    """마지막 동작 뒤 IDLE_TIMEOUT이 지났으면 True."""
    if not last_active:
        return True
    now = time.time() if now is None else now
    return now - last_active > IDLE_TIMEOUT


def _reset_for_test() -> None:
    with _lock:
        _state.update(fails=0, locked_until=0.0)


if __name__ == "__main__":
    import getpass

    pw = getpass.getpass("관리자 비밀번호: ")
    if pw != getpass.getpass("한 번 더: "):
        raise SystemExit("두 번 입력한 비밀번호가 다릅니다.")
    print(f"ADMIN_PASSWORD_HASH={hash_password(pw)}")
