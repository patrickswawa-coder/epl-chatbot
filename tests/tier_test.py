"""
선수 티어 테스트 (OpenAI 키 없이 실행): python tests/tier_test.py

- 점수·티어를 tiers.py와 다른 방법(SQL로 직접 센 골·도움)으로 다시 계산해 대조한다.
- 티어 질문이 빠른 경로로 가고, 다른 질문은 가로채지 않는지 확인한다.
- 카드 HTML이 만들어지는지 확인한다.
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import tiers as T  # noqa: E402
from cards import card_html  # noqa: E402
from database.db_utils import DB_PATH  # noqa: E402
from fast_path import try_fast_path  # noqa: E402

fails = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global fails
    print(f"  {'OK' if ok else 'X '} {name}" + (f"  ({detail})" if detail else ""))
    if not ok:
        fails += 1


data = T.load()
players = data["players"]
print("[1] 대상과 티어 나누기")
check("대상 선수가 있음", data["total"] > 0, f"{data['total']}명")
check("모든 대상이 공격포인트 20개 이상", all(p["pts"] >= T.MIN_POINTS for p in players))
check("티어 인원 합 = 대상 수", sum(data["counts"].values()) == data["total"], str(data["counts"]))
check("점수 순서대로 S→A→B→C", [p["tier"] for p in players] == sorted((p["tier"] for p in players), key="SABC".index))
check("점수는 0~100", all(0 <= p["score"] <= 100 for p in players))
check("순위가 1부터 빠짐없이", [p["rank"] for p in players] == list(range(1, data["total"] + 1)))

print("[2] 골·도움을 SQL로 직접 세어 대조")
conn = sqlite3.connect(DB_PATH.resolve().as_uri() + "?mode=ro", uri=True)
bad = []
for p in players:
    g = conn.execute("SELECT COUNT(*) FROM match_events WHERE player=? AND event_type='goal'", (p["name"],)).fetchone()[0]
    a = conn.execute("SELECT COUNT(*) FROM match_events WHERE assist_player=? AND event_type='goal'", (p["name"],)).fetchone()[0]
    if (g, a) != (p["goals"], p["assists"]):
        bad.append(p["name"])
conn.close()
check("모든 대상의 골·도움 일치", not bad, ", ".join(bad[:5]))
check("같은 DB면 같은 결과(캐시)", T.load() is data)

print("[3] 빠른 경로로 가는 질문")
for q, kind in [
    ("손흥민 티어 알려줘", "tier"), ("홀란 등급", "tier"), ("티어표 보여줘", "tier_table"),
    ("S티어 선수 보여줘", "tier_table"), ("손흥민이랑 케인 티어 비교", "tier_table"), ("이번 시즌 티어", "tier_table"),
]:
    r = try_fast_path(q)
    check(q, bool(r) and r["fast_path"] == kind and bool(card_html(r["card"])), r and r["fast_path"])
r = try_fast_path("이번 시즌 티어")
check("기간을 물으면 전체 기간 기준이라고 안내", bool(r) and "전체 기간" in r["answer"])
r = try_fast_path("S티어 선수 보여줘")
check("S티어만 보여 줌", bool(r) and {row[2] for row in r["rows"]} == {"S"})

print("[4] 다른 질문은 가로채지 않음")
for q in ["손흥민 골 몇 개야?", "아스날 맨시티 상대전적", "아스날 티어"]:
    r = try_fast_path(q)
    check(q, not r or r["fast_path"] not in ("tier", "tier_table"), r and r["fast_path"])

print()
print("모두 통과" if not fails else f"{fails}개 실패")
sys.exit(1 if fails else 0)
