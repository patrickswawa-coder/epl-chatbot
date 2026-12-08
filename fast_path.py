"""
빠른 경로(FAST PATH): 자주 묻는 질문은 GPT 없이, 검증된 고정 SQL로 DB를 직접 조회한다.

대상 유형 (질문이 정확히 맞을 때만 처리하고, 애매하면 None을 돌려 기존 GPT 경로로 넘긴다)
  - 선수 1명 + "골/득점 몇 개"            -> goals    (큰 숫자)
  - 선수 1명 + "어시스트 몇 개"            -> assists  (큰 숫자)
  - 선수 1명 + "알려줘/프로필/기록"         -> profile  (카드)
  - 선수 1명 + "시즌별 골"                 -> seasons  (카드)
  - 선수 2명 + "비교"                      -> compare  (카드)
  - 팀 2개   + "상대전적/맞대결/전적"       -> h2h      (카드)
  - 선수 1명 + "티어/등급"                 -> tier     (티어 카드, tiers.py가 계산)
  - "티어표", "S티어 선수", 선수 2명 이상 + "티어" -> tier_table (티어표 카드)

안전 규칙
  - 질문에 시즌·연도·"이번/최근" 같은 기간 표현이나 홈/원정/상대 같은 추가 조건이 있으면 처리하지 않는다.
  - 선수·팀 이름은 aliases.py 사전으로만 인식한다. DB에 기록이 없으면 처리하지 않는다.
  - 모든 숫자는 DB 조회값이며 문장도 코드가 직접 만든다 (GPT가 쓰지 않는다).
"""
from __future__ import annotations

import re
import sqlite3

from database.aliases import ALIAS, PLAYERS, TEAMS, _FIND, season_codes
from database.coverage import goal_coverage, goal_note
from database.db_utils import DB_PATH, MATCH_SEASON_FROM

NOTE_RANGE = "\n\n※ 데이터베이스에 수록된 2014-15 시즌 이후 기록 기준입니다."

# 이 표현이 있으면 단순 조회가 아니므로 빠른 경로를 쓰지 않는다
_EXCLUDE = re.compile(
    r"시간|분에|전반|후반|처음|마지막|최초|가장|최다|최고|최저|순위|랭킹|언제|경기|홈|원정|상대|"
    r"페널티|패널티|헤더|발로|연속|해트트릭|평균|비율|이상|이하|넘|동안|사이|때|팀|우승|"
    r"골키퍼|골대|리그컵|FA컵|챔피언스|어디|몇 번째|\bvs\b|"
    # DB에 없거나 '골 수·어시스트 수'가 아닌 것을 묻는 말 (예전에는 '자책골 몇 개'에 통산 골 수를 답했다)
    r"자책|왼발|오른발|헤딩|프리킥|필드골|결승골|선제골|동점골|챔스|유로파|컨퍼런스|컵|국가대표|대표팀|A매치|"
    r"옐로|레드|카드|경고|퇴장|xg|기대\s?득점|슈팅|출전|선발|교체|보다|"
    r"연봉|주급|몸값|이적|소속|국적|나이|몇\s?살|생일|출생|신장|몸무게|등번호|부상|감독|수상",
    re.I,
)
_PERIOD = re.compile(r"이번|올해|올 시즌|작년|지난|최근|현재|지금|어제|오늘|20\d{2}|\d{2}\s*[-/]\s*\d{2}")
_GOAL = re.compile(r"골|득점")
_ASSIST = re.compile(r"어시스트|도움|어시")
_COUNT = re.compile(r"몇|개수|갯수|총|통산|합계|얼마|알려|보여|(?<!선)수|넣었|기록했")
_PROFILE = re.compile(r"프로필|소개|기록|스탯|성적|알려|정보")
_SEASONS = re.compile(r"시즌\s?별|매\s?시즌|해마다|연도별|년도별")
_COMPARE = re.compile(r"비교|대결|누가\s?더\s?(많|넣)|둘\s?중|중\s?.*더\s?(많|넣)")
_H2H = re.compile(r"상대\s?전적|맞대결|전적|h2h|H2H")
_TIER = re.compile(r"티어|등급")
_TIER_LETTER = re.compile(r"(?<![A-Za-z])([SABCsabc])\s?(?:티어|등급|급)")
_TIER_HOW = re.compile(r"기준|어떻게|계산|방식|뭐야|무엇|설명|산정")

_PLAYER_EN = {db: ko for ko, _, db in PLAYERS}
_TEAM_KO = {db: ko for ko, _, db in TEAMS}


# ---------------------------------------------------------------- 공통 도우미
def _josa(word: str, with_final: str, without_final: str) -> str:
    """받침 유무에 따라 조사 선택 (예: 아스날+과, 맨시티+와)."""
    ch = word[-1]
    if "가" <= ch <= "힣" and (ord(ch) - 0xAC00) % 28 != 0:
        return word + with_final
    return word + without_final


def _euro(word: str) -> str:
    """'(으)로' 조사: 받침이 없거나 ㄹ 받침이면 '로'."""
    ch = word[-1] if word else ""
    if "가" <= ch <= "힣":
        jong = (ord(ch) - 0xAC00) % 28
        return word + ("로" if jong in (0, 8) else "으로")
    return word + "로"


def _season_label(code: str) -> str:
    return f"20{code[:2]}-{code[2:]}"


def _conn():
    conn = sqlite3.connect(DB_PATH.resolve().as_uri() + "?mode=ro", uri=True)
    return conn


def _quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _entities(question: str) -> list[tuple[str, str, str]]:
    """질문에 나온 (종류, 한글이름, DB이름) 목록 (등장 순서, 중복 제거)."""
    out, seen = [], set()
    for m in _FIND.finditer(question):
        kind, ko, db = ALIAS[m.group(0)]
        if db not in seen:
            seen.add(db)
            out.append((kind, ko, db))
    return out


def _player_stats(conn, db: str) -> dict | None:
    goals = conn.execute(
        "SELECT COUNT(*) FROM match_events WHERE player = ? AND event_type = 'goal'", (db,)
    ).fetchone()[0]
    assists = conn.execute(
        "SELECT COUNT(*) FROM match_events WHERE assist_player = ? AND event_type = 'goal'", (db,)
    ).fetchone()[0]
    if goals == 0 and assists == 0:
        return None
    by_season = conn.execute(
        "SELECT m.season, COUNT(*) FROM match_events e JOIN matches m ON m.match_id = e.match_id "
        "WHERE e.player = ? AND e.event_type = 'goal' GROUP BY m.season ORDER BY m.season",
        (db,),
    ).fetchall()
    # 이번 시즌에 뛰고 있는 선수인지 (골 기록이 늦어졌을 때 안내를 붙일지 정한다)
    active = conn.execute(
        "SELECT 1 FROM match_events e JOIN matches m ON m.match_id = e.match_id "
        "WHERE m.season = ? AND (e.player = ? OR e.assist_player = ?) LIMIT 1",
        (goal_coverage()["season"], db, db),
    ).fetchone() is not None
    best = max((g for _, g in by_season), default=0)
    best_seasons = [s for s, g in by_season if g == best] if best else []
    return {
        "goals": goals,
        "assists": assists,
        "by_season": [(s, g) for s, g in by_season],
        "seasons_scored": len(by_season),
        "best_goals": best,
        "best_seasons": best_seasons,
        "active": active,
    }


def _range_note(*stats: dict) -> str:
    """기록 기간 안내. 이번 시즌 선수인데 골 기록이 늦어졌으면 그 사실도 함께 알린다."""
    lag = goal_note() if any(st["active"] for st in stats) else ""
    return NOTE_RANGE + (f"\n\n{lag}" if lag else "")


def _sql_goals(db: str) -> str:
    return f"SELECT COUNT(*) AS goal_count FROM match_events WHERE player = {_quote(db)} AND event_type = 'goal'"


def _sql_assists(db: str) -> str:
    return f"SELECT COUNT(*) AS assist_count FROM match_events WHERE assist_player = {_quote(db)} AND event_type = 'goal'"


def _sql_seasons(db: str) -> str:
    return (
        "SELECT m.season, COUNT(*) AS goals FROM match_events e JOIN matches m ON m.match_id = e.match_id "
        f"WHERE e.player = {_quote(db)} AND e.event_type = 'goal' GROUP BY m.season ORDER BY m.season"
    )


def _base_result(kind: str, sql: str) -> dict:
    return {
        "sql": f"-- FAST PATH: {kind} (GPT 호출 없이 고정 SQL로 조회)\n{sql}",
        "columns": [],
        "rows": [],
        "answer": None,
        "answer_source": "db",
        "insight": None,
        "followups": [],
        "error": None,
        "error_code": None,
        "fast_path": kind,
        "card": None,
    }


# ---------------------------------------------------------------- 유형별 처리
def _single_player(question: str, ko: str, db: str) -> dict | None:
    q = _FIND.sub(" ", question)  # 이름 속 글자를 낱말로 읽지 않게 뺀다 (예: '은골로 캉테'의 '골')
    if _EXCLUDE.search(q):
        return None
    goal, assist = bool(_GOAL.search(q)), bool(_ASSIST.search(q))

    conn = _conn()
    try:
        st = _player_stats(conn, db)
    finally:
        conn.close()
    if not st:
        return None

    followups = [f"{ko} 시즌별 골 수", f"{ko} 어시스트는 몇 개야?"]

    # 시즌별 골
    if _SEASONS.search(q) and not assist:
        res = _base_result("seasons", _sql_seasons(db))
        res["columns"] = ["시즌", "골 수"]
        res["rows"] = [(_season_label(s), g) for s, g in st["by_season"]]
        res["answer"] = f"{ko} 선수의 시즌별 골 수입니다. 통산 {st['goals']}골입니다." + _range_note(st)
        res["card"] = _profile_card(ko, db, st, kind="seasons")
        res["insight"] = _best_note(st)
        res["followups"] = [f"{ko} 알려줘", f"{ko} 어시스트는 몇 개야?"]
        return res

    # 골 + 어시스트를 함께 물으면 프로필
    if goal and assist:
        return _profile(ko, db, st)

    if goal and _COUNT.search(q):
        res = _base_result("goals", _sql_goals(db))
        res["columns"], res["rows"] = ["goal_count"], [(st["goals"],)]
        res["answer"] = f"{ko} 선수의 프리미어리그 통산 득점은 {st['goals']}골입니다." + _range_note(st)
        res["followups"] = followups[:1] + [f"{ko} 알려줘"]
        return res

    if assist and _COUNT.search(q):
        res = _base_result("assists", _sql_assists(db))
        res["columns"], res["rows"] = ["assist_count"], [(st["assists"],)]
        res["answer"] = f"{ko} 선수의 프리미어리그 통산 어시스트는 {st['assists']}개입니다." + _range_note(st)
        res["followups"] = [f"{ko} 알려줘", followups[0]]
        return res

    if not goal and not assist and _PROFILE.search(q):
        return _profile(ko, db, st)

    return None


def _best_note(st: dict) -> str | None:
    if not st["best_seasons"]:
        return None
    labels = ", ".join(_season_label(s) for s in st["best_seasons"])
    return f"가장 많은 골을 넣은 시즌은 {labels} 시즌({st['best_goals']}골)입니다."


def _profile_card(ko: str, db: str, st: dict, kind: str = "profile") -> dict:
    return {
        "type": kind,
        "name_ko": ko,
        "name_en": db,
        "goals": st["goals"],
        "assists": st["assists"],
        "seasons_scored": st["seasons_scored"],
        "by_season": st["by_season"],
        "best_goals": st["best_goals"],
        "best_seasons": st["best_seasons"],
    }


def _profile(ko: str, db: str, st: dict) -> dict:
    sql = _sql_goals(db) + ";\n" + _sql_assists(db) + ";\n" + _sql_seasons(db)
    res = _base_result("profile", sql)
    res["columns"] = ["골", "어시스트", "골을 넣은 시즌 수"]
    res["rows"] = [(st["goals"], st["assists"], st["seasons_scored"])]
    res["answer"] = (
        f"{ko} 선수는 프리미어리그 통산 {st['goals']}골, {st['assists']}어시스트를 기록했고 "
        f"{st['seasons_scored']}개 시즌에서 골을 넣었습니다." + _range_note(st)
    )
    res["card"] = _profile_card(ko, db, st)
    res["insight"] = _best_note(st)
    res["followups"] = [f"{ko} 시즌별 골 수", f"{ko} 어시스트는 몇 개야?"]
    return res


def _compare(question: str, players: list[tuple[str, str, str]]) -> dict | None:
    if _EXCLUDE.search(_FIND.sub(" ", question)):
        return None
    conn = _conn()
    try:
        stats = [_player_stats(conn, db) for _, _, db in players]
    finally:
        conn.close()
    if not all(stats):
        return None
    (ka, _, da), (kb, _, db_) = [(p[1], p[0], p[2]) for p in players]
    sa, sb = stats

    sql = "-- 선수별 통산 기록\n" + ";\n".join(
        _sql_goals(d) + ";\n" + _sql_assists(d) + ";\n" + _sql_seasons(d) for d in (da, db_)
    )
    res = _base_result("compare", sql)
    res["columns"] = ["선수", "골", "어시스트", "골을 넣은 시즌 수", "한 시즌 최다 골"]
    res["rows"] = [
        (f"{ka} ({da})", sa["goals"], sa["assists"], sa["seasons_scored"], sa["best_goals"]),
        (f"{kb} ({db_})", sb["goals"], sb["assists"], sb["seasons_scored"], sb["best_goals"]),
    ]
    res["answer"] = (
        f"{ka} 선수는 {sa['goals']}골 {sa['assists']}어시스트, "
        f"{kb} 선수는 {sb['goals']}골 {sb['assists']}어시스트를 기록했습니다." + _range_note(sa, sb)
    )
    parts = []
    for label, key, unit in (("골", "goals", "골"), ("어시스트", "assists", "어시스트")):
        if sa[key] > sb[key]:
            parts.append(f"{label}은 {_josa(ka, '이', '가')} 더 많습니다")
        elif sa[key] < sb[key]:
            parts.append(f"{label}은 {_josa(kb, '이', '가')} 더 많습니다")
        else:
            parts.append(f"{label}은 같습니다")
    res["insight"] = ", ".join(parts) + ". 라임색이 더 큰 값입니다."
    res["card"] = {
        "type": "compare",
        "players": [
            {"name_ko": ka, "name_en": da, **{k: sa[k] for k in ("goals", "assists", "seasons_scored", "best_goals")}},
            {"name_ko": kb, "name_en": db_, **{k: sb[k] for k in ("goals", "assists", "seasons_scored", "best_goals")}},
        ],
    }
    res["followups"] = [f"{ka} 알려줘", f"{kb} 알려줘"]
    return res


def _h2h(question: str, teams: list[tuple[str, str, str]]) -> dict | None:
    if re.search(r"홈|원정|시즌|골|득점|선수|어시", question) or _PERIOD.search(question):
        return None
    (ka, _, da), (kb, _, db_) = [(t[1], t[0], t[2]) for t in teams]
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT date, home_team, away_team, home_score, away_score FROM matches "
            "WHERE ((home_team = ? AND away_team = ?) OR (home_team = ? AND away_team = ?)) "
            "AND home_score IS NOT NULL ORDER BY date DESC",
            (da, db_, db_, da),
        ).fetchall()
    finally:
        conn.close()
    if not rows:
        return None

    def tally(subset):
        w = d = l = gf = ga = 0
        for _, home, _, hs, as_ in subset:
            a_goals, b_goals = (hs, as_) if home == da else (as_, hs)
            gf, ga = gf + a_goals, ga + b_goals
            if a_goals > b_goals:
                w += 1
            elif a_goals == b_goals:
                d += 1
            else:
                l += 1
        return w, d, l, gf, ga

    w, d, l, gf, ga = tally(rows)
    rw, rd, rl, _, _ = tally(rows[:5])

    def name(db):
        return _TEAM_KO.get(db, db)

    recent = [
        {
            "date": r[0][:10],
            "home": name(r[1]),
            "away": name(r[2]),
            "hs": r[3],
            "as": r[4],
            "a_home": r[1] == da,
        }
        for r in rows[:5]
    ]
    sql = (
        "SELECT date, home_team, away_team, home_score, away_score FROM matches "
        f"WHERE ((home_team = {_quote(da)} AND away_team = {_quote(db_)}) "
        f"OR (home_team = {_quote(db_)} AND away_team = {_quote(da)})) "
        "AND home_score IS NOT NULL ORDER BY date DESC"
    )
    res = _base_result("h2h", sql)
    res["columns"] = ["날짜", "홈팀", "원정팀", "홈 득점", "원정 득점"]
    res["rows"] = [(r[0][:10], name(r[1]), name(r[2]), r[3], r[4]) for r in rows[:20]]
    res["answer"] = (
        f"{_josa(ka, '과', '와')} {_josa(kb, '은', '는')} {MATCH_SEASON_FROM} 시즌 이후 프리미어리그에서 {len(rows)}번 맞붙었습니다. "
        f"{ka} {w}승, {kb} {l}승, 무승부 {d}번이고, 득점은 {ka} {gf}골, {kb} {ga}골입니다."
        f"\n\n※ 데이터베이스에 수록된 {MATCH_SEASON_FROM} 시즌 이후 경기 결과 기준입니다."
    )
    res["insight"] = f"최근 {min(5, len(rows))}경기에서는 {ka} {rw}승 {rd}무 {rl}패입니다."
    res["card"] = {
        "type": "h2h",
        "a": ka,
        "b": kb,
        "a_en": da,
        "b_en": db_,
        "total": len(rows),
        "w": w,
        "d": d,
        "l": l,
        "gf": gf,
        "ga": ga,
        "recent": recent,
    }
    res["followups"] = [f"{_josa(ka, '과', '와')} {kb} 경기 결과 보여줘"]
    return res


# ---------------------------------------------------------------- 경기 일정·승부 예측
_PREDICT = re.compile(r"예측|이길까|이길\s?것|이길지|이길\s?확률|이겨|누가\s?이|승부|우세|전망|승률|질까|지겠")
# 앞으로의 경기를 묻는 것이 분명한 말. 이것 없이 '최근·시즌·승률'이 나오면 과거 기록 질문으로 본다
_FUTURE = re.compile(r"예측|이길까|이길\s?것|이길지|이길\s?확률|질까|지겠|다음\s?경기|앞으로")
# 이미 끝난 경기를 묻는 말 (예전에는 '최근 경기 누가 이겼어?'에 다음 경기 예측을 답했다)
_PAST_MATCH = re.compile(r"이겼|졌어|졌나|졌지|비겼|이긴|진\s?적|이겨\s?(?:본|봤)|지난|어제|마지막|역대|통산|전적|우승|강등|득점왕|승부차기")
_SCHED = re.compile(r"일정|다음\s?경기|예정|남은\s?경기|앞으로|다가오|이번\s?주(말)?\s?경기|경기\s?(언제|일정)|언제\s?경기|스케줄|fixture", re.I)
_PAST = re.compile(r"결과|지난|어제|했던|했어|넣었|기록|득점|골|어시|마지막|최근|언제였|이었|몇\s?(?:개|경기|번)")


def _fx_entry(model, kickoff, home, away):
    import predict as P

    hk, ak = _TEAM_KO.get(home, home), _TEAM_KO.get(away, away)
    pr = P.predict_match(model, home, away, hk, ak)
    pr.update(home_ko=hk, away_ko=ak, kickoff=P.kst_label(kickoff) if kickoff else "")
    return pr


def _fixtures_result(question, team=None, limit=10, rival=None):
    import predict as P

    model = P.current_model()
    fx = P.fixtures(team=team, limit=60 if rival else limit)
    if rival:  # 두 팀의 맞대결 일정만
        fx = [f for f in fx if rival in (f[1], f[2])][:limit]
    if not fx:
        return None
    entries = [_fx_entry(model, k, h, a) for k, h, a in fx]
    who = _TEAM_KO.get(team, team) if team else None
    if rival:
        who = f"{who}·{_TEAM_KO.get(rival, rival)} 맞대결"
    title = f"{who} 다음 경기" if who else "다가오는 경기"
    sql = ("SELECT date, home_team, away_team FROM matches WHERE home_score IS NULL AND date >= (지금) "
           + (f"AND (home_team = {_quote(team)} OR away_team = {_quote(team)}) " if team else "")
           + (f"AND (home_team = {_quote(rival)} OR away_team = {_quote(rival)}) " if rival else "")
           + f"ORDER BY date LIMIT {limit}\n-- 예측: predict.py (푸아송 모델, 최근 3년 경기)")
    res = _base_result("fixtures", sql)
    res["columns"] = ["한국 시각", "홈", "원정", "홈 승", "무", "원정 승", "예측"]
    res["rows"] = [(e["kickoff"], e["home_ko"], e["away_ko"], f"{e['p_home']:.0%}", f"{e['p_draw']:.0%}",
                    f"{e['p_away']:.0%}", e["verdict"]) for e in entries]
    first = entries[0]
    lead = f"{who}의 다음 경기 {len(entries)}개" if who else f"다가오는 프리미어리그 경기 {len(entries)}개"
    res["answer"] = (
        f"{lead}와 승부 예측입니다(한국 시각). 가장 가까운 경기는 {first['kickoff']} "
        f"{first['home_ko']} 대 {_euro(first['away_ko'])}, 예측은 '{first['verdict']}'입니다."
        "\n\n※ 예측은 과거 경기 결과로 계산한 확률이며 실제 결과와 다를 수 있습니다."
    )
    res["card"] = {"type": "fixtures", "title": title, "fixtures": entries}
    res["followups"] = ([f"{who} 다음 경기 예측해줘"] if who and not rival else
                        [f"{first['home_ko']} {first['away_ko']} 누가 이길까?"])
    return res


def _prediction_result(question, home, away):
    import predict as P

    model = P.current_model()
    nxt = [f for f in P.fixtures(team=home, limit=60) if away in (f[1], f[2])]
    kickoff = None
    if nxt:
        kickoff, home, away = nxt[0]
    e = _fx_entry(model, kickoff, home, away)
    e["form_home"], e["form_away"] = P.recent_form(home), P.recent_form(away)
    hs, as_ = e["likely_score"]
    when = f"{e['kickoff']} " if kickoff else "(일정에 없는 가상 대결, 앞 팀 홈 기준) "
    sql = (f"-- 승부 예측: predict.py 푸아송 모델 (최근 3년 경기, 최근일수록 크게 반영)\n"
           f"-- 대상: {home} (홈) vs {away} (원정)")
    res = _base_result("prediction", sql)
    res["columns"] = ["구분", e["home_ko"], "무승부", e["away_ko"]]
    res["rows"] = [("승리 확률", f"{e['p_home']:.0%}", f"{e['p_draw']:.0%}", f"{e['p_away']:.0%}"),
                   ("예상 득점", f"{e['xg_home']:.1f}", "", f"{e['xg_away']:.1f}")]
    res["answer"] = (
        f"{when}{e['home_ko']} 대 {e['away_ko']} 예측은 '{e['verdict']}'입니다. "
        f"{e['home_ko']} 승 {e['p_home']:.0%}, 무승부 {e['p_draw']:.0%}, {e['away_ko']} 승 {e['p_away']:.0%}이고 "
        f"가장 가능성 높은 스코어는 {hs}-{as_}입니다."
        "\n\n※ 과거 경기 결과로 계산한 확률이며 실제 결과와 다를 수 있습니다. 부상·이적 등은 반영하지 않습니다."
    )
    res["card"] = dict(e, type="prediction")
    res["followups"] = [f"{e['home_ko']} {e['away_ko']} 상대전적", f"{e['home_ko']} 다음 경기 일정"]
    return res


def _schedule_or_predict(q, teams, players):
    """앞으로의 경기 일정·승부 예측 질문이면 결과, 아니면 None."""
    pred, sched = bool(_PREDICT.search(q)), bool(_SCHED.search(q))
    if players or not (pred or sched) or season_codes(q):
        return None
    if not pred and _PAST.search(q):  # '다음 경기 결과'가 아니라 '지난 경기 결과' 같은 과거 질문
        return None
    if pred and _PAST_MATCH.search(q):
        return None
    if pred and re.search(r"최근|시즌|승률", q) and not _FUTURE.search(q):
        return None
    try:
        if len(teams) == 2 and pred:
            return _prediction_result(q, teams[0][2], teams[1][2])
        if len(teams) == 1 and pred and re.search(r"다음|이번|예측|이길|승부|전망", q):
            team = teams[0][2]
            import predict as P

            nxt = P.fixtures(team=team, limit=1)
            if nxt:
                k, h, a = nxt[0]
                return _prediction_result(q, h, a)
            return None
        if len(teams) == 2 and sched:
            return _fixtures_result(q, team=teams[0][2], limit=5, rival=teams[1][2])
        if len(teams) == 1 and sched:
            return _fixtures_result(q, team=teams[0][2], limit=5)
        if not teams and (sched or re.search(r"다음|이번\s?주|주말", q)):
            return _fixtures_result(q, limit=10)
    except Exception:
        return None  # 예측에 문제가 생기면 기존 GPT 경로로
    return None


# ---------------------------------------------------------------- 선수 티어
_TIER_TABLE_B_LIMIT = 30  # 전체 티어표에서 B티어는 위에서 이만큼만 칩으로 보여 준다


def _tier_method() -> str:
    import tiers as T

    parts = ", ".join(f"{label} {round(w * 100)}%" for _, label, w, _ in T.METRICS)
    return (f"티어는 2014-15 시즌 이후 공격포인트(골+도움) {T.MIN_POINTS}개 이상인 선수를 {parts}로 점수를 매겨 "
            "순위 상위 4%는 S, 15%까지 A, 40%까지 B, 나머지는 C로 나눈 것입니다.")


def _tier_note(period: bool) -> str:
    note = ("\n\n※ 출전 시간·수비 기록이 없어 공격 기여만 평가합니다. "
            "2014-15 시즌 이후 기록 기준입니다.")
    if period:
        note += " 티어는 시즌별이 아니라 전체 기간 기록으로 계산합니다."
    lag = goal_note()
    return note + (f"\n\n{lag}" if lag else "")


def _tier_row(p: dict) -> tuple:
    return (p["rank"], p["ko"], p["tier"], p["score"], p["goals"], p["assists"])


def _tier_chip(p: dict, hi: set) -> dict:
    return {"name": p["name"], "ko": p["ko"], "score": p["score"], "hi": p["name"] in hi}


def _tier_table(q: str, tiers_wanted: list[str], highlight: set, answer: str, period: bool) -> dict:
    import tiers as T

    data = T.load()
    rows_out, groups = [], []
    for t in tiers_wanted:
        members = T.by_tier(t)
        shown = members
        if len(tiers_wanted) > 1 and t == "B":
            shown = members[:_TIER_TABLE_B_LIMIT] + [p for p in members[_TIER_TABLE_B_LIMIT:] if p["name"] in highlight]
        groups.append({"tier": t, "range": T.TIER_RANGE[t], "count": data["counts"][t],
                       "players": [_tier_chip(p, highlight) for p in shown], "more": data["counts"][t] - len(shown)})
        rows_out.extend(_tier_row(p) for p in members)
    res = _base_result("tier_table", T.SOURCE_SQL)
    res["columns"] = ["순위", "선수", "티어", "점수", "골", "도움"]
    res["rows"] = rows_out
    res["answer"] = answer + "\n\n" + _tier_method() + _tier_note(period)
    res["card"] = {"type": "tier_table", "groups": groups, "total": data["total"],
                   "hidden_c": data["counts"]["C"] if "C" not in tiers_wanted else 0}
    hi_names = [data["by_name"][n]["ko"] for n in highlight if n in data["by_name"]]
    res["followups"] = ([f"{n} 티어 알려줘" for n in hi_names[:2]]
                        or [f"{data['players'][0]['ko']} 티어 알려줘", "A티어 선수 보여줘"])
    return res


def _tier_player(q: str, ko: str, db: str, period: bool) -> dict | None:
    import tiers as T

    p = T.player(db)
    if not p:
        pts = T.points(db)
        if not pts:
            return None  # DB에 기록이 없는 선수: 기존 경로가 이름 확인 안내를 한다
        res = _base_result("tier", T.SOURCE_SQL)
        res["columns"], res["rows"] = ["선수", "공격포인트"], [(ko, pts)]
        res["answer"] = (f"{ko} 선수는 2014-15 시즌 이후 공격포인트(골+도움)가 {pts}개라 "
                         f"티어 대상({T.MIN_POINTS}개 이상)이 아닙니다." + _tier_note(period))
        res["followups"] = [f"{ko} 알려줘", "티어표 보여줘"]
        return res
    data = T.load()
    res = _base_result("tier", T.SOURCE_SQL)
    res["columns"] = ["티어", "점수", "순위", "골", "도움", "최고 시즌 공격포인트", "시즌 평균 공격포인트"]
    res["rows"] = [(p["tier"], p["score"], p["rank"], p["goals"], p["assists"], p["peak"], round(p["avg"], 1))]
    strong = max(T.METRICS, key=lambda m: p["metrics"][m[0]])
    res["answer"] = (
        f"{ko} 선수는 **{p['tier']}티어**입니다. 종합 점수 {p['score']}점으로 "
        f"티어 대상 {data['total']}명 중 {p['rank']}위이고, 가장 높은 지표는 {strong[1]}({p['metrics'][strong[0]]}점)입니다."
        + ("\n\n" + _tier_method() if _TIER_HOW.search(q) else "") + _tier_note(period)
    )
    res["card"] = {
        "type": "tier", "name_ko": ko, "name_en": db, "team_ko": p["team_ko"], "tier": p["tier"],
        "score": p["score"], "rank": p["rank"], "total": data["total"],
        "metrics": [{"label": label, "weight": round(w * 100), "desc": desc, "value": p["metrics"][key]}
                    for key, label, w, desc in T.METRICS],
        "goals": p["goals"], "assists": p["assists"], "peak": p["peak"], "peak_season": p["peak_season"],
        "avg": round(p["avg"], 1), "by_season": p["by_season"],
    }
    res["followups"] = [f"{p['tier']}티어 선수 보여줘", f"{ko} 알려줘"]
    return res


def _tier_result(q: str, players: list, teams: list) -> dict | None:
    """티어 질문이면 결과, 아니면 None."""
    if teams or not _TIER.search(_FIND.sub(" ", q)):
        return None
    import tiers as T

    if not T.load()["total"]:
        return None
    period = bool(season_codes(q) or _PERIOD.search(q))
    if len(players) == 1:
        return _tier_player(q, players[0][1], players[0][2], period)
    letter = _TIER_LETTER.search(q)
    if players:
        found = [(ko, T.player(db)) for _, ko, db in players]
        parts = [f"{ko} {p['tier']}티어({p['score']}점, {p['rank']}위)" if p else f"{ko} 티어 대상 아님"
                 for ko, p in found]
        return _tier_table(q, ["S", "A", "B"], {db for _, _, db in players},
                           "티어 비교: " + ", ".join(parts) + "입니다.", period)
    if letter:
        t = letter.group(1).upper()
        members = T.by_tier(t)
        names = ", ".join(p["ko"] for p in members[:5])
        return _tier_table(q, [t], set(),
                           f"{t}티어는 {len(members)}명입니다. 점수가 높은 선수는 {names} 순입니다.", period)
    top = T.load()["players"][:5]
    return _tier_table(q, ["S", "A", "B"], set(),
                       "선수 티어표입니다. 1위부터 " + ", ".join(p["ko"] for p in top) + " 순입니다.", period)


# ---------------------------------------------------------------- 진입점
def try_fast_path(question: str) -> dict | None:
    """빠른 경로로 답할 수 있으면 결과 dict, 아니면 None(기존 GPT 경로로 진행)."""
    q = (question or "").strip()
    if not q:
        return None
    # 앞으로의 경기 일정·승부 예측 (기간 표현 검사보다 먼저: '이번 주 경기 일정' 같은 질문)
    ents0 = _entities(q)
    sched = _schedule_or_predict(q, [e for e in ents0 if e[0] == "team"], [e for e in ents0 if e[0] == "player"])
    if sched:
        return sched
    # 선수 티어 (기간 표현 검사보다 먼저: 티어는 전체 기간 기록으로 계산하고 그 사실을 안내한다)
    try:
        tier = _tier_result(q, [e for e in ents0 if e[0] == "player"], [e for e in ents0 if e[0] == "team"])
    except Exception:
        tier = None  # 티어 계산에 문제가 생기면 기존 경로로
    if tier:
        return tier
    # 기간 표현이 있거나 '시즌'이 '시즌별' 이외로 쓰였으면 기존 경로가 더 정확하다
    if season_codes(q) or _PERIOD.search(q):
        return None
    if re.search(r"시즌", q) and not _SEASONS.search(q):
        return None

    ents = _entities(q)
    players = [e for e in ents if e[0] == "player"]
    teams = [e for e in ents if e[0] == "team"]

    if len(players) == 1 and not teams:
        return _single_player(q, players[0][1], players[0][2])
    if len(players) == 2 and not teams and _COMPARE.search(q):
        return _compare(q, players)
    if len(teams) == 2 and not players and _H2H.search(q):
        return _h2h(q, teams)
    return None
