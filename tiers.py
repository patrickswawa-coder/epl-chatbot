"""
선수 티어(공격 기여 티어): DB의 골·도움 기록만으로 종합 점수를 내고 S·A·B·C 티어로 나눈다.

대상: 2014-15 시즌 이후 공격포인트(골+도움) 20개 이상인 선수.
점수(100점 만점) = 다섯 지표의 가중 합
  - 통산      25%  골+도움 누적                       (최고 기록 대비 비율의 제곱근 × 100)
  - 전성기    30%  한 시즌 최다 공격포인트              (최고 기록 대비 비율의 제곱근 × 100)
  - 시즌 평균 25%  공격포인트가 있는 시즌당 평균        (최고 기록 대비 비율의 제곱근 × 100)
  - 꾸준함    10%  공격포인트 8개 이상인 시즌 수        (대상 선수 중 백분위)
  - 골 난이도 10%  1 - 골의 평균 xG (어려운 찬스일수록 높음, 골이 적으면 리그 평균 쪽으로 당김) (백분위)
티어: 점수 순위 상위 4% S, 15% A, 40% B, 나머지 C.

한계(답변에도 붙인다)
  - 출전 시간·수비 기록이 DB에 없어 공격 기여만 본다. 수비수·골키퍼는 낮게 나온다.
  - 2014-15 시즌 이전 기록은 없다.
  - DB의 xG는 골이 된 슈팅에만 있어 '결정력(골-xG)'은 계산할 수 없다. 그래서 골 난이도로 쓴다.

DB 파일이 바뀌면(수정 시각) 다시 계산하고, 아니면 계산해 둔 값을 쓴다. GPT는 쓰지 않는다.
"""
from __future__ import annotations

import bisect
import math
import sqlite3
import threading
from pathlib import Path

from database.aliases import PLAYERS, TEAMS
from database.db_utils import DB_PATH

MIN_POINTS = 20          # 티어 대상: 공격포인트(골+도움) 20개 이상
STEADY_POINTS = 8        # '꾸준함'에서 세는 시즌의 기준 공격포인트
PRIOR_XG = 0.35          # 골 난이도: 골이 적은 선수를 당기는 리그 평균 골 xG
PRIOR_GOALS = 5          #   그 당기는 세기 (골 5개분)

METRICS = [  # (키, 이름, 비중, 설명)
    ("pts", "통산", 0.25, "골+도움 누적"),
    ("peak", "전성기", 0.30, "한 시즌 최다 공격포인트"),
    ("avg", "시즌 평균", 0.25, "공격포인트가 있는 시즌당 평균"),
    ("steady", "꾸준함", 0.10, f"{STEADY_POINTS}포인트 이상 시즌 수"),
    ("hard", "골 난이도", 0.10, "어려운 찬스(낮은 xG)에서 넣은 정도"),
]
TIER_CUTS = [("S", 0.04), ("A", 0.15), ("B", 0.40), ("C", 1.0)]
TIER_RANGE = {"S": "상위 4%", "A": "상위 15%", "B": "상위 40%", "C": "나머지"}

SOURCE_SQL = (
    "SELECT e.player, e.assist_player, e.xg, m.season, e.team\n"
    "FROM match_events e JOIN matches m ON m.match_id = e.match_id\n"
    "WHERE e.event_type = 'goal'\n"
    "-- 선수별 골·도움·시즌별 공격포인트를 모아 tiers.py가 점수와 티어를 계산"
)

_PLAYER_KO = {db: ko for ko, _, db in PLAYERS}
_TEAM_KO = {db: ko for ko, _, db in TEAMS}
_lock = threading.Lock()
_cache: dict = {"key": None, "data": None}


def season_label(code: str) -> str:
    return f"{code[:2]}-{code[2:]}"


def _percentiles(values: list[float]) -> list[int]:
    ordered = sorted(values)
    n = len(ordered)
    if n < 2:
        return [100] * n
    return [round(100 * bisect.bisect_left(ordered, v) / (n - 1)) for v in values]


def _scaled(values: list[float]) -> list[int]:
    top = max(values) or 1
    return [round(100 * math.sqrt(v / top)) for v in values]


def _compute(db_path: Path) -> dict:
    conn = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT e.player, e.assist_player, e.xg, m.season, e.team "
            "FROM match_events e JOIN matches m ON m.match_id = e.match_id WHERE e.event_type = 'goal'"
        ).fetchall()
    finally:
        conn.close()

    raw: dict[str, dict] = {}

    def get(name):
        return raw.setdefault(name, {"g": 0, "a": 0, "xg": 0.0, "seasons": {}, "teams": {}})

    for scorer, assister, xg, season, team in rows:
        if scorer:
            d = get(scorer)
            d["g"] += 1
            d["xg"] += xg or 0.0
            d["seasons"].setdefault(season, [0, 0])[0] += 1
            d["teams"][team] = d["teams"].get(team, 0) + 1
        if assister:
            d = get(assister)
            d["a"] += 1
            d["seasons"].setdefault(season, [0, 0])[1] += 1

    players = []
    for name, d in raw.items():
        pts = d["g"] + d["a"]
        if pts < MIN_POINTS:
            continue
        per_season = {s: g + a for s, (g, a) in d["seasons"].items()}
        peak_season = max(sorted(per_season), key=lambda s: per_season[s])
        team = max(sorted(d["teams"]), key=lambda t: d["teams"][t]) if d["teams"] else ""
        players.append({
            "name": name,
            "ko": _PLAYER_KO.get(name, name),
            "team": team,
            "team_ko": _TEAM_KO.get(team, team),
            "goals": d["g"],
            "assists": d["a"],
            "pts": pts,
            "peak": per_season[peak_season],
            "peak_season": peak_season,
            "avg": pts / len(per_season),
            "steady": sum(1 for v in per_season.values() if v >= STEADY_POINTS),
            "hard": 1 - (d["xg"] + PRIOR_XG * PRIOR_GOALS) / (d["g"] + PRIOR_GOALS),
            "seasons": len(per_season),
            "by_season": [(s, *d["seasons"][s]) for s in sorted(d["seasons"])],
        })

    if not players:
        return {"players": [], "by_name": {}, "counts": {t: 0 for t, _ in TIER_CUTS}, "total": 0, "raw_points": {}}

    scored = {}
    for key, _, _, _ in METRICS:
        vals = [p[key] for p in players]
        scored[key] = _scaled(vals) if key in ("pts", "peak", "avg") else _percentiles(vals)
    for i, p in enumerate(players):
        p["metrics"] = {key: scored[key][i] for key, _, _, _ in METRICS}
        p["score"] = round(sum(w * p["metrics"][key] for key, _, w, _ in METRICS), 1)

    players.sort(key=lambda p: (-p["score"], -p["pts"], p["name"]))
    n = len(players)
    for i, p in enumerate(players):
        p["rank"] = i + 1
        share = (i + 1) / n
        p["tier"] = next(t for t, cut in TIER_CUTS if share <= cut)

    counts = {t: sum(1 for p in players if p["tier"] == t) for t, _ in TIER_CUTS}
    raw_points = {name: d["g"] + d["a"] for name, d in raw.items()}
    return {"players": players, "by_name": {p["name"]: p for p in players}, "counts": counts,
            "total": n, "raw_points": raw_points}


def load(db_path: Path = DB_PATH) -> dict:
    """티어 계산 결과. DB 파일이 바뀌었을 때만 다시 계산한다."""
    path = Path(db_path)
    key = (str(path), path.stat().st_mtime_ns if path.exists() else 0)
    with _lock:
        if _cache["key"] != key:
            _cache["data"] = _compute(path)
            _cache["key"] = key
        return _cache["data"]


def player(name: str, db_path: Path = DB_PATH) -> dict | None:
    """티어 대상 선수의 기록(없으면 None)."""
    return load(db_path)["by_name"].get(name)


def points(name: str, db_path: Path = DB_PATH) -> int:
    """선수의 공격포인트(골+도움). 티어 대상이 아닌 선수의 안내에 쓴다."""
    return load(db_path)["raw_points"].get(name, 0)


def by_tier(tier: str, db_path: Path = DB_PATH) -> list[dict]:
    return [p for p in load(db_path)["players"] if p["tier"] == tier]
