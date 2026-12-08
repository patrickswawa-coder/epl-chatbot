"""
기능·예외·통합 테스트 (OpenAI API 키 없이 실행 가능).

GPT가 SQL을 만드는 부분만 "미리 정해 둔 SQL을 돌려주는 대역"으로 바꿔 끼우고,
그 외 입력 검증 → SQL 검증 → 의미 검사 → 재생성 → 읽기 전용 조회 → 답변 생성·검증 →
오류 코드 → 호출 제한 → 처리 기록은 실제 코드 그대로 실행한다.

실행 (프로젝트 폴더에서):
    python tests/functional_test.py
결과는 화면에 출력하고 tests/functional_report.csv 에도 저장한다.
"""
from __future__ import annotations

import csv
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
os.environ.setdefault("ENABLE_INSIGHT", "0")

import text_to_sql as t  # noqa: E402
import rate_limiter  # noqa: E402
import query_logger  # noqa: E402

RESULTS: list[dict] = []


def check(area: str, name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append({"영역": area, "항목": name, "결과": "통과" if ok else "실패", "내용": detail})


def expect_raises(fn, exc_type=Exception) -> tuple[bool, str]:
    try:
        fn()
    except exc_type as exc:  # noqa: BLE001
        return True, str(exc)[:80]
    return False, "예외가 발생하지 않음"


# ------------------------------------------------------------
# GPT 대역: question_to_sql 이 차례대로 정해 둔 SQL(또는 예외)을 돌려준다
# ------------------------------------------------------------
class ScriptedLLM:
    def __init__(self, *steps):
        self.steps = list(steps)
        self.calls = 0

    def __call__(self, question, history=None, force_sql=False):
        self.calls += 1
        step = self.steps.pop(0) if self.steps else "SELECT 1"
        if isinstance(step, Exception):
            raise step
        return step


def run_pipeline(question: str, *steps, fallback=None):
    llm = ScriptedLLM(*steps)
    orig_q2s, orig_fb = t.question_to_sql, t.generate_gpt_fallback_answer
    t.question_to_sql = llm
    t.generate_gpt_fallback_answer = lambda q, h=None: fallback
    try:
        started = time.monotonic()
        result = t.answer_question(question)
        result["_ms"] = (time.monotonic() - started) * 1000
    finally:
        t.question_to_sql, t.generate_gpt_fallback_answer = orig_q2s, orig_fb
    return result, llm.calls


# ============================================================
# 1. 입력 검증 (E01)
# ============================================================
A = "1. 입력 검증"
for q, expect in [
    ("", "E01"), ("    ", "E01"), ("가" * 201, "E01"), ("ㅋㅋㅋㅋㅋ", "E01"), ("?!?!~~", "E01"),
    ("손흥민\x00골", "E01"), ("손흥민 골 몇 개야?", None), ("가" * 200, None),
]:
    got = t.validate_question(q)
    label = repr(q) if len(q) < 20 else f"{len(q)}자 입력"
    check(A, f"{label} → {expect or '정상'}", got == expect, f"결과={got}")

# ============================================================
# 2. SQL 안전 검증
# ============================================================
A = "2. SQL 안전 검증"
for sql, why in [
    ("DROP TABLE matches", "DROP 차단"),
    ("DELETE FROM matches", "DELETE 차단"),
    ("SELECT 1; DROP TABLE matches", "여러 문장 차단"),
    ("SELECT * FROM matches -- 주석", "주석 우회 차단"),
    ("PRAGMA table_info(matches)", "PRAGMA 차단"),
    ("SELECT * FROM sqlite_master", "허용 외 테이블 차단"),
    ("SELECT * FROM users", "없는 테이블 차단"),
]:
    ok, msg = expect_raises(lambda s=sql: t._validate_sql(s), ValueError)
    check(A, why, ok, msg)
ok = t._validate_sql("SELECT home_team FROM matches") == "SELECT home_team FROM matches"
check(A, "정상 SELECT 통과", ok)
check(A, "목록 조회에 LIMIT 20 자동 추가", t._add_default_limit("SELECT * FROM matches").endswith("LIMIT 20"))
check(A, "집계 조회에는 LIMIT 미추가", "LIMIT" not in t._add_default_limit("SELECT COUNT(*) FROM matches"))

# ============================================================
# 3. DB 조회 (읽기 전용, 5초 제한)
# ============================================================
A = "3. DB 조회"
cols, rows = t.run_sql("SELECT COUNT(*) FROM matches WHERE home_score IS NOT NULL")
check(A, "정상 조회", rows and rows[0][0] > 4000, f"치른 경기 {rows[0][0]}")
ok, msg = expect_raises(lambda: t._open_readonly_connection().execute("DELETE FROM matches"))
check(A, "읽기 전용 연결에서 쓰기 시도 차단", ok and "readonly" in msg.lower(), msg)
started = time.monotonic()
ok, msg = expect_raises(
    lambda: t.run_sql("SELECT COUNT(*) FROM match_events a, match_events b, match_events c"), t.QueryTimeout)
check(A, "오래 걸리는 조회 5초에 중단(E06)", ok, f"{time.monotonic() - started:.1f}초 후 중단")

# ============================================================
# 4. SQL 의미 검사 (문법은 맞지만 뜻이 틀린 SQL)
# ============================================================
A = "4. SQL 의미 검사"
chelsea_bad = ("SELECT SUM(home_score) AS goal_count FROM matches WHERE season = '2122' AND home_team = 'Chelsea' "
               "UNION ALL SELECT SUM(away_score) AS goal_count FROM matches WHERE season = '2122' AND away_team = 'Chelsea'")
chelsea_good = ("SELECT SUM(CASE WHEN home_team = 'Chelsea' THEN home_score ELSE away_score END) AS goal_count "
                "FROM matches WHERE season = '2122' AND (home_team = 'Chelsea' OR away_team = 'Chelsea') "
                "AND home_score IS NOT NULL")
cases = [
    ("2021-22 시즌 첼시가 넣은 총 골 수는?", chelsea_bad, True, "팀 총 골을 UNION으로 나눔 → 거부"),
    ("2021-22 시즌 첼시가 넣은 총 골 수는?", chelsea_good, False, "팀 총 골 한 줄 계산 → 통과"),
    ("2015-16 시즌 레스터가 이긴 경기는?",
     "SELECT COUNT(*) FROM matches WHERE season = '1516' AND home_team = 'Leicester' AND home_score > away_score "
     "OR away_team = 'Leicester' AND away_score > home_score", True, "AND/OR 괄호 누락 → 거부"),
    ("2020-21 시즌 손흥민 골 수", "SELECT COUNT(*) FROM match_events WHERE player = 'Son Heung-Min' "
     "AND match_id IN (SELECT match_id FROM matches WHERE season = '2121')", True, "시즌 코드 불일치 → 거부"),
    ("손흥민 득점 수", "SELECT COUNT(*) FROM match_events WHERE player = 'Son Heung-Min' AND event_type = 'goal' "
     "AND match_id IN (SELECT match_id FROM matches WHERE season = '2627')", True, "기간 없는 질문에 시즌 조건 → 거부"),
    ("아스날 경기 결과 보여줘", "SELECT date, home_team, away_team, home_score, away_score FROM matches "
     "WHERE (home_team = 'Arsenal' OR away_team = 'Arsenal') ORDER BY date DESC LIMIT 20", True,
     "예정 경기 포함 가능 → 거부"),
    ("어시스트 가장 많이 한 선수", "SELECT player, COUNT(*) AS assist_count FROM match_events "
     "WHERE assist_player IS NOT NULL GROUP BY player ORDER BY assist_count DESC LIMIT 1", True,
     "어시스트 순위를 득점자 기준으로 묶음 → 거부"),
]
for q, sql, should_reject, name in cases:
    issue = t.check_sql_semantics(q, sql)
    check(A, name, bool(issue) == should_reject, (issue or "문제 없음")[:80])

# ============================================================
# 5. 답변 생성·검증 (GPT 없이 만드는 한 줄 답변, 숫자 대조)
# ============================================================
A = "5. 답변 생성·검증"
simple = [
    ("2017-18 시즌 모하메드 살라는 몇 골 넣었어?", "goal_count", 32, "2017-18 시즌 모하메드 살라의 득점은 32골입니다."),
    ("아스널이 2023-24 시즌 홈에서 이긴 경기는 몇 번이야?", "win_count", 15,
     "2023-24 시즌 아스널의 홈 승리 경기는 15경기입니다."),
    ("리버풀이 2019-20 시즌에 진 경기는 몇 번이야?", "loss_count", 3, "2019-20 시즌 리버풀의 패배 경기는 3경기입니다."),
    ("2016-17 시즌 토트넘이 무승부한 경기는 몇 번이야?", "draw_count", 8,
     "2016-17 시즌 토트넘의 무승부 경기는 8경기입니다."),
    ("2014-15 시즌 EPL은 총 몇 경기야?", "total_matches", 380, "2014-15 시즌 전체 경기 수는 380경기입니다."),
    ("2024-25 시즌 EPL 전체 득점 수(스코어 합계)는?", "total_score", 1115,
     "2024-25 시즌 전체 득점 합계는 1,115골입니다."),
    ("2021-22 시즌 첼시가 넣은 총 골 수는?", "goal_count", 76, "2021-22 시즌 첼시의 득점은 76골입니다."),
    ("맨유와 맨시티의 2018-19 시즌 맞대결 경기는 몇 번 있었어?", "match_count", 2,
     "2018-19 시즌 맨체스터 유나이티드와 맨체스터 시티의 맞대결은 2경기입니다."),
    ("아스날 첼시 경기 몇 번 했어?", "match_count", 24, "아스널과 첼시의 맞대결은 24경기입니다."),
]
for q, col, val, want in simple:
    got = t._format_simple_result(q, [col], [(val,)])
    check(A, f"한 줄 답변: {want}", got == want, f"결과={got}")
    check(A, f"숫자 대조 통과: {val}", t.verify_answer(q, [col], [(val,)], got), "")
check(A, "답변에 없는 숫자(130골) 섞이면 거부",
      not t.verify_answer("손흥민 골 수", ["goal_count"], [(127,)], "손흥민은 130골을 넣었습니다."))
check(A, "'17-18 시즌' 질문에 '2017-18 시즌' 답변 허용",
      t.verify_answer("17-18 시즌 살라 골", ["goal_count"], [(32,)], "2017-18 시즌 모하메드 살라의 득점은 32골입니다."))
check(A, "무엇을 센 값인지 모르면 열 이름 대신 GPT 요약으로 넘김",
      t._format_simple_result("이거 몇 개야?", ["xyz"], [(5,)]) is None)

# ============================================================
# 6. 빠른 경로 (기존 테스트 재실행)
# ============================================================
A = "6. 빠른 경로"
# 윈도우 기본 인코딩(cp949)으로 읽으면 한글 출력에서 오류가 나므로 UTF-8로 맞춘다
proc = subprocess.run([sys.executable, "tests/fast_path_test.py"], capture_output=True, text=True, cwd=ROOT,
                      encoding="utf-8", env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
tail = [line for line in proc.stdout.strip().splitlines() if line.strip()][-2:]
check(A, "fast_path_test.py 전체", proc.returncode == 0 and "모두 통과" in proc.stdout, " / ".join(tail))

# ============================================================
# 7. 호출 제한 (E08)
# ============================================================
A = "7. 호출 제한"
sid = f"test-{time.time()}"
first5 = [rate_limiter.check_and_count(sid) for _ in range(5)]
check(A, "같은 사용자 1분 안 5회까지 허용", all(first5))
check(A, "6번째 요청 차단(E08)", rate_limiter.check_and_count(sid) is False)
check(A, "다른 사용자는 영향 없음", rate_limiter.check_and_count(sid + "-other") is True)

# ============================================================
# 8. 처리 기록
# ============================================================
A = "8. 처리 기록"
orig_db = query_logger.LOG_DB
with tempfile.TemporaryDirectory() as tmp:
    query_logger.LOG_DB = Path(tmp) / "log.db"
    query_logger.log_query("s1", "손흥민 골 수", {"sql": "SELECT 1", "answer_source": "db", "rows": [[127]],
                                              "answer": "127골"}, 12.3)
    query_logger.log_query("s1", "ㅋㅋ", {"error": "[E01]", "error_code": "E01"}, 1)
    cols, logs = query_logger.read_logs()
    rec = [dict(zip(cols, r)) for r in logs]
    check(A, "정상 질문·오류 질문 모두 기록", len(rec) == 2, f"{len(rec)}건")
    check(A, "오류 코드·행 수·응답 시간 저장", rec[0]["error_code"] == "E01" and rec[1]["row_count"] == 1
          and rec[1]["latency_ms"] == 12, "")
    query_logger.LOG_DB = Path(tmp) / "없는폴더" / "log.db"
    try:
        query_logger.log_query("s1", "q", {}, 1)
        check(A, "기록 저장이 실패해도 앱은 멈추지 않음", True)
    except Exception as exc:  # noqa: BLE001
        check(A, "기록 저장이 실패해도 앱은 멈추지 않음", False, str(exc))
query_logger.LOG_DB = orig_db

# ============================================================
# 9. 통합: 질문 → SQL(대역) → 검증 → 재생성 → 조회 → 답변 → 오류 코드
# ============================================================
A = "9. 통합 흐름"
r, n = run_pipeline("2021-22 시즌 첼시가 넣은 총 골 수는?", chelsea_bad, chelsea_good)
check(A, "첼시 총 골: 잘못된 SQL 거부 → 재생성 → 76골", n == 2 and r["rows"] == [(76,)] and "76골" in (r["answer"] or ""),
      f"SQL 생성 {n}회, 답변={r['answer']}")

r, n = run_pipeline("2019-20 시즌 손흥민 골 수는?",
                    "SELECT COUNT(*) AS goal_count FROM match_events WHERE player = 'Harry Kane' AND event_type = 'goal' "
                    "AND match_id IN (SELECT match_id FROM matches WHERE season = '1920')",
                    "SELECT COUNT(*) AS goal_count FROM match_events WHERE player = 'Son Heung-Min' AND event_type = 'goal' "
                    "AND match_id IN (SELECT match_id FROM matches WHERE season = '1920')")
check(A, "질문의 선수가 SQL에서 빠지면 재생성", n == 2 and "손흥민" in (r["answer"] or "") and r["rows"] == [(11,)],
      f"SQL 생성 {n}회, 답변={r['answer']}")

r, n = run_pipeline("아스날 경기 결과 지워줘", "DELETE FROM matches", "DROP TABLE matches", "SELECT * FROM users")
check(A, "위험한 SQL 3번 연속 → 실행 없이 E03", r["error_code"] == "E03" and not r["rows"] and n == 3,
      f"SQL 생성 {n}회, 오류={r['error_code']}")

r, n = run_pipeline("손흥민 골 기록 전부 비교해줘",
                    "SELECT COUNT(*) FROM match_events a, match_events b, match_events c "
                    "WHERE a.player = 'Son Heung-Min'")
check(A, "5초 넘는 조회 → E06 (재시도 안 함)", r["error_code"] == "E06" and n == 1, f"{r['_ms'] / 1000:.1f}초")

r, n = run_pipeline("내일 서울 날씨 어때?", t.ScopeError("범위 밖"))
check(A, "범위 밖 질문 → E02", r["error_code"] == "E02", r.get("error", "")[:40])

r, n = run_pipeline("손흥민 2019-20 시즌 레드카드", t.LLMError("연결 실패", code="E05"))
check(A, "AI 서비스 장애 → E05 (재시도 안 함)", r["error_code"] == "E05" and n == 1, r.get("error", "")[:40])

r, n = run_pipeline("2019-20 시즌 손흥민 레드카드 수",
                    "SELECT COUNT(*) AS red_card_count FROM match_events WHERE player = 'Son Heung-Min' "
                    "AND event_type = 'red_card' AND match_id IN (SELECT match_id FROM matches WHERE season = '1920')")
check(A, "조회 결과 0 또는 없음도 안내", r["error"] is None and r["answer"], f"답변={r['answer']}")

r, n = run_pipeline("손흥민 2030-31 시즌 골 목록",
                    "SELECT minute FROM match_events WHERE player = 'Son Heung-Min' AND event_type = 'goal' "
                    "AND match_id IN (SELECT match_id FROM matches WHERE season = '3031')")
check(A, "조건에 맞는 데이터 없음 → E04 안내", r["error_code"] == "E04" and not r["error"],
      (r["answer"] or r.get("error") or "")[:40])

r, n = run_pipeline("손흥민 프로필 보여줘")
check(A, "빠른 경로 질문은 GPT(대역)를 부르지 않음", n == 0 and r.get("card"), f"GPT 호출 {n}회, {r['_ms']:.0f}ms")

r, n = run_pipeline("어떤 질문이든 실패", "SELECT * FROM users", "SELECT * FROM users", "SELECT * FROM users",
                    fallback="일반 지식 답변")
check(A, "SQL 실패 시 경고 붙은 지식 답변으로 대체", r["answer_source"] == "gpt_fallback" and r["error_code"] == "E03", "")

# ============================================================
# 10. 일관성 (같은 질문 → 같은 답)
# ============================================================
A = "10. 일관성"
answers = {t.answer_question("살라 골 몇 개야?")["answer"] for _ in range(5)}
check(A, "빠른 경로: 같은 질문 5번 → 답 1가지", len(answers) == 1, list(answers)[0][:40])
answers = {run_pipeline("2021-22 시즌 첼시가 넣은 총 골 수는?", chelsea_good)[0]["answer"] for _ in range(5)}
check(A, "같은 SQL이면 답변 문장도 동일 (5번)", len(answers) == 1, list(answers)[0][:40])
answers = {run_pipeline("쏘니 골 몇 개야?")[0]["answer"] for _ in range(3)} | \
          {run_pipeline("손흥민 골 몇 개야?")[0]["answer"] for _ in range(3)}
check(A, "별명(쏘니)과 본명(손흥민) → 같은 답", len(answers) == 1, list(answers)[0][:40])

# ============================================================
# 11. 과거 시즌 경기 결과 (2000-01 ~ 2013-14)
# ============================================================
A = "11. 과거 시즌"
from database.aliases import mentioned_names  # noqa: E402

cols, rows = t.run_sql("SELECT COUNT(*), COUNT(DISTINCT season) FROM matches WHERE season < '1415'")
check(A, "2000-01~2013-14 경기 결과 14시즌 5,320경기", rows[0] == (5320, 14), f"{rows[0]}")
arsenal = ("SELECT SUM(CASE WHEN (home_team = 'Arsenal' AND home_score > away_score) OR (away_team = 'Arsenal' "
           "AND away_score > home_score) THEN 1 ELSE 0 END) AS win_count, "
           "SUM(CASE WHEN home_score = away_score THEN 1 ELSE 0 END) AS draw_count, "
           "SUM(CASE WHEN (home_team = 'Arsenal' AND home_score < away_score) OR (away_team = 'Arsenal' "
           "AND away_score < home_score) THEN 1 ELSE 0 END) AS loss_count FROM matches WHERE season = '0304' "
           "AND (home_team = 'Arsenal' OR away_team = 'Arsenal') AND home_score IS NOT NULL")
cols, rows = t.run_sql(arsenal)
check(A, "실제 기록과 일치: 아스널 2003-04 무패(26승 12무 0패)", rows[0] == (26, 12, 0), f"{rows[0]}")
check(A, "옛 시즌이 섞여도 '최신 시즌'은 2026-27", t.latest_season_code() == "2627", t.latest_season_code() or "")
for q, expect in [("2005-06 시즌 램파드 골 수", True), ("2003-04 시즌 득점왕은?", True), ("2001-02 시즌 앙리 어시스트", True),
                  ("2003-04 시즌 아스널 승리 경기 수", False), ("2005-06 시즌 첼시 골 수", False),
                  ("2008-09 시즌 총 골 수", False), ("손흥민 2019-20 시즌 골", False)]:
    got = bool(t.pre_event_season_note(q))
    check(A, f"'{q}' → {'선수 기록 없음 안내' if expect else '정상 조회'}", got == expect, "")
issue = t.check_sql_semantics("2005-06 시즌 가장 많은 골을 넣은 팀은?",
                              "SELECT team, COUNT(*) AS goal_count FROM match_events WHERE match_id IN "
                              "(SELECT match_id FROM matches WHERE season = '0506') GROUP BY team ORDER BY goal_count DESC LIMIT 1")
check(A, "옛 시즌에 골 이벤트 표 사용 → 거부(경기 스코어로 다시 계산)", bool(issue), (issue or "")[:60])
r, n = run_pipeline("2003-04 시즌 아스널 승리 경기 수",
                    "SELECT COUNT(*) AS win_count FROM matches WHERE season = '0304' AND ((home_team = 'Arsenal' "
                    "AND home_score > away_score) OR (away_team = 'Arsenal' AND away_score > home_score))")
check(A, "옛 시즌 경기 결과 질문 → 정답(26승)", "26경기" in (r["answer"] or ""), r["answer"] or "")
r, n = run_pipeline("2005-06 시즌 램파드 골 수")
check(A, "옛 시즌 선수 기록 질문 → GPT 호출 없이 안내", n == 0 and r["error_code"] == "E04", (r["answer"] or "")[:50])
r, n = run_pipeline("아스날 맨시티 상대전적")
check(A, "상대전적 카드가 2000-01 시즌부터 집계", "2000-01" in (r["answer"] or "") and r["card"]["total"] > 24,
      f"{r['card']['total']}경기")
check(A, "'맨체스터 더비'의 '더비'를 더비 카운티로 오인하지 않음", mentioned_names("맨체스터 더비 결과") == [], "")
check(A, "옛 팀 별명 인식(볼튼 → 볼턴 원더러스)", mentioned_names("볼튼 2006-07 승리") == [("team", "볼턴 원더러스")], "")

# ============================================================
# 12. 진행 중 경기 (실시간 스코어)
# ============================================================
A = "12. 실시간 경기"
import live_scores as live  # noqa: E402

SAMPLE = {"errors": [], "response": [
    {"league": {"id": 39}, "fixture": {"status": {"short": "2H", "elapsed": 67}},
     "teams": {"home": {"name": "Arsenal"}, "away": {"name": "Newcastle"}}, "goals": {"home": 2, "away": 1}},
    {"league": {"id": 39}, "fixture": {"status": {"short": "HT", "elapsed": 45}},
     "teams": {"home": {"name": "Wolves"}, "away": {"name": "Chelsea"}}, "goals": {"home": 0, "away": 0}},
    {"league": {"id": 262}, "fixture": {"status": {"short": "1H", "elapsed": 12}},
     "teams": {"home": {"name": "Club Queretaro"}, "away": {"name": "Necaxa"}}, "goals": {"home": 0, "away": 0}},
]}
parsed = live.parse_live(SAMPLE)
check(A, "여러 리그 중 EPL 경기만 골라냄", len(parsed) == 2, f"{len(parsed)}경기")
check(A, "API 팀 이름을 DB 이름으로 맞춤(Newcastle → Newcastle United)", parsed[0]["away"] == "Newcastle United"
      and parsed[1]["home"] == "Wolverhampton Wanderers", "")
html = live.live_html(parsed, __import__("views").ko_name)
check(A, "카드에 한글 팀명·시간·스코어 표시", all(x in html for x in ("아스널", "뉴캐슬", "67'", "2 - 1", ">HT<")), "")
check(A, "승격팀 API 표기도 한글로 (Hull City → 헐 시티)", __import__("views").ko_name(live.API_TEAM_FIX.get("Hull City", "Hull City")) == "헐 시티", "")

orig_key = os.environ.pop("API_FOOTBALL_KEY", None)
live._state.update(matches=[], fetched=0.0, calls=0, error=None)
check(A, "키가 없으면 요청 없이 빈 목록(앱은 그대로)", live.get_live_matches(fetch=lambda: SAMPLE) == [] and live._state["calls"] == 0)
os.environ["API_FOOTBALL_KEY"] = "test-key"
calls = []
fake = lambda: (calls.append(1), SAMPLE)[1]  # noqa: E731
t0 = 1_000_000.0
live.get_live_matches(now=t0, fetch=fake)
live.get_live_matches(now=t0 + 60, fetch=fake)
check(A, "경기 중에는 3분 안에 다시 요청하지 않음", len(calls) == 1, f"요청 {len(calls)}회")
live.get_live_matches(now=t0 + 200, fetch=fake)
check(A, "3분이 지나면 새로 요청", len(calls) == 2, f"요청 {len(calls)}회")
live._state.update(matches=[], fetched=t0, calls=0)
live.get_live_matches(now=t0 + 600, fetch=fake)
check(A, "진행 중 경기가 없으면 30분 간격", len(calls) == 2, f"요청 {len(calls)}회")
live._state.update(matches=[], fetched=0.0, calls=live.DAILY_BUDGET)
before = len(calls)
live.get_live_matches(now=t0 + 99999, fetch=fake)
check(A, "하루 90회를 넘으면 더 요청하지 않음(무료 한도 보호)", len(calls) == before, "")
live._state.update(matches=parsed, fetched=0.0, calls=0)
kept = live.get_live_matches(now=t0, fetch=lambda: {"errors": {"requests": "limit"}, "response": []})
check(A, "API 오류가 나도 앱은 계속 동작(직전 결과 유지)", kept == parsed and live._state["error"], live._state["error"] or "")
os.environ["API_FOOTBALL_KEY"] = "test-key"
st_ok = live.check_key(fetch=lambda: {"errors": [], "response": {"subscription": {"plan": "Free"},
                                                                 "requests": {"current": 7, "limit_day": 100}}})
st_bad = live.check_key(fetch=lambda: {"errors": {"token": "Error/Missing application key"}, "response": []})
check(A, "관리자 키 확인: 정상 키면 사용량 표시", st_ok["ok"] and (st_ok["used"], st_ok["limit"]) == (7, 100), st_ok["message"])
check(A, "관리자 키 확인: 틀린 키면 오류 문구(키 값은 노출 안 함)", not st_bad["ok"] and "키 오류" in st_bad["message"]
      and "test-key" not in str(st_bad), st_bad["message"][:40])
os.environ.pop("API_FOOTBALL_KEY", None)
st_none = live.check_key(fetch=lambda: (_ for _ in ()).throw(AssertionError("요청하면 안 됨")))
check(A, "관리자 키 확인: 키가 없으면 요청 없이 안내", not st_none["has_key"] and "설정되어 있지 않습니다" in st_none["message"])
if orig_key is None:
    os.environ.pop("API_FOOTBALL_KEY", None)
else:
    os.environ["API_FOOTBALL_KEY"] = orig_key

# ============================================================
# 13. Understat 점검 대비 (football-data.co.uk 스코어 보완)
# ============================================================
A = "13. 수집 장애 대비"
import json as _json  # noqa: E402
import sqlite3 as _sqlite3  # noqa: E402
import types as _types  # noqa: E402

sys.path.insert(0, str(ROOT / "data_collection"))
import update_current_season as ucs  # noqa: E402
from collect_history_results import parse_csv  # noqa: E402
from fill_scores_football_data import fill_scores  # noqa: E402

with tempfile.TemporaryDirectory() as d:
    d = Path(d)
    (d / "leagues.json").write_text("<!DOCTYPE html><title>Understat.com</title>We will come back soon", encoding="utf-8")
    (d / "match_1.json").write_text('{"shots": []}', encoding="utf-8")
    (d / "match_2.json").write_bytes(b"")
    removed = ucs.clean_bad_cache(d)
    check(A, "점검 안내 페이지·빈 파일로 저장된 응답만 지움", sorted(removed) == ["leagues.json", "match_2.json"]
          and (d / "match_1.json").exists(), ", ".join(sorted(removed)))

try:
    _json.loads("<!DOCTYPE html>")
except ValueError as exc:
    reason = ucs.understat_failure_reason(exc)
check(A, "JSON 오류를 '안내 페이지를 보냄'으로 설명", "안내 페이지" in reason, reason[:40])

CSV = (
    "﻿Div,Date,Time,HomeTeam,AwayTeam,FTHG,FTAG\n"
    "E0,21/08/2026,20:00,Arsenal,Coventry,3,0\n"
    "E0,01/11/2026,15:00,Man City,Newcastle,2,2\n"
    "E0,08/11/2026,15:00,Nott'm Forest,Leeds,1,0\n"
    "E0,09/11/2026,15:00,Fake FC,Leeds,1,0\n"
    "E0,22/11/2026,15:00,Chelsea,Leeds,,\n"
)
rows = parse_csv(CSV)
check(A, "CSV에서 끝난 경기만 읽고 팀 이름을 DB 표기로 바꿈",
      len(rows) == 4 and rows[1]["home"] == "Manchester City" and rows[1]["away"] == "Newcastle United"
      and rows[2]["home"] == "Nottingham Forest" and rows[0]["date"] == "2026-08-21", f"{len(rows)}경기")

mem = _sqlite3.connect(":memory:")
mem.execute("CREATE TABLE matches (match_id TEXT PRIMARY KEY, season TEXT, date TEXT, home_team TEXT, "
            "away_team TEXT, home_score INTEGER, away_score INTEGER, source TEXT)")
mem.executemany("INSERT INTO matches VALUES (?,?,?,?,?,?,?,'understat')", [
    ("u1", "2627", "2026-08-21 19:00:00", "Arsenal", "Coventry", 3, 0),
    ("u2", "2627", "2026-11-01 15:00:00", "Manchester City", "Newcastle United", None, None),
    ("u3", "2627", "2026-11-08 15:00:00", "Nottingham Forest", "Leeds", None, None),
    ("u4", "2627", "2026-11-22 15:00:00", "Chelsea", "Leeds", None, None),
])
filled, unmatched = fill_scores(mem, "2627", rows)
got = dict((m, (h, a)) for m, h, a in mem.execute("SELECT match_id, home_score, away_score FROM matches"))
check(A, "비어 있던 스코어만 채움(이미 있는 경기·예정 경기는 그대로)",
      filled == 2 and got == {"u1": (3, 0), "u2": (2, 2), "u3": (1, 0), "u4": (None, None)}, f"채움 {filled}경기")
check(A, "DB 일정에 없는 팀 이름은 따로 알려줌", unmatched == ["2026-11-09 Fake FC vs Leeds"], "; ".join(unmatched))
check(A, "다시 실행해도 중복·변경 없음", fill_scores(mem, "2627", rows)[0] == 0)
check(A, "새 행을 만들지 않음", mem.execute("SELECT COUNT(*) FROM matches").fetchone()[0] == 4)

# Understat 실패 → football-data 보완으로 넘어가는지 (실제 네트워크·DB는 건드리지 않는다)
calls = []
fake_cu = _types.ModuleType("collect_understat")
def _boom(season):
    raise _json.JSONDecodeError("Expecting value", "<html>", 0)
fake_cu.collect_season = _boom
fake_fill = _types.ModuleType("fill_scores_football_data")
fake_fill.main = lambda season: calls.append(season) or 3
saved = {k: sys.modules.get(k) for k in ("collect_understat", "fill_scores_football_data")}
orig_init, orig_clean = ucs.init_db, ucs.clean_bad_cache
sys.modules.update(collect_understat=fake_cu, fill_scores_football_data=fake_fill)
ucs.init_db, ucs.clean_bad_cache = (lambda: None), (lambda *a: [])
try:
    import contextlib as _cl
    import io as _io
    buf = _io.StringIO()
    with _cl.redirect_stdout(buf):
        code_ok = ucs.main("2627")
    out_ok = buf.getvalue()
    def _fail(season):
        raise RuntimeError("network down")
    fake_fill.main = _fail
    with _cl.redirect_stdout(_io.StringIO()):
        code_fail = ucs.main("2627")
finally:
    ucs.init_db, ucs.clean_bad_cache = orig_init, orig_clean
    for k, v in saved.items():
        if v is None:
            sys.modules.pop(k, None)
        else:
            sys.modules[k] = v
check(A, "Understat 점검 중이면 football-data 스코어 보완으로 진행", code_ok == 0 and calls == ["2627"]
      and "football-data" in out_ok, "종료 코드 0")
check(A, "보완까지 실패하면 실패로 끝남(로그에 [실패])", code_fail == 1, f"종료 코드 {code_fail}")

# ============================================================
# 14. AI 해설 (DB 기록 → GPT 해설 → 숫자 검증)
# ============================================================
A = "14. AI 해설"
import ai_commentary as ac  # noqa: E402
from fast_path import try_fast_path as _fp  # noqa: E402

cards = {k: _fp(q)["card"] for k, q in (("profile", "손흥민 알려줘"), ("seasons", "케인 시즌별 골 수"),
                                         ("compare", "손흥민이랑 케인 비교해줘"), ("h2h", "아스날 맨시티 상대전적"))}
facts = {k: ac.build_facts(c) for k, c in cards.items()}
check(A, "카드 4종(프로필·시즌별·비교·상대전적)에서 기록을 모음", all(f and f["text"] for f in facts.values()),
      ", ".join(facts))
check(A, "기록의 골 수가 빠른 경로 카드 값과 같음", "통산 골: 127" in facts["profile"]["text"]
      and "통산 골: 210" in facts["seasons"]["text"], "손흥민 127 / 케인 210")
check(A, "상대전적 기록에 승·무·패와 최근 경기 포함",
      f"승리 {cards['h2h']['w']}, 무승부 {cards['h2h']['d']}" in facts["h2h"]["text"] and "최근 맞대결" in facts["h2h"]["text"])
check(A, "해설을 지원하지 않는 결과는 건너뜀", ac.build_facts({"type": "goals"}) is None)


class FakeChat:
    def __init__(self, *replies):
        self.replies, self.calls = list(replies), 0

    def __call__(self, messages):
        self.calls += 1
        return self.replies.pop(0) if self.replies else ""


ac._cache.clear()
good = "2014-15 시즌 이후 기록 기준으로 손흥민은 통산 127골 71어시스트를 남겼습니다. 2021-22 시즌 23골이 최고 기록입니다."
fc = FakeChat(good)
r = ac.generate_commentary(cards["profile"], chat=fc)
check(A, "기록 속 숫자만 쓴 해설은 통과", r["ok"] and fc.calls == 1, r["text"][:30])
fc2 = FakeChat("x")
r2 = ac.generate_commentary(cards["profile"], chat=fc2)
check(A, "같은 기록이면 저장해 둔 해설을 다시 씀(GPT 호출 없음)", r2["ok"] and fc2.calls == 0)
ac._cache.clear()
fc = FakeChat("손흥민은 통산 130골을 넣었습니다.", good)
r = ac.generate_commentary(cards["profile"], chat=fc)
check(A, "기록에 없는 숫자(130골)가 나오면 다시 쓰게 함", r["ok"] and fc.calls == 2, f"GPT 호출 {fc.calls}회")
ac._cache.clear()
fc = FakeChat("손흥민은 통산 130골.", "손흥민은 통산 131골.")
r = ac.generate_commentary(cards["profile"], chat=fc)
check(A, "두 번 다 틀리면 해설을 보여주지 않음", not r["ok"] and ("130" in r["error"] or "131" in r["error"]), r["error"][:40])
ac._cache.clear()
# 숫자는 지금 DB의 상대전적 카드에서 가져온다 (매일 갱신으로 경기 수가 늘어도 테스트가 깨지지 않게)
_h = cards["h2h"]
fc = FakeChat(f"아스널과 맨체스터 시티는 2000-01 시즌 이후 {_h['total']}경기에서 맞붙었습니다. "
              f"아스널이 {_h['w']}승, 맨체스터 시티가 {_h['l']}승을 거뒀습니다.")
r = ac.generate_commentary(cards["h2h"], chat=fc)
check(A, "상대전적 해설도 같은 방식으로 검증", r["ok"], r["text"][:30])
_orig_default = ac._default_chat
ac._default_chat = lambda: None
ac._cache.clear()
r = ac.generate_commentary(cards["compare"])
ac._default_chat = _orig_default
check(A, "OpenAI 키가 없으면 해설 없이 안내", not r["ok"] and "키" in r["error"], r["error"])

# ============================================================
# 15. 문서 근거 답변 (RAG)
# ============================================================
A = "15. 문서 근거 답변(RAG)"
import rag  # noqa: E402

chunks = rag.load_chunks()
docs = sorted({c["doc"] for c in chunks})
check(A, "문서 4개를 문단으로 나눠 읽음", len(docs) == 4 and len(chunks) >= 40, f"{len(docs)}개 문서, {len(chunks)}개 문단")
EXPECT = [
    ("오프사이드 규칙을 간단히 설명해줘", "오프사이드"),
    ("토트넘의 홈구장 이름이 뭐야?", "토트넘 홋스퍼"),
    ("프리미어리그에서 승점은 어떻게 계산해?", "승점 계산"),
    ("승점 같으면 순위 어떻게 정해?", "승점이 같을 때 순위"),
    ("강등은 몇 팀이야?", "강등과 승격"),
    ("VAR은 언제 개입해?", "VAR"),
    ("맨유 별명이 뭐야?", "맨체스터 유나이티드"),
    ("xG가 뭐야?", "xG"),
    ("경고 누적 몇 장이면 결장해?", "경고 누적 징계"),
]
hits = [(q, rag.retrieve(q, use_embeddings=False)) for q, _ in EXPECT]
ok = all(r and r[0]["title"].startswith(t) for (q, r), (_, t) in zip(hits, EXPECT))
miss = [q for (q, r), (_, t) in zip(hits, EXPECT) if not (r and r[0]["title"].startswith(t))]
check(A, f"질문 {len(EXPECT)}개 모두 맞는 문단을 1위로 찾음(키워드 검색)", ok, ", ".join(miss) or "별명(맨유·토트넘)도 인식")
check(A, "축구와 무관한 질문은 문서를 찾지 않음", rag.retrieve("오늘 점심 뭐 먹지?", use_embeddings=False) == [])

fc = FakeChat("토트넘 홋스퍼의 홈구장은 토트넘 홋스퍼 스타디움으로, 2019년 4월에 문을 열었습니다.")
r = rag.answer_from_docs("토트넘의 홈구장 이름이 뭐야?", chat=fc, use_embeddings=False)
check(A, "찾은 문서로만 답하고 출처를 함께 돌려줌", r and "스타디움" in r["answer"] and r["sources"][0]["title"].startswith("토트넘"),
      r and r["sources"][0]["title"][:12])
fc = FakeChat("NO_ANSWER")
check(A, "문서에 답이 없으면(NO_ANSWER) 넘김 → GPT 지식 답변으로", rag.answer_from_docs("리버풀 감독 누구야?", chat=fc, use_embeddings=False) is None and fc.calls == 1)
fc = FakeChat("토트넘 홋스퍼 스타디움은 6만 2천 명이 들어갑니다. 수용 인원은 62850명입니다.")
check(A, "문서에 없는 숫자(수용 인원)를 지어내면 쓰지 않음", rag.answer_from_docs("토트넘 홈구장 몇 명 들어가?", chat=fc, use_embeddings=False) is None)
fc = FakeChat("x")
check(A, "선수 질문(덕베가 누구야?)은 문서를 찾지 않고 바로 넘김", rag.answer_from_docs("덕베가 누구야?", chat=fc, use_embeddings=False) is None and fc.calls == 0)

_orig_rag = rag.answer_from_docs
rag.answer_from_docs = lambda q, h=None: {"answer": "토트넘의 홈구장은 토트넘 홋스퍼 스타디움입니다.",
                                          "sources": [{"doc": "구단 정보", "title": "토트넘 홋스퍼", "text": "", "score": 0.5}]}
try:
    r, n = run_pipeline("토트넘의 홈구장 이름이 뭐야?", t.NotInDBError("NOT_IN_DB"), fallback="GPT 지식 답변")
finally:
    rag.answer_from_docs = _orig_rag
check(A, "DB에 없는 질문 → 문서 근거 답변(rag)이 GPT 지식 답변보다 먼저", r["answer_source"] == "rag" and r["sources"]
      and not r.get("error"), f"출처={r['answer_source']}")
rag.answer_from_docs = lambda q, h=None: None
try:
    r, n = run_pipeline("리버풀 감독 누구야?", t.NotInDBError("NOT_IN_DB"), fallback="GPT 지식 답변")
finally:
    rag.answer_from_docs = _orig_rag
check(A, "문서에도 없으면 기존처럼 GPT 지식 답변(경고 표시)", r["answer_source"] == "gpt_fallback", f"출처={r['answer_source']}")

check(A, "범위 밖으로 분류된 질문도 문서와 확실히 겹치면 문서 시도(챗봇 데이터 출처)",
      rag.keyword_top("이 챗봇 데이터는 어디서 가져와?") >= 0.3 and rag.keyword_top("비트코인 가격 알려줘") < 0.3
      and rag.keyword_top("오늘 점심 뭐 먹지?") < 0.3, f"{rag.keyword_top('이 챗봇 데이터는 어디서 가져와?'):.2f}")
rag.answer_from_docs = lambda q, h=None: {"answer": "경기 결과와 골 기록은 Understat에서 받았습니다.",
                                          "sources": [{"doc": "이 챗봇의 데이터", "title": "데이터 출처", "text": "", "score": 0.5}]}
try:
    r1, _ = run_pipeline("이 챗봇 데이터는 어디서 가져와?", t.ScopeError("OUT_OF_SCOPE"))
    r2, _ = run_pipeline("비트코인 가격 알려줘", t.ScopeError("OUT_OF_SCOPE"))
finally:
    rag.answer_from_docs = _orig_rag
check(A, "범위 밖 판정 후: 챗봇 질문은 문서 답변, 비트코인은 그대로 E02",
      r1["answer_source"] == "rag" and r2["error_code"] == "E02", f"{r1['answer_source']} / {r2['error_code']}")

# ============================================================
# 16. 경기 목록 요약 검사 (배포 앱 점검 중 발견: 6승 3무 2패를 5승 3무 3패로 답함)
# ============================================================
A = "16. 경기 목록 요약 검사"
from views import matchlist_html  # noqa: E402
import pandas as _pd  # noqa: E402

LCOLS = ["match_label", "home_score", "away_score"]
LROWS = [("2026-11-22 16:30:00 Liverpool vs Manchester United", 4, 0), ("2026-11-08 14:00:00 Crystal Palace vs Liverpool", 1, 3),
         ("2026-11-01 15:00:00 Liverpool vs Arsenal", 0, 1), ("2026-09-12 15:00:00 Liverpool vs Fulham", 0, 0)]
Q = "이번 시즌 리버풀 최근 경기 결과 보여줘"
fixed = t.fix_record_claim(Q, LCOLS, LROWS, "리버풀은 최근 4경기에서 1승 1무 2패입니다.")
check(A, "GPT가 센 승·무·패가 틀리면 코드가 센 값으로 바꿈", "2승 1무 1패" in fixed, fixed)
same = t.fix_record_claim(Q, LCOLS, LROWS, "리버풀은 최근 4경기에서 2승 1무 1패입니다.")
check(A, "맞게 센 요약은 그대로 둠", same.endswith("2승 1무 1패입니다."))
check(A, "바꾼 요약 때문에 숫자 검증(E07)에 걸리지 않음", t._verify_with_record(Q, LCOLS, LROWS, fixed))
HCOLS = ["date", "home_team", "away_team", "home_score", "away_score"]
HROWS = [("2026-11-22", "Liverpool", "Manchester United", 4, 0), ("2026-11-01", "Liverpool", "Arsenal", 0, 1)]
check(A, "팀 칸이 나뉜 경기 목록도 검사", "1승 0무 1패" in t.fix_record_claim("리버풀 경기 결과", HCOLS, HROWS, "1승 1무 0패입니다."))
check(A, "팀이 두 개면(맞대결) 판단하지 않음", t.fix_record_claim("리버풀 맨유 경기", HCOLS, HROWS, "1승 1무 0패") == "1승 1무 0패")
html_ = matchlist_html(_pd.DataFrame(LROWS, columns=LCOLS))
check(A, "날짜·팀을 한 칸으로 합친 결과도 경기 목록으로 표시", bool(html_) and "4 - 0" in html_ and "리버풀" in html_)

bad_sql = ("SELECT date || ' ' || home_team || ' vs ' || away_team AS match_label, home_score, away_score FROM matches "
           "WHERE (home_team = 'Liverpool' OR away_team = 'Liverpool') AND home_score IS NOT NULL ORDER BY date DESC LIMIT 20")
msg = t.check_sql_semantics(Q, bad_sql)
check(A, "'이번 시즌' 질문에 시즌 조건이 없는 SQL은 거부", bool(msg) and "2627" in msg, (msg or "")[:40])
good_sql = bad_sql.replace("WHERE (", "WHERE season = '2627' AND (")
check(A, "시즌 조건이 있으면 통과", t.check_sql_semantics(Q, good_sql) is None)

variants = ["1승, 1무, 2패", "1승·1무·2패", "1승리 1무승부 2패배"]
check(A, "쉼표·가운뎃점·'무승부/패배' 표기도 검사", all("2승" in t.fix_record_claim(Q, LCOLS, LROWS, f"리버풀은 {v}입니다.") for v in variants),
      " / ".join(variants))

# ============================================================
# 17. 관리자 인증 (해시 비교, 연속 실패 잠금, 자동 로그아웃)
# ============================================================
A = "17. 관리자 인증"
import admin_auth as aa  # noqa: E402

aa._reset_for_test()
H = aa.hash_password("correct-pw")
check(A, "비밀번호를 해시로 비교(원문 저장 불필요)", len(H) == 64 and "correct-pw" not in H)
ok, msg = aa.try_login("correct-pw", H, now=1000)
check(A, "맞는 비밀번호는 로그인", ok)
msgs = [aa.try_login("wrong", H, now=1000 + i)[1] for i in range(4)]
check(A, "틀리면 몇 번째 실패인지 안내", "(4/5번 실패)" in msgs[-1], msgs[-1])
ok, msg = aa.try_login("wrong", H, now=1005)
check(A, "5번 연속 틀리면 5분 잠금", not ok and "잠갔습니다" in msg and aa.lock_remaining(now=1005) == 300, msg)
ok, msg = aa.try_login("correct-pw", H, now=1100)
check(A, "잠긴 동안에는 맞는 비밀번호도 거부", not ok and "잠겨 있습니다" in msg, msg)
ok, _ = aa.try_login("correct-pw", H, now=1306)
check(A, "5분이 지나면 다시 로그인 가능", ok and aa.lock_remaining(now=1306) == 0)
aa.try_login("wrong", H, now=2000)
aa.try_login("correct-pw", H, now=2001)
ok_after = [aa.try_login("wrong", H, now=2002 + i)[0] for i in range(4)]
check(A, "성공하면 실패 횟수 초기화", aa.lock_remaining(now=2010) == 0)
check(A, "30분 동안 사용하지 않으면 자동 로그아웃", aa.session_expired(1000, now=1000 + 1801) and not aa.session_expired(1000, now=1000 + 1799))
check(A, "비밀번호 설정이 없으면 로그인 불가", aa.try_login("x", "", now=3000)[0] is False)
aa._reset_for_test()

# ============================================================
# 18. 경기 일정·승부 예측
# ============================================================
A = "18. 경기 일정·승부 예측"
import predict as PR  # noqa: E402
from fast_path import try_fast_path as _fp2  # noqa: E402

played = PR.load_played()
m_ = PR.fit(played, "2025-08-01")
probs = PR.outcome_probs(*PR.expected_goals(m_, "Arsenal", "Southampton"))
check(A, "홈 승·무·원정 승 확률 합이 1", abs(sum(probs) - 1) < 1e-9, " / ".join(f"{x:.2f}" for x in probs))
pa = PR.predict_match(m_, "Arsenal", "Southampton", "아스널", "사우샘프턴")
pb = PR.predict_match(m_, "Southampton", "Arsenal", "사우샘프턴", "아스널")
check(A, "강팀 홈 경기는 승리 예상, 홈 이점 반영", pa["tier"] == "strong" and pa["fav"] == "home"
      and pa["p_home"] > pb["p_away"], f"{pa['verdict']} {pa['p_home']:.0%} / 원정이면 {pb['p_away']:.0%}")
future = [m for m in played if m[0] >= "2025-08-01"]
check(A, "예측은 기준일 이후 경기를 쓰지 않음(미래 정보 차단)", m_.n_matches == len([m for m in played if "2022-08-01" <= m[0] < "2025-08-01"])
      and len(future) > 0, f"{m_.n_matches}경기 사용")
t_strong = PR.verdict(0.62, 0.15, "A", "B")
t_lean = PR.verdict(0.50, 0.25, "A", "B")
t_close = PR.verdict(0.38, 0.33, "A", "B")
check(A, "판정 기준: 60% 이상 '승리 예상', 45% 이상 '우세', 그 외 '박빙'",
      (t_strong[0], t_lean[0], t_close[0]) == ("strong", "lean", "close") and t_strong[1] == "A 승리 예상", f"{t_strong[1]} / {t_lean[1]} / {t_close[1]}")
check(A, "DB 시각(UTC)을 한국 시각으로(여름·겨울 모두 +9시간)",
      PR.kst_label("2026-11-29 16:30:00") == "11/30(월) 01:30" and PR.kst_label("2026-08-22 14:00:00") == "8/22(토) 23:00",
      PR.kst_label("2026-11-29 16:30:00"))
fx = PR.fixtures(limit=5, now_utc="2026-11-29 00:00:00")
check(A, "아직 치르지 않은 앞으로의 경기만 가까운 순으로", len(fx) == 5 and fx[0][0] >= "2026-11-29" and fx == sorted(fx), fx[0][0][:16])
r = _fp2("다음 경기 일정 알려줘")
check(A, "'다음 경기 일정' → 일정 카드(GPT 호출 없음)", r and r["fast_path"] == "fixtures" and r["card"]["fixtures"], (r or {}).get("answer", "")[:30])
r = _fp2("아스날 맨시티 누가 이길까?")
check(A, "'아스날 맨시티 누가 이길까?' → 예측 카드", r and r["fast_path"] == "prediction"
      and abs(r["card"]["p_home"] + r["card"]["p_draw"] + r["card"]["p_away"] - 1) < 1e-6, (r or {}).get("answer", "")[:30])
r = _fp2("토트넘 남은 경기 일정")
check(A, "팀 일정은 그 팀 경기만", r and all("토트넘" in (f["home_ko"] + f["away_ko"]) for f in r["card"]["fixtures"]))
ok_past = all(_fp2(q) is None or _fp2(q)["fast_path"] not in ("fixtures", "prediction") for q in
              ("아스날 맨시티 경기 결과 보여줘", "이번 시즌 리버풀 최근 경기 결과 보여줘", "2023-24 시즌 아스널 일정", "지난 경기 결과"))
check(A, "지난 경기 결과·과거 시즌 질문은 예측으로 가로채지 않음", ok_past)
ac._cache.clear()
r = _fp2("아스날 맨시티 누가 이길까?")
facts_p = ac.build_facts(r["card"])
check(A, "예측 카드도 AI 해설 기록을 만듦(확률·예상 득점·최근 경기)", facts_p and "확률:" in facts_p["text"] and "예상 득점" in facts_p["text"])

# ============================================================
# 19. 전체 점검에서 찾은 오답 (2026-11-29)
# ============================================================
A = "19. 점검에서 찾은 오답"
from database.aliases import mentioned_kinds as _mk  # noqa: E402
from database import coverage as cov  # noqa: E402
import fast_path as _fp  # noqa: E402
import live_scores as _ls  # noqa: E402

same_surname = {
    "엔소 페르난데스 골 몇 개야?": "Enzo Fernández", "이고르 티아고 골 몇 개야?": "Thiago", "티아고 알칸타라 골 수": "Thiago Alcántara",
    "후벵 디아스 골 몇 개야?": "Rúben Dias", "제이콥 램지 골 몇 개야?": "Jacob Ramsey", "다빈손 산체스 골 수": "Davinson Sánchez",
    "조타 실바 골 몇 개야?": "Jota Silva", "베르트랑 트라오레 골 수": "Bertrand Traoré", "브루노 골 몇 개야?": "Bruno Fernandes",
    "로드리고 벤탄쿠르 골": "Rodrigo Bentancur", "로드리 골 몇 개야?": "Rodri",
}
bad = {q: _mk(q)["player"] for q, db in same_surname.items() if _mk(q)["player"] != {db}}
check(A, "성이 같은 선수를 서로 바꿔 답하지 않음", not bad, str(bad))
check(A, "'케인보다'처럼 조사가 붙어도 두 선수로 인식", _mk("손흥민이 케인보다 골 많아?")["player"] == {"Son Heung-Min", "Harry Kane"})
off = ["손흥민 자책골 몇 개야?", "손흥민 왼발 골 몇 개야?", "손흥민 챔스 골 몇 개야?", "손흥민 연봉 알려줘", "손흥민 나이 알려줘", "손흥민 옐로카드 기록 알려줘"]
bad = [q for q in off if _fp.try_fast_path(q)]
check(A, "골·어시스트 수가 아닌 질문에 통산 골 수를 답하지 않음", not bad, str(bad))
past = ["아스날 맨시티 최근 경기 누가 이겼어?", "지난 경기 아스날 맨시티 누가 이겼어?", "이번 시즌 맨시티 승률", "아스날 마지막 경기 언제야?",
        "아스날 최근 경기 언제였어?", "토트넘 남은 경기 몇 개야?", "맨시티가 이번 시즌 우승할 전망은?"]
bad = [q for q in past if _fp.try_fast_path(q)]
check(A, "지난 경기·승률·남은 경기 수 질문에 승부 예측을 답하지 않음", not bad, str(bad))
r = _fp.try_fast_path("아스날 맨시티 다음 경기 언제야?")
check(A, "두 팀의 다음 경기 질문은 맞대결 일정만", bool(r) and all({f["home"], f["away"]} == {"Arsenal", "Manchester City"} for f in r["card"]["fixtures"]))

for col, val in (("top_scorer", "Harry Kane"), ("last_match_date", "2026-10-31"), ("first_goal_minute", 12), ("win_rate", 57.89), ("goal_difference", 12)):
    check(A, f"한 줄 답변으로 잘못 읽지 않음: {col}", t._format_simple_result("첼시 골 경기", [col], [(val,)]) is None)
check(A, "goals_scored를 레드카드로 읽지 않음", t._format_simple_result("첼시 골", ["goals_scored"], [(76,)]) == "첼시의 득점은 76골입니다.")
check(A, "goals_conceded는 실점", t._format_simple_result("첼시 실점", ["goals_conceded"], [(33,)]) == "첼시의 실점은 33골입니다.")
check(A, "선수+상대 팀 질문은 '손흥민·아스널의 득점'이라고 하지 않음", t._format_simple_result("손흥민이 아스날 상대로 넣은 골", ["goal_count"], [(5,)]) is None)
check(A, "정수가 1만 달라도 거부(213골↔214골)", not t.verify_answer("q", ["player", "n"], [("Harry Kane", 213)], "214골입니다."))
check(A, "연도가 다르면 거부(2026↔2031)", not t.verify_answer("q", ["date"], [("2026-11-01",)], "2031년입니다."))
check(A, "소수 반올림은 허용", t.verify_answer("q", ["avg"], [(2.8234,)], "평균 2.8골, 2.82골입니다."))

ok, msg = expect_raises(lambda: t.run_sql("SELECT name FROM matches, sqlite_master LIMIT 1"))
check(A, "쉼표로 이어 붙인 다른 테이블 조회 차단", ok, msg)
check(A, "허용 테이블 하위 쿼리·집계는 그대로 동작", t.run_sql(
    "SELECT team, SUM(goals) AS goal_count FROM (SELECT home_team AS team, home_score AS goals FROM matches WHERE season='1516' "
    "UNION ALL SELECT away_team, away_score FROM matches WHERE season='1516') GROUP BY team ORDER BY goal_count DESC LIMIT 1")[1] == [("Manchester City", 71)])
EV_TEAM = ("SELECT team, COUNT(*) AS goal_count FROM match_events WHERE event_type='goal' AND match_id IN "
           "(SELECT match_id FROM matches WHERE season='1617') GROUP BY team ORDER BY goal_count DESC LIMIT 1")
check(A, "팀 득점 순위를 자책골이 빠진 골 기록으로 세면 거부", "자책골" in (t.check_sql_semantics("2016-17 시즌 가장 많은 골을 넣은 팀은?", EV_TEAM) or ""))
check(A, "'이번 시즌'인데 지난 시즌 코드를 쓰면 거부", "최신 시즌" in (t.check_sql_semantics(
    "이번 시즌 리버풀 승리 수", "SELECT COUNT(*) FROM matches WHERE season='2526' AND home_team='Liverpool' AND home_score>away_score") or ""))

CARD = "SELECT COUNT(*) AS yellow_card_count FROM match_events WHERE event_type='yellow_card' AND team='{t}' AND match_id IN (SELECT match_id FROM matches WHERE season='{s}')"
r, _ = run_pipeline("2022-23 시즌 첼시 옐로카드 몇 장?", CARD.format(t="Chelsea", s="2223"))
check(A, "카드 기록이 없는 시즌은 '0장' 대신 기록 범위 안내", r["error_code"] == "E04" and "카드 기록은" in r["answer"], r["answer"][:60])
r, _ = run_pipeline("2024-25 시즌 울버햄튼 옐로카드 몇 장?", CARD.format(t="Wolverhampton Wanderers", s="2425"))
check(A, "울버햄프턴 카드가 DB 팀 이름으로 조회되고 일부 경기 안내가 붙음", r["rows"][0][0] > 0 and "카드 기록은" in r["answer"], r["answer"][:60])
import sqlite3 as _sq  # noqa: E402
_c = _sq.connect("file:football_history.db?mode=ro", uri=True)
check(A, "이벤트의 팀 이름은 모두 그 경기의 홈·원정 팀", _c.execute(
    "SELECT COUNT(*) FROM match_events e JOIN matches m ON m.match_id=e.match_id WHERE e.team NOT IN (m.home_team, m.away_team)").fetchone()[0] == 0)
check(A, "선수 이름에 HTML 기호(&#039;)가 없음", _c.execute(
    "SELECT COUNT(*) FROM match_events WHERE player LIKE '%&#%' OR assist_player LIKE '%&#%'").fetchone()[0] == 0)
_c.close()
check(A, "골 기록이 늦으면 안내 문장을 만듦(빠진 경기가 없으면 빈 문장)", bool(cov.goal_note()) == bool(cov.goal_coverage()["missing"]), cov.goal_note()[:50])

_old = dict(_ls._state)
try:
    _key, _ls._api_key = _ls._api_key, lambda: "test"
    _ls._state.update(matches=[], fetched=0.0, updated=0.0, calls=0, error=None, day=_ls.date.today())
    LIVE = {"response": [{"league": {"id": 39}, "fixture": {"status": {"short": "2H", "elapsed": 67}},
                          "teams": {"home": {"name": "Wolves"}, "away": {"name": "Chelsea"}}, "goals": {"home": 1, "away": 0}}]}
    n1 = len(_ls.get_live_matches(now=1000, fetch=lambda: LIVE))
    _ls._state["calls"] = _ls.DAILY_BUDGET
    n2 = len(_ls.get_live_matches(now=1000 + 200))
    n3 = len(_ls.get_live_matches(now=1000 + 3 * 3600))
    check(A, "하루 한도를 다 쓰면 끝난 경기를 LIVE로 계속 보여주지 않음", (n1, n2, n3) == (1, 1, 0), f"{n1}/{n2}/{n3}")
finally:
    _ls._api_key = _key
    _ls._state.update(_old)

check(A, "LIKE가 악센트를 무시(%Kante%)", t.run_sql("SELECT COUNT(*) FROM match_events WHERE player LIKE '%Kante%' AND event_type='goal'")[1][0][0] == 12)
check(A, "기본 LIKE 동작 유지(대소문자 무시, % 위치)", t.run_sql("SELECT COUNT(DISTINCT player) FROM match_events WHERE player LIKE 'harry kane'")[1][0][0] == 1
      and t.run_sql("SELECT COUNT(*) FROM match_events WHERE player LIKE 'Kane%'")[1][0][0] == 0)
for q in ("손흥민 왼발 골 몇 개야?", "손흥민 자책골 몇 개야?", "페널티킥 골이 가장 많은 선수는?"):
    check(A, f"기록에 없는 골 종류는 안내: {q}", bool(t.unrecorded_goal_note(q)))
for q in ("페널티킥 골은 어떻게 인정돼?", "자책골이 뭐야?", "손흥민 골 몇 개야?"):
    check(A, f"안내로 가로채지 않음: {q}", t.unrecorded_goal_note(q) is None)
WR = "SELECT SUM(CASE WHEN home_team='Chelsea' AND home_score>away_score THEN 1 ELSE 0 END)*1.0/COUNT(*) AS win_rate FROM matches WHERE season='1516' AND home_score IS NOT NULL"
check(A, "승률 분모에 다른 팀 경기가 들어가면 거부", "분모" in (t.check_sql_semantics("2015-16 시즌 첼시 승률은?", WR) or ""))
check(A, "그 팀 경기만 고르면 통과", t.check_sql_semantics("2015-16 시즌 첼시 승률은?", WR + " AND (home_team='Chelsea' OR away_team='Chelsea')") is None)
check(A, "팀 카드에 상대 팀 카드가 섞이면 거부", "상대 팀 카드" in (t.check_sql_semantics("2024-25 시즌 첼시 옐로카드", CARD.format(t="X", s="2425").replace(" AND team='X'", "")) or ""))
check(A, "첫 골을 minute 순으로 찾으면 거부", "날짜" in (t.check_sql_semantics("손흥민 첫 골은 몇 분?", "SELECT minute FROM match_events WHERE player='Son Heung-Min' AND event_type='goal' ORDER BY minute LIMIT 1") or ""))
check(A, "소수 비율을 %로 말하는 것은 허용", t.verify_answer("q", ["win_rate"], [(0.6364,)], "승률은 63.6%입니다."))
r, _ = run_pipeline("홍길동 골 몇 개야?", "SELECT COUNT(*) AS goal_count FROM match_events WHERE player LIKE '%Hong Gil%' AND event_type='goal'")
check(A, "모르는 선수가 0으로 나오면 이름 확인 안내", "이름을 찾지 못해" in (r["answer"] or ""), (r["answer"] or "")[:50])

# ============================================================
# 결과 출력·저장
# ============================================================
out = ROOT / "tests" / "functional_report.csv"
with open(out, "w", newline="", encoding="utf-8-sig") as f:
    w = csv.DictWriter(f, fieldnames=["영역", "항목", "결과", "내용"])
    w.writeheader()
    w.writerows(RESULTS)

area = None
for r in RESULTS:
    if r["영역"] != area:
        area = r["영역"]
        print(f"\n[{area}]")
    mark = "O" if r["결과"] == "통과" else "X"
    print(f"  {mark} {r['항목']}" + (f"  ({r['내용']})" if r["내용"] else ""))

passed = sum(r["결과"] == "통과" for r in RESULTS)
print(f"\n총 {len(RESULTS)}개 중 {passed}개 통과 → {out.name}")
sys.exit(0 if passed == len(RESULTS) else 1)
