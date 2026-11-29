"""
경기 승부 예측 (과거 경기 결과만 사용하는 통계 모델).

방식: 푸아송 모델 + 딕슨-콜스 보정
  - 팀마다 공격력·수비력을 하나씩 두고, 홈팀 예상 골 = exp(기준 + 홈 이점 + 홈팀 공격력 + 원정팀 수비력),
    원정팀 예상 골 = exp(기준 + 원정팀 공격력 + 홈팀 수비력) 으로 놓는다.
  - 최근 경기일수록 크게 반영한다(반감기 HALF_LIFE_DAYS일). 3년보다 오래된 경기는 쓰지 않는다.
  - 경기 수가 적은 팀(승격팀)은 값이 튀지 않도록 '승격팀 평균' 쪽으로 당긴다(정규화).
  - 두 팀 골 수를 각각 푸아송 분포로 보고 0~10골 조합의 확률표를 만든 뒤,
    0-0·1-0·0-1·1-1의 확률을 조금 보정(딕슨-콜스, 실제로 무승부가 단순 계산보다 많이 나오는 점을 반영)해
    홈 승·무승부·원정 승 확률과 가장 가능성 높은 스코어를 낸다.

한계: 부상·감독 교체·이적·일정 피로 같은 정보는 DB에 없어서 반영하지 않는다. 결과는 확률일 뿐이다.
하이퍼파라미터(반감기, 정규화 세기, 승격팀 기준값, 딕슨-콜스 값)는 2019-20~2024-25 여섯 시즌의 평균 로그 손실로 고르고,
성능은 고르는 데 쓰지 않은 2025-26 시즌으로 잰다(tests/prediction_backtest.py).
(두 시즌만으로 고르면 승격팀이 모두 강등된 해에 맞춰져 '승격팀은 약하다'는 값이 과해졌다)
"""
from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

import numpy as np
from scipy.optimize import minimize
from scipy.stats import poisson

from database.db_utils import DB_PATH

HALF_LIFE_DAYS = 270
WINDOW_DAYS = 3 * 365
RIDGE = 4.0             # 공격·수비력을 기준값 쪽으로 당기는 세기
PROMOTED_PRIOR = 0.3    # 직전 시즌 1부에 없던 팀의 기준값(공격 -, 수비 +)
RHO = -0.08             # 딕슨-콜스 저득점 보정
MAX_GOALS = 10
CLOSE_GAP = 0.08        # 홈 승·원정 승 확률 차이가 이보다 작으면 '박빙'


@dataclass
class Model:
    teams: dict[str, int]
    attack: np.ndarray
    defense: np.ndarray
    base: float
    home: float
    as_of: str
    n_matches: int


def load_played(db_path=DB_PATH) -> list[tuple[str, str, str, int, int]]:
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT date, home_team, away_team, home_score, away_score FROM matches "
            "WHERE home_score IS NOT NULL AND away_score IS NOT NULL ORDER BY date").fetchall()
    finally:
        conn.close()
    return [(str(d)[:10], h, a, int(hs), int(as_)) for d, h, a, hs, as_ in rows]


def _season_of(date: str) -> int:
    y, m = int(date[:4]), int(date[5:7])
    return y if m >= 7 else y - 1


def fit(matches: list, as_of: str, half_life: float = HALF_LIFE_DAYS, ridge: float = RIDGE,
        promoted_prior: float = PROMOTED_PRIOR) -> Model:
    """as_of(YYYY-MM-DD) 이전 경기만으로 팀별 공격·수비력을 추정한다."""
    end = datetime.strptime(as_of, "%Y-%m-%d")
    start = (end - timedelta(days=WINDOW_DAYS)).strftime("%Y-%m-%d")
    used = [m for m in matches if start <= m[0] < as_of]
    if not used:
        raise ValueError("예측에 쓸 과거 경기가 없습니다.")
    teams = sorted({m[1] for m in used} | {m[2] for m in used})
    idx = {t: i for i, t in enumerate(teams)}
    n = len(teams)
    days = np.array([(end - datetime.strptime(m[0], "%Y-%m-%d")).days for m in used], float)
    w = np.exp(-math.log(2) * days / half_life)
    hi = np.array([idx[m[1]] for m in used])
    ai = np.array([idx[m[2]] for m in used])
    hg = np.array([m[3] for m in used], float)
    ag = np.array([m[4] for m in used], float)

    # 직전 시즌에 1부에서 뛰지 않은 팀은 '승격팀' 기준값 쪽으로 당긴다
    last_season = _season_of(as_of) - 1
    in_last = {t for d, h, a, *_ in used if _season_of(d) == last_season for t in (h, a)}
    prior_att = np.array([0.0 if t in in_last else -promoted_prior for t in teams])
    prior_def = np.array([0.0 if t in in_last else promoted_prior for t in teams])

    def unpack(x):
        return x[:n], x[n:2 * n], x[2 * n], x[2 * n + 1]

    def loss(x):
        att, dfn, base, home = unpack(x)
        lh = np.exp(base + home + att[hi] + dfn[ai])
        la = np.exp(base + att[ai] + dfn[hi])
        nll = np.sum(w * (lh - hg * np.log(lh) + la - ag * np.log(la)))
        reg = ridge * (np.sum((att - prior_att) ** 2) + np.sum((dfn - prior_def) ** 2))
        # 그래디언트
        rh, ra = w * (lh - hg), w * (la - ag)
        g_att = np.bincount(hi, rh, n) + np.bincount(ai, ra, n) + 2 * ridge * (att - prior_att)
        g_def = np.bincount(ai, rh, n) + np.bincount(hi, ra, n) + 2 * ridge * (dfn - prior_def)
        g = np.concatenate([g_att, g_def, [rh.sum() + ra.sum(), rh.sum()]])
        return nll + reg, g

    x0 = np.concatenate([prior_att, prior_def, [0.3, 0.2]])
    res = minimize(loss, x0, jac=True, method="L-BFGS-B")
    att, dfn, base, home = unpack(res.x)
    return Model(idx, att, dfn, float(base), float(home), as_of, len(used))


def _prior_for_unknown(model: Model) -> tuple[float, float]:
    return -PROMOTED_PRIOR, PROMOTED_PRIOR


def expected_goals(model: Model, home: str, away: str) -> tuple[float, float]:
    def ad(t):
        i = model.teams.get(t)
        return (model.attack[i], model.defense[i]) if i is not None else _prior_for_unknown(model)

    (ah, dh), (aa, da) = ad(home), ad(away)
    return (math.exp(model.base + model.home + ah + da), math.exp(model.base + aa + dh))


def score_matrix(lh: float, la: float, rho: float = RHO) -> np.ndarray:
    g = np.arange(MAX_GOALS + 1)
    m = np.outer(poisson.pmf(g, lh), poisson.pmf(g, la))
    m[0, 0] *= 1 - lh * la * rho
    m[0, 1] *= 1 + lh * rho
    m[1, 0] *= 1 + la * rho
    m[1, 1] *= 1 - rho
    return m / m.sum()


def outcome_probs(lh: float, la: float, rho: float = RHO) -> tuple[float, float, float]:
    m = score_matrix(lh, la, rho)
    return float(np.tril(m, -1).sum()), float(np.trace(m)), float(np.triu(m, 1).sum())


STRONG_P = 0.60        # 우세 팀 확률이 이 이상이면 '승리 예상' (2019-26 시즌 2,660경기에서 실제 승률 66~80%)
LEAN_P = 0.45          # 이 이상이면 '우세' (실제 승률 47~58%), 그 아래는 '박빙'


def verdict(p_home: float, p_away: float, home_ko: str, away_ko: str) -> tuple[str, str, str | None]:
    """(등급, 화면 문구, 우세 팀 쪽 'home'/'away'/None)."""
    side = "home" if p_home >= p_away else "away"
    fav_p, fav = (p_home, home_ko) if side == "home" else (p_away, away_ko)
    if fav_p >= STRONG_P:
        return "strong", f"{fav} 승리 예상", side
    if fav_p >= LEAN_P and abs(p_home - p_away) >= CLOSE_GAP:
        return "lean", f"{fav} 우세", side
    return "close", "박빙", None


def predict_match(model: Model, home: str, away: str, home_ko: str | None = None, away_ko: str | None = None) -> dict:
    lh, la = expected_goals(model, home, away)
    m = score_matrix(lh, la)
    ph, pd, pa = float(np.tril(m, -1).sum()), float(np.trace(m)), float(np.triu(m, 1).sum())
    i, j = np.unravel_index(np.argmax(m), m.shape)
    tier, text, side = verdict(ph, pa, home_ko or home, away_ko or away)
    return {
        "home": home, "away": away,
        "p_home": ph, "p_draw": pd, "p_away": pa,
        "xg_home": lh, "xg_away": la,
        "likely_score": (int(i), int(j)),
        "tier": tier, "verdict": text, "fav": side,
        "known": home in model.teams and away in model.teams,
    }


# ---------------------------------------------------------------- 서비스용 (화면·빠른 경로)
_model_cache: dict = {"key": None, "model": None}


def current_model(db_path=DB_PATH, today: str | None = None) -> Model:
    """오늘 전까지의 경기로 맞춘 모델. DB가 바뀌거나 날짜가 바뀌면 다시 맞춘다."""
    today = today or datetime.now().strftime("%Y-%m-%d")
    key = (str(db_path), db_path.stat().st_mtime if db_path.exists() else 0, today)
    if _model_cache["key"] != key:
        _model_cache.update(key=key, model=fit(load_played(db_path), today))
    return _model_cache["model"]


def _zones():
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo("Europe/London"), ZoneInfo("Asia/Seoul")
    except Exception:
        return None, None


WEEKDAYS = "월화수목금토일"


def to_kst(kickoff: str) -> datetime:
    """DB 경기 시각(영국 현지 시각) -> 한국 시각."""
    dt = datetime.strptime(kickoff[:16], "%Y-%m-%d %H:%M")
    uk, kr = _zones()
    if uk is not None:
        return dt.replace(tzinfo=uk).astimezone(kr).replace(tzinfo=None)
    return dt + timedelta(hours=8 if 4 <= dt.month <= 10 else 9)  # 시간대 정보가 없을 때 근사


def kst_label(kickoff: str) -> str:
    k = to_kst(kickoff)
    return f"{k.month}/{k.day}({WEEKDAYS[k.weekday()]}) {k:%H:%M}"


def _now_uk() -> str:
    uk, _ = _zones()
    now = datetime.now(uk) if uk is not None else datetime.utcnow()
    return now.strftime("%Y-%m-%d %H:%M:%S")


def fixtures(team: str | None = None, limit: int = 10, db_path=DB_PATH, now_uk: str | None = None) -> list[tuple]:
    """아직 치르지 않은 앞으로의 경기 [(시각, 홈, 원정)] (가까운 순)."""
    now_uk = now_uk or _now_uk()
    sql = ("SELECT date, home_team, away_team FROM matches WHERE home_score IS NULL AND date >= ? ")
    args = [now_uk]
    if team:
        sql += "AND (home_team = ? OR away_team = ?) "
        args += [team, team]
    sql += "ORDER BY date, home_team LIMIT ?"
    args.append(limit)
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        return [(str(d), h, a) for d, h, a in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def recent_form(team: str, n: int = 5, db_path=DB_PATH) -> list[str]:
    """최근 n경기 결과 ['W','D','L', ...] (최신 순)."""
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT home_team, home_score, away_score FROM matches WHERE home_score IS NOT NULL "
            "AND (home_team = ? OR away_team = ?) ORDER BY date DESC LIMIT ?", (team, team, n)).fetchall()
    finally:
        conn.close()
    out = []
    for home, hs, as_ in rows:
        mine, theirs = (hs, as_) if home == team else (as_, hs)
        out.append("W" if mine > theirs else "D" if mine == theirs else "L")
    return out
