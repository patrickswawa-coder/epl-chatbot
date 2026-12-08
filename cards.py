"""빠른 경로 결과 카드(프로필·시즌별 골·선수 비교·팀 상대전적·선수 티어)를 HTML 문자열로 만든다.

주의: st.markdown으로 그릴 때 빈 줄이나 4칸 이상 들여쓰기가 있으면 코드 블록으로 깨지므로
모든 HTML은 줄바꿈 없이 한 줄로 이어 붙인다. 스타일은 theme.py의 .pcard 계열 클래스.
"""
from __future__ import annotations

from database.db_utils import MATCH_SEASON_FROM

from html import escape


def _season_long(code: str) -> str:
    return f"20{code[:2]}-{code[2:]}"


def _fmt(n) -> str:
    return f"{int(n):,}"


def _profile_html(card: dict) -> str:
    seasons = card.get("by_season") or []
    peak = max((g for _, g in seasons), default=0) or 1
    best = set(card.get("best_seasons") or [])
    is_seasons = card.get("type") == "seasons"

    bars = []
    for code, g in seasons:
        hi = " hi" if code in best else ""
        pct = max(4, round(g / peak * 100))
        long_lbl = f"{code[:2]}-{code[2:]}"
        bars.append(
            f'<div class="bcol"><span class="bv{hi}">{g}</span>'
            f'<div class="btrack"><div class="bfill{hi}" style="height:{pct}%"></div></div>'
            f'<span class="bl{hi}"><span class="long">{long_lbl}</span><span class="short">{code[2:]}</span></span></div>'
        )

    kicker = "GOALS BY SEASON · FROM DATABASE" if is_seasons else "PLAYER PROFILE · FROM DATABASE"
    stats = (
        f'<div class="stat3"><div class="cell"><div class="n hi">{_fmt(card["goals"])}</div><div class="l">통산 골</div></div>'
        f'<div class="cell"><div class="n">{_fmt(card["assists"])}</div><div class="l">통산 어시스트</div></div>'
        f'<div class="cell"><div class="n">{_fmt(card["seasons_scored"])}</div><div class="l">골을 넣은 시즌 수</div></div></div>'
    )
    return (
        '<div class="pcard">'
        '<div class="pcard-head"><div>'
        f'<div class="pcard-kicker">{kicker}</div>'
        f'<div class="pcard-name">{escape(card["name_ko"])}</div>'
        f'<div class="pcard-en">{escape(card["name_en"].upper())}</div></div>'
        '<div class="pcard-sub">프리미어리그<br>2014-15 시즌 이후 기록 기준</div></div>'
        f"{stats}"
        '<div class="pcard-sec"><div class="pcard-kicker mute">GOALS BY SEASON · 시즌별 골</div>'
        f'<div class="bars">{"".join(bars)}</div>'
        '<div class="bnote">시즌 종료 연도 기준 (예: 22 = 2021-22)</div></div>'
        "</div>"
    )


def _compare_html(card: dict) -> str:
    a, b = card["players"]
    rows_def = [
        ("통산 골", "goals"),
        ("통산 어시스트", "assists"),
        ("골을 넣은 시즌 수", "seasons_scored"),
        ("한 시즌 최다 골", "best_goals"),
    ]
    rows = []
    for label, key in rows_def:
        va, vb = a[key], b[key]
        top = max(va, vb) or 1
        hia = " hi" if va >= vb else ""
        hib = " hi" if vb >= va else ""
        # 막대는 값(숫자) 자리를 남기기 위해 칸의 70%까지만 쓴다
        wa, wb = max(3, round(va / top * 70)), max(3, round(vb / top * 70))
        rows.append(
            f'<div class="cmp-row"><div class="cmp-label">{label}</div><div class="cmp-bars">'
            f'<div class="cmp-side left"><span class="cv{hia}">{_fmt(va)}</span>'
            f'<div class="cfill{hia}" style="width:{wa}%"></div></div>'
            f'<div class="cmp-side right"><div class="cfill{hib}" style="width:{wb}%"></div>'
            f'<span class="cv{hib}">{_fmt(vb)}</span></div></div></div>'
        )
    return (
        '<div class="pcard">'
        '<div class="pcard-head"><div>'
        '<div class="pcard-kicker">PLAYER COMPARISON · FROM DATABASE</div></div>'
        '<div class="pcard-sub">프리미어리그 · 2014-15 시즌 이후 기록 기준</div></div>'
        '<div class="cmp-names">'
        f'<div class="cmp-name left"><div class="pcard-name sm">{escape(a["name_ko"])}</div><div class="pcard-en">{escape(a["name_en"].upper())}</div></div>'
        f'<div class="cmp-name"><div class="pcard-name sm">{escape(b["name_ko"])}</div><div class="pcard-en">{escape(b["name_en"].upper())}</div></div>'
        "</div>"
        f'{"".join(rows)}'
        "</div>"
    )


def _h2h_html(card: dict) -> str:
    total = card["w"] + card["d"] + card["l"] or 1
    recent = []
    for r in card["recent"]:
        a_goals = r["hs"] if r["a_home"] else r["as"]
        b_goals = r["as"] if r["a_home"] else r["hs"]
        win = " hi" if a_goals > b_goals else ""
        recent.append(
            f'<div class="rrow"><span class="rd">{escape(r["date"])}</span>'
            f'<span class="rh">{escape(r["home"])}</span>'
            f'<span class="rs{win}">{r["hs"]} - {r["as"]}</span>'
            f'<span class="ra">{escape(r["away"])}</span></div>'
        )
    return (
        '<div class="pcard">'
        '<div class="pcard-head"><div><div class="pcard-kicker">HEAD TO HEAD · FROM DATABASE</div></div>'
        f'<div class="pcard-sub">프리미어리그 · {MATCH_SEASON_FROM} 시즌 이후 {card["total"]}경기</div></div>'
        '<div class="h2h-top">'
        f'<div class="h2h-team"><div class="pcard-name sm">{escape(card["a"])}</div><div class="pcard-en">{escape(card["a_en"].upper())}</div></div>'
        f'<div class="h2h-score"><span class="hi">{card["gf"]}</span><i>:</i><span>{card["ga"]}</span></div>'
        f'<div class="h2h-team r"><div class="pcard-name sm">{escape(card["b"])}</div><div class="pcard-en">{escape(card["b_en"].upper())}</div></div>'
        "</div>"
        '<div class="h2h-cap">통산 득점 합계</div>'
        '<div class="wdl-wrap"><div class="wdl">'
        f'<div class="w" style="flex:{card["w"]} 1 0"></div>'
        f'<div class="d" style="flex:{card["d"]} 1 0"></div>'
        f'<div class="l" style="flex:{card["l"]} 1 0"></div></div>'
        '<div class="wdl-l">'
        f'<span><b class="hi">{card["w"]}</b> {escape(card["a"])} 승</span>'
        f'<span><b>{card["d"]}</b> 무</span>'
        f'<span><b>{card["l"]}</b> {escape(card["b"])} 승</span></div></div>'
        '<div class="pcard-sec"><div class="pcard-kicker mute">RECENT 5 · 최근 5경기</div>'
        f'<div class="recent">{"".join(recent)}</div></div>'
        "</div>"
    )


# ---------------------------------------------------------------- 경기 일정·승부 예측
_FORM_KO = {"W": "승", "D": "무", "L": "패"}


def _pct(x: float) -> str:
    return f"{round(x * 100)}%"


def _probbar(p: dict, fav: str | None) -> str:
    """홈 승·무승부·원정 승 확률 막대 (한 줄)."""
    segs = []
    for key, cls, val in (("home", "w", p["p_home"]), ("draw", "d", p["p_draw"]), ("away", "l", p["p_away"])):
        hi = " fav" if key == fav else ""
        segs.append(f'<div class="{cls}{hi}" style="flex:{max(val, 0.04):.3f} 1 0"><span>{_pct(val)}</span></div>')
    return f'<div class="pbar">{"".join(segs)}</div>'


def _chip(tier: str, text: str) -> str:
    return f'<span class="vchip {tier}">{escape(text)}</span>'


def _fixtures_html(card: dict) -> str:
    rows = []
    for f in card["fixtures"]:
        rows.append(
            f'<div class="fxrow"><span class="fxt">{escape(f["kickoff"])}</span>'
            f'<span class="fxh{" fav" if f["fav"] == "home" else ""}">{escape(f["home_ko"])}</span>'
            f'{_probbar(f, f["fav"])}'
            f'<span class="fxa{" fav" if f["fav"] == "away" else ""}">{escape(f["away_ko"])}</span>'
            f'{_chip(f["tier"], f["verdict"])}</div>'
        )
    title = card.get("title") or "다가오는 경기"
    return (
        '<div class="pcard fxcard">'
        f'<div class="pcard-head"><div><div class="pcard-kicker">UPCOMING · {escape(title)}</div></div>'
        '<div class="pcard-sub">한국 시각 · 막대는 홈 승 / 무 / 원정 승 확률</div></div>'
        f'<div class="fxlist">{"".join(rows)}</div>'
        '<div class="pnote">확률은 과거 경기 결과로 계산한 예측이며 실제 결과와 다를 수 있습니다. 부상·이적 등은 반영하지 않습니다.</div>'
        "</div>"
    )


def _form_html(form: list[str]) -> str:
    if not form:
        return '<span class="fm none">기록 없음</span>'
    return "".join(f'<span class="fm {r}">{_FORM_KO[r]}</span>' for r in form)


def _prediction_html(card: dict) -> str:
    p = card
    fav = p["fav"]
    when = f'{escape(p["kickoff"])} 킥오프' if p.get("kickoff") else "일정에 없는 가상 대결 (앞 팀 홈 경기 기준)"
    hs, as_ = p["likely_score"]
    return (
        '<div class="pcard predcard">'
        '<div class="pcard-head"><div><div class="pcard-kicker">MATCH PREDICTION · 과거 경기 기반 확률</div></div>'
        f'<div class="pcard-sub">{when}</div></div>'
        '<div class="pred-top">'
        f'<div class="pred-team{" fav" if fav == "home" else ""}"><div class="pcard-name sm">{escape(p["home_ko"])}</div><div class="pcard-en">HOME</div></div>'
        f'<div class="pred-mid">{_chip(p["tier"], p["verdict"])}</div>'
        f'<div class="pred-team r{" fav" if fav == "away" else ""}"><div class="pcard-name sm">{escape(p["away_ko"])}</div><div class="pcard-en">AWAY</div></div>'
        "</div>"
        '<div class="pred-probs">'
        f'<div class="pp{" fav" if fav == "home" else ""}"><b>{_pct(p["p_home"])}</b><span>{escape(p["home_ko"])} 승</span></div>'
        f'<div class="pp"><b>{_pct(p["p_draw"])}</b><span>무승부</span></div>'
        f'<div class="pp{" fav" if fav == "away" else ""}"><b>{_pct(p["p_away"])}</b><span>{escape(p["away_ko"])} 승</span></div>'
        "</div>"
        f'<div class="pred-bar">{_probbar(p, fav)}</div>'
        '<div class="pred-info">'
        f'<div><span class="k">예상 득점</span><span class="v">{p["xg_home"]:.1f} : {p["xg_away"]:.1f}</span></div>'
        f'<div><span class="k">가장 가능성 높은 스코어</span><span class="v">{hs} - {as_}</span></div>'
        f'<div><span class="k">{escape(p["home_ko"])} 최근 5경기</span><span class="v">{_form_html(p["form_home"])}</span></div>'
        f'<div><span class="k">{escape(p["away_ko"])} 최근 5경기</span><span class="v">{_form_html(p["form_away"])}</span></div>'
        "</div>"
        '<div class="pnote">푸아송 모델: 팀별 공격·수비력과 홈 이점을 최근 3년 경기로 계산(최근 경기일수록 크게 반영). '
        '확률 예측이며 실제 결과와 다를 수 있습니다. 부상·이적 등은 반영하지 않습니다.</div>'
        "</div>"
    )


def _tier_badge(tier: str, big: bool = False) -> str:
    return f'<span class="tbadge t{tier.lower()}{" big" if big else ""}">{escape(tier)}</span>'


def _tier_html(card: dict) -> str:
    """선수 한 명의 티어 카드: 티어·점수·순위, 다섯 지표 막대, 핵심 기록, 시즌별 공격포인트."""
    metrics = "".join(
        f'<div class="tmet"><div class="tmet-h"><span>{escape(m["label"])} <i>· {m["weight"]}%</i></span>'
        f'<b>{m["value"]}</b></div>'
        f'<div class="tmet-track"><div class="tmet-fill{" hi" if m["value"] >= 80 else ""}" style="width:{max(2, m["value"])}%"></div></div>'
        f'<div class="tmet-d">{escape(m["desc"])}</div></div>'
        for m in card["metrics"]
    )
    seasons = card.get("by_season") or []
    top = max((g + a for _, g, a in seasons), default=0) or 1
    bars = []
    for code, g, a in seasons:
        v = g + a
        hi = " hi" if v == card["peak"] else ""
        bars.append(
            f'<div class="bcol"><span class="bv{hi}">{v}</span>'
            f'<div class="btrack"><div class="bfill{hi}" style="height:{max(4, round(v / top * 100))}%"></div></div>'
            f'<span class="bl{hi}"><span class="long">{code[:2]}-{code[2:]}</span><span class="short">{code[2:]}</span></span></div>'
        )
    stats = (
        '<div class="stat4">'
        f'<div class="cell"><div class="n hi">{_fmt(card["goals"])}</div><div class="l">골</div></div>'
        f'<div class="cell"><div class="n">{_fmt(card["assists"])}</div><div class="l">도움</div></div>'
        f'<div class="cell"><div class="n">{_fmt(card["peak"])}</div><div class="l">최고 시즌 ({_season_long(card["peak_season"])[2:]})</div></div>'
        f'<div class="cell"><div class="n">{card["avg"]}</div><div class="l">시즌 평균</div></div></div>'
    )
    return (
        '<div class="pcard tiercard">'
        '<div class="pcard-head"><div class="tier-id">'
        f'{_tier_badge(card["tier"], big=True)}<div>'
        '<div class="pcard-kicker">PLAYER TIER · 공격 기여 티어</div>'
        f'<div class="pcard-name">{escape(card["name_ko"])}</div>'
        f'<div class="pcard-en">{escape(card["name_en"].upper())}</div></div></div>'
        f'<div class="tier-score"><span class="k">TOTAL SCORE</span><span class="v">{card["score"]}</span>'
        f'<span class="r">{card["total"]}명 중 <b>{card["rank"]}위</b></span></div></div>'
        f'{stats}'
        f'<div class="pcard-sec"><div class="tmets">{metrics}</div></div>'
        '<div class="pcard-sec"><div class="pcard-kicker mute">POINTS BY SEASON · 시즌별 공격포인트</div>'
        f'<div class="bars">{"".join(bars)}</div>'
        '<div class="bnote">시즌 종료 연도 기준 (예: 22 = 2021-22)</div></div>'
        f'<div class="pnote">주 소속 {escape(card.get("team_ko") or "-")} · 출전 시간·수비 기록이 없어 공격 기여만 평가합니다. '
        '2014-15 시즌 이후 기록 기준.</div>'
        "</div>"
    )


def _tier_table_html(card: dict) -> str:
    """티어표: 티어마다 한 줄, 선수 이름 칩(점수 포함)."""
    rows = []
    for grp in card["groups"]:
        chips = "".join(
            f'<span class="tchip{" on" if p["hi"] else ""}"><b>{escape(p["ko"])}</b><i>{p["score"]:.1f}</i></span>'
            for p in grp["players"]
        )
        more = f'<span class="tmore">외 {grp["more"]}명</span>' if grp["more"] > 0 else ""
        rows.append(
            '<div class="trow">'
            f'<div class="tlead t{grp["tier"].lower()}"><b>{escape(grp["tier"])}</b>'
            f'<span>{escape(grp["range"])}</span><span>{grp["count"]}명</span></div>'
            f'<div class="tchips">{chips}{more}</div></div>'
        )
    hidden = card.get("hidden_c") or 0
    tail = f"C티어 {hidden}명은 생략했습니다. " if hidden else ""
    return (
        '<div class="pcard tiertable">'
        '<div class="pcard-head"><div><div class="pcard-kicker">PLAYER TIERS · 공격 기여 티어</div>'
        '<div class="pcard-name sm">선수 티어표</div></div>'
        f'<div class="pcard-sub">공격포인트 20개 이상 {card["total"]}명<br>2014-15 시즌 이후 기록 기준</div></div>'
        f'<div class="trows">{"".join(rows)}</div>'
        f'<div class="pnote">{tail}숫자는 100점 만점 종합 점수입니다. 출전 시간·수비 기록이 없어 공격 기여만 평가합니다.</div>'
        "</div>"
    )


def card_html(card: dict | None) -> str | None:
    """카드 데이터 -> HTML. 알 수 없는 유형이면 None."""
    if not card:
        return None
    kind = card.get("type")
    if kind in ("profile", "seasons"):
        return _profile_html(card)
    if kind == "compare":
        return _compare_html(card)
    if kind == "h2h":
        return _h2h_html(card)
    if kind == "fixtures":
        return _fixtures_html(card)
    if kind == "prediction":
        return _prediction_html(card)
    if kind == "tier":
        return _tier_html(card)
    if kind == "tier_table":
        return _tier_table_html(card)
    return None
