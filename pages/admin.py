"""관리자 화면: 처리 기록 확인 (비밀번호 필요). 주소: /admin"""
import os
from pathlib import Path

import pandas as pd
import streamlit as st
from dotenv import load_dotenv

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from query_logger import error_counts, read_logs  # noqa: E402
from theme import apply_theme  # noqa: E402

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

st.set_page_config(page_title="관리자 · 처리 기록", page_icon="🛠️", layout="wide")
apply_theme()
st.page_link("app.py", label="챗봇으로 돌아가기")
st.title("관리자 · 처리 기록")


import time  # noqa: E402

import admin_auth  # noqa: E402

if not admin_auth.expected_hash():
    st.warning("Secrets 또는 .env에 ADMIN_PASSWORD_HASH(권장) 또는 ADMIN_PASSWORD를 넣은 뒤 다시 실행하세요.")
    st.stop()

# 자동 로그아웃: 30분 동안 아무 동작이 없으면 다시 로그인
if st.session_state.get("admin_ok") and admin_auth.session_expired(st.session_state.get("admin_active")):
    st.session_state.admin_ok = False
    st.session_state.admin_notice = f"{admin_auth.IDLE_TIMEOUT // 60}분 동안 사용하지 않아 자동으로 로그아웃되었습니다."

if not st.session_state.get("admin_ok"):
    if st.session_state.get("admin_notice"):
        st.info(st.session_state.pop("admin_notice"))
    remain = admin_auth.lock_remaining()
    if remain:
        st.error(f"로그인에 연속으로 실패해 잠겨 있습니다. 약 {(remain + 59) // 60}분 뒤에 다시 시도하세요.")
        st.stop()
    # 폼으로 받아야 화면이 새로 그려질 때 같은 비밀번호가 다시 제출되지 않는다
    with st.form("admin_login", clear_on_submit=True):
        pw = st.text_input("관리자 비밀번호", type="password")
        submitted = st.form_submit_button("로그인")
    if submitted:
        ok, msg = admin_auth.try_login(pw)
        if ok:
            st.session_state.admin_ok = True
            st.session_state.admin_active = time.time()
            st.rerun()
        st.error(msg)
    st.stop()

st.session_state.admin_active = time.time()  # 관리자 화면에서 무언가 할 때마다 시간을 새로 잰다
_c1, _c2 = st.columns([5, 1])
_c1.caption(f"로그인 상태 · {admin_auth.IDLE_TIMEOUT // 60}분 동안 사용하지 않으면 자동으로 로그아웃됩니다.")
if _c2.button("로그아웃", use_container_width=True):
    st.session_state.admin_ok = False
    st.rerun()

with st.expander("실시간 경기 카드 연결 상태 (API-Football)", expanded=False):
    import live_scores

    st.caption("키 값은 표시하지 않습니다. 이 확인 요청은 하루 무료 한도(100회)에 포함되지 않습니다.")
    if st.button("키 확인하기"):
        info = live_scores.check_key()
        (st.success if info["ok"] else st.error)(info["message"])
        k1, k2, k3 = st.columns(3)
        k1.metric("키 인식", "있음" if info["has_key"] else "없음")
        k2.metric("오늘 사용(계정 전체)", "-" if info["used"] is None else f"{info['used']} / {info['limit']}")
        k3.metric("앱이 오늘 요청한 횟수", info["calls_today"])
        if info["last_error"]:
            st.warning(f"마지막 실시간 조회 오류: {info['last_error']}")

cols, rows = read_logs(500)
if not rows:
    st.info("아직 처리 기록이 없습니다. 메인 화면에서 질문을 해보세요.")
    st.stop()

df = pd.DataFrame(rows, columns=cols)
df["처리 방식"] = (
    df["sql_text"].fillna("").str.startswith("-- FAST PATH").map({True: "빠른 경로", False: "GPT 경로"})
)
c1, c2, c3, c4 = st.columns(4)
c1.metric("총 질문 수", len(df))
c2.metric("오류 발생", int(df["error_code"].notna().sum()))
c3.metric("평균 응답(ms)", int(df["latency_ms"].mean()))
c4.metric("빠른 경로 비율", f"{(df['처리 방식'] == '빠른 경로').mean() * 100:.0f}%")

st.subheader("처리 방식별 비교")
by_path = (
    df.groupby("처리 방식")
    .agg(질문수=("question", "count"), 평균_응답ms=("latency_ms", "mean"), 오류=("error_code", lambda x: int(x.notna().sum())))
    .round(0)
)
st.dataframe(by_path, use_container_width=True)

st.subheader("자주 묻는 질문 TOP 10")
top_q = df["question"].value_counts().head(10).rename_axis("질문").reset_index(name="횟수")
st.dataframe(top_q, use_container_width=True, hide_index=True)

failed = df[df["error_code"].notna()][["created_at", "question", "error_code", "answer_preview"]]
if not failed.empty:
    st.subheader("실패·주의 질문")
    st.dataframe(failed, use_container_width=True, hide_index=True)

st.subheader("오류 코드별 건수")
ec = pd.DataFrame(error_counts(), columns=["코드", "건수"]).set_index("코드")
st.bar_chart(ec, color="#C6FF3D")

st.subheader("최근 기록")
st.dataframe(df, use_container_width=True, hide_index=True)
st.download_button(
    "CSV 내려받기", df.to_csv(index=False).encode("utf-8-sig"), "query_logs.csv", "text/csv"
)
