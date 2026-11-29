"""
DB 기록이 어디까지 들어 있는지 계산해 답변에 붙일 안내 문장을 만든다.

- 골 기록: Understat가 멈추면 끝난 경기의 스코어만 football-data.co.uk에서 채워지고 득점자는 비어 있다.
  이때 '이번 시즌 득점 순위'를 마지막 경기일 기준이라고 말하면 틀리므로, 골 기록이 실제로 들어간 날짜를 알려 준다.
- 카드 기록: API-Football 무료 한도 때문에 일부 경기만 들어 있다. 전체 기록처럼 답하지 않게 범위를 알려 준다.

파일이 바뀌면(수정 시각) 다시 계산하고, 아니면 계산해 둔 값을 쓴다.
"""
from __future__ import annotations

import re
import sqlite3

from database.db_utils import DB_PATH

_cache: dict = {"key": None, "goal": None, "card": None}


def season_label(code: str) -> str:
    return f"20{code[:2]}-{code[2:]}"


def _load() -> dict:
    key = (str(DB_PATH), DB_PATH.stat().st_mtime_ns if DB_PATH.exists() else 0)
    if _cache["key"] == key:
        return _cache
    conn = sqlite3.connect(DB_PATH.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        season = conn.execute(
            "SELECT season FROM matches WHERE home_score IS NOT NULL ORDER BY date DESC LIMIT 1").fetchone()
        season = season[0] if season else None
        last_goal = conn.execute(
            "SELECT MAX(m.date) FROM match_events e JOIN matches m ON m.match_id = e.match_id "
            "WHERE e.event_type = 'goal'").fetchone()[0] or ""
        # 골 기록이 있는 마지막 경기보다 뒤에 치러졌고 골이 나왔는데 득점자가 없는 경기
        missing = conn.execute(
            "SELECT COUNT(*) FROM matches WHERE home_score + away_score > 0 AND date > ?", (last_goal,)).fetchone()[0]
        with_goals = conn.execute(
            "SELECT COUNT(*) FROM matches WHERE season = ? AND home_score IS NOT NULL AND date <= ?",
            (season, last_goal)).fetchone()[0]
        cards = conn.execute(
            "SELECT m.season, COUNT(DISTINCT m.match_id), MIN(m.date), MAX(m.date), "
            "(SELECT COUNT(*) FROM matches x WHERE x.season = m.season AND x.home_score IS NOT NULL) "
            "FROM match_events e JOIN matches m ON m.match_id = e.match_id "
            "WHERE e.event_type LIKE '%card%' GROUP BY m.season ORDER BY m.season").fetchall()
    finally:
        conn.close()
    _cache.update(
        key=key,
        goal={"season": season, "until": last_goal[:10], "missing": missing, "matches": with_goals},
        card=[{"season": s, "matches": n, "first": a[:10], "last": b[:10], "total": t} for s, n, a, b, t in cards],
    )
    return _cache


def goal_coverage() -> dict:
    """{'season': 최신 시즌, 'until': 골 기록이 들어간 마지막 경기일, 'missing': 득점자가 빠진 경기 수, 'matches': 골 기록이 있는 경기 수}"""
    try:
        return dict(_load()["goal"])
    except Exception:
        return {"season": None, "until": "", "missing": 0, "matches": 0}


def goal_note() -> str:
    """골 기록이 경기 결과보다 늦으면 안내 문장, 아니면 빈 문자열."""
    g = goal_coverage()
    if not g["missing"]:
        return ""
    return (f"※ 골·어시스트 기록은 {g['until']} 경기까지 들어 있습니다. 그 뒤에 치러진 {g['missing']}경기는 "
            "스코어만 있어 이번 시즌 선수 기록은 실제보다 적을 수 있습니다.")


def any_active(players) -> bool:
    """이 선수들(DB 이름) 가운데 최신 시즌에 골이나 도움이 있는 선수가 있는지."""
    season = goal_coverage()["season"]
    try:
        conn = sqlite3.connect(DB_PATH.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            return any(conn.execute(
                "SELECT 1 FROM match_events e JOIN matches m ON m.match_id = e.match_id "
                "WHERE m.season = ? AND (e.player = ? OR e.assist_player = ?) LIMIT 1", (season, p, p)).fetchone()
                for p in players)
        finally:
            conn.close()
    except Exception:
        return True


def card_coverage() -> list[dict]:
    try:
        return [dict(c) for c in _load()["card"]]
    except Exception:
        return []


def card_note() -> str:
    """카드 기록이 일부 경기에만 있다는 안내 문장."""
    cov = card_coverage()
    if not cov:
        return "※ 데이터베이스에 카드(경고·퇴장) 기록이 없습니다."
    parts = [f"{season_label(c['season'])} 시즌 {c['total']}경기 중 {c['matches']}경기({c['first']}~{c['last']})" for c in cov]
    return f"※ 카드 기록은 {', '.join(parts)}에만 있어 실제 기록보다 적습니다."


def uses_cards(sql: str) -> bool:
    return bool(re.search(r"_card|'%?card|red%|yellow%", (sql or "").lower()))


def seasons_in_sql(sql: str) -> set[str]:
    """SQL에 적힌 시즌 코드들 (season = '2425', season IN ('2425', '2526'))."""
    out = set()
    for m in re.finditer(r"season\s*(?:=|in)\s*(\([^)]*\)|'\d{4}')", (sql or "").lower()):
        out |= set(re.findall(r"'(\d{4})'", m.group(1)))
    return out
