"""
⚽ EPL 데이터 챗봇 - 공모전 제출용 Streamlit UI

실행:
    streamlit run app.py

구성:
    - 자연어 질문 → SQL 변환 → SQLite 조회
    - 대화 기록을 활용한 후속 질문
    - SQL / 원본 데이터 확인
    - 결과에 따른 자동 차트
    - 예시 질문 버튼
    - 데이터베이스 현황 표시
    - 오류 발생 시 사용자 친화적인 안내
"""

import sqlite3
from datetime import datetime
from html import escape
from pathlib import Path

import pandas as pd
import streamlit as st

import time
import re
import uuid

from error_codes import error_message
from query_logger import log_query
from rate_limiter import check_and_count
from text_to_sql import answer_question


# =========================================================
# 기본 설정
# =========================================================

st.set_page_config(
    page_title="EPL 데이터 챗봇",
    page_icon="⚽",
    layout="wide",
    initial_sidebar_state="collapsed",
)

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "football_history.db"


# =========================================================
# 화면 디자인 (theme.py: 밤 경기장 스코어보드 스타일)
# =========================================================

from cards import card_html  # noqa: E402
from theme import apply_theme  # noqa: E402
from live_scores import get_live_matches, live_html  # noqa: E402
from ai_commentary import SUPPORTED as COMMENTARY_TYPES, generate_commentary  # noqa: E402
from views import (  # noqa: E402
    home_numbers,
    home_stats_html,
    ko_name,
    leaderboard_html,
    matchlist_html,
    meta_html,
    season_leaders_html,
)

apply_theme()


# =========================================================
# 결과 표시
# =========================================================

def render_result_table(df: pd.DataFrame) -> None:
    """공모전 발표 화면에 맞는 밝은 결과 표를 렌더링한다."""
    if df.empty:
        return

    display_df = df.copy()

    # 너무 긴 텍스트가 화면을 밀어내지 않도록 표시용으로만 일부 축약
    for col in display_df.columns:
        display_df[col] = display_df[col].map(
            lambda value: (
                str(value)[:80] + "…"
                if isinstance(value, str) and len(value) > 81
                else value
            )
        )

    header_html = "".join(
        f"<th>{escape(str(col))}</th>" for col in display_df.columns
    )

    rows_html = []
    for _, row in display_df.iterrows():
        cells = "".join(
            f"<td>{escape(str(value)) if pd.notna(value) else '-'}</td>"
            for value in row
        )
        rows_html.append(f"<tr>{cells}</tr>")

    table_html = f'''
    <div class="result-table-wrap">
        <table class="result-table">
            <thead><tr>{header_html}</tr></thead>
            <tbody>{"".join(rows_html)}</tbody>
        </table>
    </div>
    '''

    st.markdown(table_html, unsafe_allow_html=True)


def render_sql_block(sql: str) -> None:
    """
    생성된 SQL을 밝은 배경의 커스텀 박스로 표시한다.

    st.code()는 Streamlit 버전에 따라 내부 렌더링 구조상 CSS로
    배경/글자색을 덮어쓸 수 없는 경우가 있어, 결과 표와 동일하게
    직접 HTML로 렌더링한다.
    """
    sql = sql or ""
    escaped_sql = escape(sql)

    st.markdown(
        f'<div class="sql-block-wrap"><pre class="sql-block">{escaped_sql}</pre></div>',
        unsafe_allow_html=True,
    )


def render_scoreboard(result: dict, answer_text: str | None) -> None:
    """결과가 숫자 하나(1행 1열)일 때 답변 위에 큰 숫자 스코어보드를 보여준다."""
    if not result or result.get("answer_source") == "gpt_fallback":
        return
    rows, cols = result.get("rows") or [], result.get("columns") or []
    if len(rows) != 1 or len(cols) != 1:
        return
    value = rows[0][0]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return
    shown = f"{int(value):,}" if float(value).is_integer() else f"{value:,.2f}"
    unit = ""
    if answer_text:
        m = re.search(
            re.escape(shown) + r"\s*(골|경기|개|번|회|승|패|무|명|점|분|시즌|도움|어시스트|장)",
            answer_text,
        ) or re.search(
            re.escape(str(int(value))) + r"\s*(골|경기|개|번|회|승|패|무|명|점|분|시즌|도움|어시스트|장)",
            answer_text,
        )
        if m:
            unit = m.group(1)
        elif shown not in answer_text and str(int(value)) not in answer_text:
            return  # 답변 문장에 없는 숫자는 크게 보여주지 않는다
    st.markdown(
        '<div class="score-label">ANSWER · FROM DATABASE</div>'
        f'<div class="score-row"><span class="score-num">{escape(shown)}</span>'
        f'<span class="score-unit">{escape(unit)}</span></div>',
        unsafe_allow_html=True,
    )


def render_card(result: dict) -> bool:
    """빠른 경로가 만든 카드(프로필·비교·상대전적)를 그린다. 그렸으면 True."""
    html = card_html((result or {}).get("card"))
    if not html:
        return False
    st.markdown(html, unsafe_allow_html=True)
    return True


def render_insight(insight: str | None) -> None:
    """[NEW] 답변 뒤에 붙는 추가 인사이트 한 줄을 밝은 강조 박스로 표시한다."""
    if not insight:
        return

    st.markdown(
        f'<div class="insight-box">{escape(insight)}</div>',
        unsafe_allow_html=True,
    )


def render_answer(result: dict, answer_text: str, idx: int | None = None, is_last: bool = False) -> None:
    """답 먼저, 근거는 아래, 마지막에 이어서 물어보기."""
    result = result or {}

    if result.get("error"):
        st.error(answer_text)
        if result.get("sql"):
            with st.expander("생성된 SQL 확인"):
                render_sql_block(result["sql"])
        return

    meta = meta_html(result)
    if meta:
        st.markdown(meta, unsafe_allow_html=True)
    render_fallback_badge(result.get("answer_source"))

    card = card_html(result.get("card"))
    has_card = bool(card)
    if not has_card:
        render_scoreboard(result, answer_text)
    st.markdown(answer_text)
    render_insight(result.get("insight"))

    rows = result.get("rows") or []
    df = pd.DataFrame(rows, columns=result.get("columns")) if rows else None
    table_shown = False
    if has_card:
        st.markdown(card, unsafe_allow_html=True)
    elif df is not None:
        visual = matchlist_html(df) or leaderboard_html(df)
        if visual:
            st.markdown(visual, unsafe_allow_html=True)
        elif 2 <= len(df) <= 8:
            render_result_table(df)
            table_shown = True
    render_sources(result)
    render_commentary(result, idx)

    if df is not None and not table_shown:
        with st.expander(f"근거 데이터 표 보기 ({len(df)}행)"):
            render_result_table(df)
    if result.get("sql"):
        with st.expander("AI가 사용한 조회 명령(SQL) 보기"):
            render_sql_block(result.get("sql", ""))

    if (
        not rows
        and result.get("answer_source") not in ("gpt_fallback", "rag")
        and result.get("error_code") != "E04"
    ):
        st.info(
            "조건에 맞는 데이터가 없습니다. "
            "선수명, 팀명, 시즌 등을 조금 다르게 표현해보세요."
        )

    if is_last:
        render_next(result, idx)


def render_next(result: dict, idx: int | None) -> None:
    """답변 바로 아래 '이어서 물어보기' 버튼 (예전에는 사이드바에 있었다)."""
    fus = [q for q in (result.get("followups") or []) if q][:3]
    if idx is None or not fus:
        return
    st.markdown('<div class="next-label">NEXT<b>이어서 물어보기</b></div>', unsafe_allow_html=True)
    with _hbox(f"nextq_{idx}"):
        for j, q in enumerate(fus):
            st.button(q, key=f"nq_{idx}_{j}", on_click=_ask, args=(q,))


def render_sources(result: dict) -> None:
    """문서 근거 답변(RAG)이면 근거로 쓴 문서 문단을 보여 준다."""
    sources = result.get("sources") or []
    if result.get("answer_source") != "rag" or not sources:
        return
    names = " · ".join(f"{s['doc']} › {s['title'].split(' (')[0]}" for s in sources)
    st.markdown(
        f'<div class="doc-src"><span class="k">SOURCES</span>{escape(names)}</div>',
        unsafe_allow_html=True,
    )
    with st.expander(f"근거 문서 {len(sources)}개 보기"):
        for s in sources:
            st.markdown(f"**{s['doc']} › {s['title']}**")
            st.caption(s["text"])


def render_commentary(result: dict, idx: int | None) -> None:
    """빠른 경로 카드(프로필·비교·상대전적) 아래 [AI 해설] 버튼과 해설 상자."""
    card = result.get("card") or {}
    if idx is None or card.get("type") not in COMMENTARY_TYPES:
        return
    com = result.get("commentary")
    if com is None:
        with st.container(key=f"aibtn_{idx}"):
            if st.button("AI 해설 보기", key=f"ai_comment_{idx}", help="DB 기록만 가지고 GPT가 짧은 해설을 씁니다"):
                if not check_and_count(st.session_state.session_id):  # 해설도 GPT를 부르므로 호출 제한에 넣는다
                    st.warning(error_message("E08"))
                    return
                with st.spinner("DB 기록으로 해설을 쓰는 중..."):
                    result["commentary"] = generate_commentary(card)
                st.rerun()
        return
    if com.get("ok"):
        st.markdown(
            '<div class="ai-comment"><div class="h"><span class="k">AI 해설</span>'
            '<span class="t">DB 기록만 사용 · 숫자 검증 통과</span></div>'
            f'<p>{escape(com["text"])}</p></div>',
            unsafe_allow_html=True,
        )
    else:
        st.caption(f"AI 해설을 만들지 못했습니다. {com.get('error', '')}")
    if com.get("facts"):
        with st.expander("해설에 쓴 기록 보기"):
            st.markdown(com["facts"])


def render_fallback_badge(answer_source: str | None) -> None:
    """
    [NEW] DB 조회가 실패해서 GPT의 일반 지식으로 답한 경우, 그 사실을
    명확히 알리는 경고 배지를 표시한다. DB로 검증된 답변과 절대 혼동되지
    않도록 답변 바로 위에 렌더링한다.
    """
    if answer_source != "gpt_fallback":
        return

    st.markdown(
        '<div class="fallback-badge">이 답변은 데이터베이스로 확인되지 '
        '않았습니다. GPT의 일반 지식을 기반으로 한 답변이라 부정확할 수 '
        '있으니 참고용으로만 활용해주세요.</div>',
        unsafe_allow_html=True,
    )


# =========================================================
# DB 현황
# =========================================================

def get_db_stats() -> dict:
    """현재 SQLite DB의 기본 통계를 가져온다."""
    stats = {
        "matches": 0,
        "events": 0,
        "seasons": 0,
    }

    if not DB_PATH.exists():
        return stats

    conn = None
    try:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()

        # 아직 치르지 않은 예정 경기(스코어 NULL)는 세지 않는다
        cur.execute("SELECT COUNT(*) FROM matches WHERE home_score IS NOT NULL")
        stats["matches"] = cur.fetchone()[0]

        cur.execute("SELECT COUNT(*) FROM match_events")
        stats["events"] = cur.fetchone()[0]

        cur.execute(
            "SELECT COUNT(DISTINCT season) FROM matches "
            "WHERE season IS NOT NULL AND season != '' AND home_score IS NOT NULL"
        )
        stats["seasons"] = cur.fetchone()[0]

    except Exception:
        pass
    finally:
        if conn:
            conn.close()

    return stats


# =========================================================
# 세션 상태
# =========================================================

if "session_id" not in st.session_state:
    st.session_state.session_id = uuid.uuid4().hex[:12]

# 자동 생성되는 페이지 메뉴(관리자 화면 링크)는 숨겨 기존 화면을 그대로 유지한다
st.markdown(
    "<style>[data-testid='stSidebarNav']{display:none}</style>",
    unsafe_allow_html=True,
)

if "messages" not in st.session_state:
    st.session_state.messages = []

if "followup_questions" not in st.session_state:
    st.session_state.followup_questions = []


def _ask(q: str) -> None:
    st.session_state.pending_question = q


def _hbox(key: str):
    """버튼을 가로로 늘어놓고 넘치면 다음 줄로 (가로 배치가 없는 옛 Streamlit이면 세로로 쌓는다)."""
    try:
        return st.container(key=key, horizontal=True, wrap=True, gap="small")
    except TypeError:
        return st.container(key=key)


def _submit_home(key: str) -> None:
    q = (st.session_state.get(key) or "").strip()
    if q:
        st.session_state.pending_question = q[:200]


def _go_home() -> None:
    """제목(EPL 챗봇)을 누르면 대화를 비우고 첫 화면으로 돌아간다 (대화 초기화와 같다)."""
    st.session_state.messages = []
    st.session_state.followup_questions = []
    st.session_state.pop("pending_question", None)


# =========================================================
# 사이드바
# =========================================================

with st.sidebar:
    st.markdown('<div class="brand-kicker">PREMIER LEAGUE DATA</div>', unsafe_allow_html=True)
    st.button("EPL 챗봇", key="brand_home", on_click=_go_home, help="처음 화면으로 돌아가기")

    stats = get_db_stats()

    st.markdown(
        '<div class="side-label">DATABASE · 데이터 현황</div>'
        '<div class="stat-grid">'
        f'<div class="stat-cell"><div class="stat-num">{stats["matches"]:,}</div><div class="stat-name">경기</div></div>'
        f'<div class="stat-cell"><div class="stat-num">{stats["events"]:,}</div><div class="stat-name">이벤트</div></div>'
        f'<div class="stat-cell"><div class="stat-num">{stats["seasons"]:,}</div><div class="stat-name">시즌</div></div>'
        '</div>'
        '<div class="side-note">경기 결과 2000-01 시즌부터 · 골 기록 2014-15 시즌부터</div>',
        unsafe_allow_html=True,
    )

    if st.button("대화 초기화", use_container_width=True, key="reset_btn"):
        st.session_state.messages = []
        st.session_state.followup_questions = []
        st.rerun()

    st.page_link("pages/admin.py", label="관리자 화면", use_container_width=True)

    st.markdown(
        '<div class="side-note" style="margin-top:.8rem">'
        '답변은 연결된 EPL 데이터베이스를 기준으로 생성됩니다.</div>',
        unsafe_allow_html=True,
    )


# =========================================================
# 헤더
# =========================================================

# 아이폰 '홈 화면에 추가' 상태에서는 주소창이 없어 /admin으로 갈 수 없으므로,
# 사이드바를 열지 않아도 보이는 관리자 링크를 본문 오른쪽 위에 작게 둔다
with st.container(key="adminlink"):
    st.page_link("pages/admin.py", label="관리자")

_has_chat = bool(st.session_state.messages) or bool(st.session_state.get("pending_question"))

if _has_chat:
    # 대화가 시작되면 헤더를 줄여 답변이 더 많이 보이게 한다. 제목을 누르면 첫 화면으로 돌아간다.
    with st.container(key="herohome"):
        st.markdown('<p class="home-kicker">ASK · QUERY · ANSWER</p>', unsafe_allow_html=True)
        st.button("EPL 데이터 챗봇", key="home_title", on_click=_go_home, help="처음 화면으로 돌아가기")



# =========================================================
# 첫 화면: 데이터 현황 + 질문 유형별 바로가기 + 이번 시즌 득점 선두
# =========================================================

# 지금 진행 중인 EPL 경기 (API-Football 키가 있고 경기가 있을 때만 보인다)
_live = get_live_matches()
if _live and _has_chat:
    st.markdown(live_html(_live, ko_name), unsafe_allow_html=True)


QUICK_START = [
    ("PLAYER", "선수 기록", "손흥민 골 몇 개야?"),
    ("COMPARE", "선수 비교", "손흥민이랑 케인 비교해줘"),
    ("PREDICT", "일정 · 승부 예측", "아스날 다음 경기 누가 이길까?"),
    ("HEAD TO HEAD", "팀 상대전적", "아스날 맨시티 상대전적"),
    ("HISTORY", "과거 시즌", "2003-04 시즌 아스널 몇 번 이겼어?"),
    ("RULES", "규칙 · 제도", "오프사이드가 뭐야?"),
]

DEMO_HTML = (
    '<div class="sec-label">EXAMPLES<b>질문하면 이렇게 답해요</b></div>'
    '<div class="demo-grid">'
    '<div class="demo"><div class="demo-q">손흥민 골 몇 개야?</div><div class="demo-a">'
    '<div class="meta-row"><span class="ok">DB 조회 결과</span><span>숫자 검증</span></div>'
    '<div class="score-row"><span class="score-num">127</span><span class="score-unit">골</span></div>'
    '<div class="demo-t">손흥민 선수의 프리미어리그 통산 득점은 127골입니다.</div></div></div>'
    '<div class="demo"><div class="demo-q">아스날 맨시티 누가 이길까?</div><div class="demo-a">'
    '<div class="meta-row"><span class="ok">통계 예측 · 과거 경기 기반</span></div>'
    '<div class="demo-big">아스널 <em>우세</em></div>'
    '<div class="pbar"><div class="w fav" style="flex:48 1 0"><span>48%</span></div>'
    '<div class="d" style="flex:28 1 0"><span>28%</span></div>'
    '<div class="l" style="flex:24 1 0"><span>24%</span></div></div>'
    '<div class="demo-cap"><span>아스널 승</span><span>무승부</span><span>맨시티 승</span></div></div></div>'
    '<div class="demo"><div class="demo-q">오프사이드가 뭐야?</div><div class="demo-a">'
    '<div class="meta-row"><span class="ok">문서 근거 답변</span></div>'
    '<div class="demo-t">공격 선수가 공과 뒤에서 두 번째 수비수보다 상대 골라인에 더 가까이 있는 상태예요. '
    '그 위치에서 플레이에 관여할 때 반칙이 돼요.</div>'
    '<div class="doc-src"><span class="k">SOURCES</span>경기 규칙 › 오프사이드</div></div></div>'
    '</div>'
)

STEPS_HTML = (
    '<div class="sec-label">HOW IT WORKS<b>답이 만들어지는 3단계</b></div>'
    '<div class="steps3">'
    '<div><span class="n">01</span><b>평소 말투로 질문</b>'
    '<p>“손흥민 골 몇 개야?”처럼 편하게 쓰면 돼요. 별명과 줄임말도 알아들어요.</p></div>'
    '<div><span class="n">02</span><b>실제 기록에서 찾기</b>'
    '<p>AI가 SQL(조회 명령)을 만들어 경기 기록 DB에서 직접 찾아요.</p></div>'
    '<div><span class="n">03</span><b>숫자까지 다시 확인</b>'
    '<p>답 속 숫자를 조회 결과와 맞춰 보고, 근거 표와 SQL도 함께 보여 드려요.</p></div>'
    '</div>'
)


@st.cache_data(ttl=600, show_spinner=False)
def _upcoming_html(db_path: str, hour_key: str) -> str:
    """첫 화면 '다가오는 경기' 상자 (가까운 5경기 + 승부 예측). 문제가 생기면 빈 문자열."""
    try:
        from fast_path import _fixtures_result

        res = _fixtures_result("다가오는 경기", limit=5)
        if not res:
            return ""
        html = card_html(res["card"]) or ""
        return html.replace('<div class="pcard fxcard">', '<div class="upcoming">', 1)
    except Exception:
        return ""


@st.cache_data(ttl=600, show_spinner=False)
def _home_blocks(db_path: str) -> tuple[dict, str]:
    return home_numbers(db_path), season_leaders_html(db_path)


if not _has_chat:
    # 입력창이 있는 채팅 화면은 처음 열 때 맨 아래로 내려가 있으므로, 첫 화면에서는 맨 위부터 보이게 한다
    with st.container(key="scrolltop"):
        # 예측·득점 선두 상자가 늦게 그려지면 화면이 다시 맨 아래로 밀리므로, 6초 동안 또는 사용자가 움직일 때까지 맨 위를 지킨다
        _scroll_js = (
            "<script>const d=window.parent.document;const end=Date.now()+6000;let stop=false;"
            "['wheel','touchstart','keydown','mousedown'].forEach(e=>d.addEventListener(e,()=>{stop=true},{once:true,passive:true}));"
            "const id=setInterval(()=>{if(stop||Date.now()>end){clearInterval(id);return;}"
            "const m=d.querySelector('[data-testid=\"stAppScrollToBottomContainer\"]')||d.querySelector('[data-testid=\"stMain\"]');"
            "if(m&&m.scrollTop>0){m.scrollTop=0;}},80);</script>"
        )
        if hasattr(st, "iframe"):  # 새 Streamlit (components.v1.html은 없어질 예정)
            st.iframe(_scroll_js, height=1)
        else:
            import streamlit.components.v1 as components

            components.html(_scroll_js, height=0)
    _nums, _leaders_html = _home_blocks(str(DB_PATH))
    _last = (_nums.get("last_date") or "")[5:].replace("-", ".")
    st.markdown(
        '<div class="hero2">'
        f'<div class="pill"><i></i>2000-01 시즌부터 {_nums["matches"]:,}경기 · {_last} 경기까지 반영 · 매일 업데이트</div>'
        '<div class="kick">ASK · QUERY · ANSWER</div>'
        '<div class="t">궁금한 EPL 기록,<br><em>그냥 물어보세요</em></div>'
        '<div class="s">선수·팀·경기 기록을 실제 데이터에서 찾아 근거와 함께 답해 드려요.</div>'
        '</div>',
        unsafe_allow_html=True,
    )
    # 첫 화면의 큰 질문창 (대화가 시작되면 지금처럼 아래 고정 입력창을 쓴다)
    with st.container(key="hero_search"):
        st.chat_input(
            "예) 손흥민 골 몇 개야?", key="home_q", max_chars=200,
            on_submit=_submit_home, args=("home_q",),
        )
    st.markdown(
        '<div class="hero-hint">평소 말투 그대로 써도 돼요 · 별명(쏘니, 덕배, 맨유)도 알아들어요</div>',
        unsafe_allow_html=True,
    )
    # 지금 진행 중인 EPL 경기 (API-Football 키가 있고 경기가 있을 때만 보인다)
    if _live:
        st.markdown(live_html(_live, ko_name), unsafe_allow_html=True)

    st.markdown(
        '<div class="sec-label">TRY ASKING<b>이렇게 물어볼 수 있어요 · 누르면 바로 질문돼요</b></div>',
        unsafe_allow_html=True,
    )
    with _hbox("qs_grid"):
        for n, (kicker, title, q) in enumerate(QUICK_START):
            with st.container(key=f"qs_card_{n}"):
                st.markdown(
                    f'<div class="qs-kicker">{kicker}</div><div class="qs-title">{title}</div>',
                    unsafe_allow_html=True,
                )
                st.button(f"“{q}”", key=f"qs_{n}", on_click=_ask, args=(q,), use_container_width=True)

    st.markdown(DEMO_HTML, unsafe_allow_html=True)
    st.markdown(STEPS_HTML, unsafe_allow_html=True)

    _up = _upcoming_html(str(DB_PATH), datetime.now().strftime("%Y-%m-%d %H"))
    _cl, _cr = st.columns([3, 2], gap="medium")
    with _cl:
        with st.container(key="home_fx"):
            if _up:
                st.markdown(_up, unsafe_allow_html=True)
    with _cr:
        with st.container(key="home_lead"):
            if _leaders_html:
                st.markdown(_leaders_html, unsafe_allow_html=True)


# =========================================================
# 기존 대화 출력
# =========================================================

for _i, msg in enumerate(st.session_state.messages):
    with st.chat_message(msg["role"]):
        if msg["role"] == "assistant" and msg.get("result"):
            render_answer(msg["result"], msg["content"], _i, is_last=(_i == len(st.session_state.messages) - 1))
        else:
            st.markdown(msg["content"])


# =========================================================
# 질문 입력
# =========================================================

typed_question = st.chat_input(
    "이어서 물어보세요 (200자 이내)",
) if _has_chat else None

pending_question = st.session_state.pop("pending_question", None)
question = typed_question or pending_question


# =========================================================
# 질문 처리
# =========================================================

if question:
    # 현재 질문을 제외한 이전 대화만 LLM history로 전달
    history = [
        {
            "role": msg["role"],
            "content": msg["content"],
        }
        for msg in st.session_state.messages
        if msg["role"] in ("user", "assistant")
    ]

    # 사용자 질문 표시
    user_message = {
        "role": "user",
        "content": question,
    }
    st.session_state.messages.append(user_message)

    with st.chat_message("user"):
        st.markdown(question)

    # 답변 생성
    with st.chat_message("assistant"):
        with st.spinner("EPL 데이터를 분석하고 있습니다..."):
            _t0 = time.monotonic()
            if not check_and_count(st.session_state.session_id):
                # [E08] 호출 한도 초과 (분당 5회 / 하루 200회)
                result = {
                    "sql": "",
                    "columns": [],
                    "rows": [],
                    "answer": None,
                    "answer_source": None,
                    "followups": [],
                    "error": error_message("E08"),
                    "error_code": "E08",
                }
            else:
                try:
                    result = answer_question(
                        question,
                        history=history,
                        max_retries=1,
                    )
                except Exception as exc:
                    result = {
                        "sql": "",
                        "columns": [],
                        "rows": [],
                        "answer": None,
                        "answer_source": None,
                        "followups": [],
                        "error": error_message("E09", str(exc)),
                        "error_code": "E09",
                    }
            _elapsed_ms = (time.monotonic() - _t0) * 1000
            log_query(
                st.session_state.session_id,
                question,
                result,
                _elapsed_ms,
            )
            result["elapsed_ms"] = _elapsed_ms

        # 오류면 "[E01] 안내문구"를, 아니면 답변 문장을 기록에 남긴다
        if result.get("error"):
            if result.get("error_code"):
                assistant_text = str(result["error"])
            else:
                assistant_text = "조회에 실패했습니다. 질문을 조금 다르게 표현해보세요."
        else:
            assistant_text = result.get("answer") or "조회 결과가 없습니다."

        render_answer(result, assistant_text, len(st.session_state.messages), is_last=True)

        if result.get("error"):
            error_lower = str(result["error"]).lower()
            if "quota" in error_lower or "credit" in error_lower:
                st.warning("AI(OpenAI) API 사용량 또는 크레딧을 확인해주세요.")
            elif "rate" in error_lower:
                st.warning("API 요청이 일시적으로 제한되었습니다. 잠시 후 다시 시도해주세요.")
            else:
                st.info("질문 표현을 조금 바꿔 다시 시도해보세요. 예: '손흥민의 EPL 득점 수는?'")

        # 다음 후속 질문을 위한 메시지 저장
        st.session_state.messages.append(
            {
                "role": "assistant",
                "content": assistant_text,
                "result": result,
            }
        )

        # [NEW] 방금 결과에서 나온 후속 질문 추천을 사이드바에 반영
        # (실패했거나 없으면 빈 리스트 -> 다음 렌더링부터는 다시 고정 예시로 복귀)
        st.session_state.followup_questions = result.get("followups") or []

    # 사이드바에 새로 반영된 후속 질문을 즉시 보여주기 위해 재실행
    st.rerun()