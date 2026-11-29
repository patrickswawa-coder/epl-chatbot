"""
승부 예측 과거 시험(백테스트). OpenAI 키 없이 실행된다.

    python tests/prediction_backtest.py            # 2025-26 시즌 평가 (기본 설정)
    python tests/prediction_backtest.py --tune     # 2024-25 시즌으로 설정값 고르기 + 2025-26 평가

시험 방법: 시즌의 경기 하나하나를 '그 경기 전날까지의 결과'만으로 예측하고 실제 결과와 비교한다.
  - 적중률: 홈 승·무승부·원정 승 중 확률이 가장 높은 것이 맞았는지
  - 우세 팀 적중률: '박빙'이 아닌 경기에서 우세로 표시한 팀이 실제로 이겼는지
  - 로그 손실·브라이어 점수: 확률 자체가 얼마나 잘 맞았는지 (낮을수록 좋음)
비교 기준: ① 항상 홈팀 승리로 찍기 ② 직전 시즌들의 홈 승·무·원정 승 비율을 모든 경기에 그대로 쓰기
"""
import argparse
import itertools
import math
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import predict as P  # noqa: E402


def season_matches(matches, start_year):
    lo, hi = f"{start_year}-07-01", f"{start_year + 1}-07-01"
    return [m for m in matches if lo <= m[0] < hi]


def evaluate(matches, start_year, half_life=P.HALF_LIFE_DAYS, ridge=P.RIDGE, prior=P.PROMOTED_PRIOR, rho=P.RHO):
    target = season_matches(matches, start_year)
    models = {}
    rows = []
    for d, h, a, hg, ag in target:
        if d not in models:
            models[d] = P.fit(matches, d, half_life, ridge, prior)
        lh, la = P.expected_goals(models[d], h, a)
        ph, pd, pa = P.outcome_probs(lh, la, rho)
        actual = 0 if hg > ag else (1 if hg == ag else 2)
        rows.append((ph, pd, pa, actual))
    p = np.array([r[:3] for r in rows])
    y = np.array([r[3] for r in rows])
    onehot = np.eye(3)[y]
    acc = float(np.mean(p.argmax(1) == y))
    logloss = float(-np.mean(np.log(p[np.arange(len(y)), y])))
    brier = float(np.mean(np.sum((p - onehot) ** 2, 1)))
    fav = np.abs(p[:, 0] - p[:, 2]) >= P.CLOSE_GAP
    fav_pick = np.where(p[:, 0] > p[:, 2], 0, 2)
    fav_acc = float(np.mean(fav_pick[fav] == y[fav]))
    # 기준
    prev = [m for m in matches if f"{start_year - 3}-07-01" <= m[0] < f"{start_year}-07-01"]
    base = np.array([np.mean([m[3] > m[4] for m in prev]), np.mean([m[3] == m[4] for m in prev]),
                     np.mean([m[3] < m[4] for m in prev])])
    base_ll = float(-np.mean(np.log(base[y])))
    base_brier = float(np.mean(np.sum((base - onehot) ** 2, 1)))
    home_acc = float(np.mean(y == 0))
    return {
        "n": len(y), "acc": acc, "fav_n": int(fav.sum()), "fav_acc": fav_acc, "logloss": logloss, "brier": brier,
        "home_acc": home_acc, "base_ll": base_ll, "base_brier": base_brier,
        "draws": float(np.mean(y == 1)), "pred_draws": float(np.mean(p.argmax(1) == 1)),
        "bins": _bins(p, y),
    }


def _bins(p, y):
    """우세 팀 확률 구간별로 실제 그 팀이 이긴 비율."""
    fav_p = np.maximum(p[:, 0], p[:, 2])
    fav = np.where(p[:, 0] >= p[:, 2], 0, 2)
    out = []
    for lo, hi in ((0, 0.45), (0.45, 0.55), (0.55, 0.65), (0.65, 1.01)):
        sel = (fav_p >= lo) & (fav_p < hi)
        if sel.any():
            out.append((lo, hi, int(sel.sum()), float(np.mean(fav_p[sel])), float(np.mean(fav[sel] == y[sel]))))
    return out


def show(label, r):
    print(f"\n[{label}] {r['n']}경기")
    print(f"  적중률(승·무·패 중 최고 확률)  {r['acc'] * 100:.1f}%   | 기준① 항상 홈 승  {r['home_acc'] * 100:.1f}%")
    print(f"  우세 팀 적중률(박빙 제외 {r['fav_n']}경기)  {r['fav_acc'] * 100:.1f}%")
    print(f"  로그 손실  {r['logloss']:.4f}   | 기준② 과거 비율  {r['base_ll']:.4f}   (낮을수록 좋음)")
    print(f"  브라이어   {r['brier']:.4f}   | 기준② 과거 비율  {r['base_brier']:.4f}")
    print(f"  실제 무승부 비율 {r['draws'] * 100:.1f}% / 무승부를 최고 확률로 낸 비율 {r['pred_draws'] * 100:.1f}%")
    print("  우세 팀 확률 구간별 실제 승리 비율:")
    for lo, hi, n, mp, wr in r["bins"]:
        print(f"    {lo * 100:.0f}~{min(hi, 1) * 100:.0f}%  {n:3d}경기  예측 평균 {mp * 100:.0f}% -> 실제 {wr * 100:.0f}%")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tune", action="store_true")
    args = ap.parse_args()
    matches = P.load_played()
    best = (P.HALF_LIFE_DAYS, P.RIDGE, P.PROMOTED_PRIOR, P.RHO)
    if args.tune:
        print("2019-20~2024-25 여섯 시즌으로 설정값 고르는 중 (평균 로그 손실 기준, 몇 분 걸림)...")
        results = []
        for hl, rg, pr, rho in itertools.product([180, 270], [4.0, 8.0], [0.15, 0.3, 0.45, 0.6], [-0.08]):
            ll = np.mean([evaluate(matches, yr, hl, rg, pr, rho)["logloss"] for yr in range(2019, 2025)])
            results.append((float(ll), hl, rg, pr, rho))
        results.sort()
        for ll, hl, rg, pr, rho in results[:5]:
            print(f"  반감기 {hl}일, 정규화 {rg}, 승격팀 기준 {pr}, rho {rho} -> 로그 손실 {ll:.4f}")
        best = results[0][1:]
        show("조정에 쓴 2024-25 시즌 (참고)", evaluate(matches, 2024, *best))
    print(f"\n사용 설정: 반감기 {best[0]}일, 정규화 {best[1]}, 승격팀 기준 {best[2]}, rho {best[3]}")
    show("평가 2025-26 시즌 (설정 고르는 데 쓰지 않음)", evaluate(matches, 2025, *best))


if __name__ == "__main__":
    main()
