"""Unit tests for the v2.17-A independent anti-overfitting validation referee."""

from __future__ import annotations

import datetime as dt
import math
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from aion.quant.metrics import (
    expected_shortfall,
    marginal_contribution,
    net_alpha,
    turnover_ratio,
)
from aion.quant.overfitting import (
    assess_overfitting_gate,
    deflated_sharpe_ratio,
    estimate_pbo_cscv,
    evaluate_purged_cv,
    multiple_testing_control,
    purged_kfold_splits,
    sample_moments,
)
from aion.quant.strategy_score import evaluate_strategy


def test_purged_kfold_removes_overlapping_labels_and_post_test_embargo() -> None:
    folds = purged_kfold_splits(
        100,
        n_splits=5,
        label_horizon_bars=4,
        embargo_pct=0.03,
    )
    assert len(folds) == 5
    for fold in folds:
        test_set = set(fold.test_indices)
        train_set = set(fold.train_indices)
        assert not (test_set & train_set)
        test_start = min(fold.test_indices)
        test_end = max(fold.test_indices) + 1
        # Any bar j < test_start whose label j + 4 >= test_start must be purged.
        for j in range(max(0, test_start - 4), test_start):
            assert j not in train_set
        # Embargo after test_end (ceil(100 * 0.03) == 3 bars after test span end).
        # Note bars in [test_end, test_end + 4] already overlap test_span_end (test_end - 1 + 4),
        # and bars right after are embargoed if within embargo_range.
        for j in range(test_end, min(100, test_end + 3)):
            assert j not in train_set


def test_purged_kfold_supports_explicit_event_spans() -> None:
    base = dt.datetime(2025, 1, 1, tzinfo=dt.UTC)
    spans = [(base + dt.timedelta(hours=i), base + dt.timedelta(hours=i + 3)) for i in range(40)]
    folds = purged_kfold_splits(40, n_splits=4, event_spans=spans, embargo_bars=2, embargo_pct=0.0)
    first = folds[0]
    assert first.test_indices == tuple(range(0, 10))
    # Test span ends at hour 9 + 3 = 12, so indices 10, 11, 12 overlap test_span_end.
    for idx in (10, 11, 12):
        assert idx not in first.train_indices
    assert first.purged_count == 3


def test_evaluate_purged_cv_with_custom_train_test_callback() -> None:
    # Genuine drift series passes purged CV; random alternating fails.
    drift = [0.004 + (0.001 if i % 2 == 0 else -0.0005) for i in range(120)]
    seen_leakage = False

    def fit_and_eval(train_idx: tuple[int, ...], test_idx: tuple[int, ...]) -> list[float]:
        nonlocal seen_leakage
        if set(train_idx) & set(test_idx):
            seen_leakage = True
        train_mean = sum(drift[i] for i in train_idx) / len(train_idx)
        sign = 1.0 if train_mean > 0 else -1.0
        return [sign * drift[i] for i in test_idx]

    report = evaluate_purged_cv(
        drift,
        evaluator=fit_and_eval,
        n_splits=5,
        label_horizon_bars=3,
        embargo_pct=0.02,
    )
    assert not seen_leakage
    assert report["status"] == "COMPLETED"
    assert report["leakage_detected"] is False
    assert report["total_purged"] > 0
    assert report["passed"] is True
    assert report["mean_oos_sharpe"] is not None and report["mean_oos_sharpe"] > 1.0


def test_pbo_cscv_flags_overfit_noise_and_passes_consistent_hierarchy() -> None:
    n_obs = 160
    # Case 1: Genuine consistent edge hierarchy across all sub-periods -> low PBO.
    consistent_trials = [
        [0.0005 * (k + 1) + 0.001 * math.sin(t * 0.3 + k) for t in range(n_obs)]
        for k in range(6)
    ]
    good_pbo = estimate_pbo_cscv(consistent_trials, n_partitions=8)
    assert good_pbo["status"] == "COMPLETED"
    assert good_pbo["combinations_evaluated"] == 70  # C(8, 4)
    assert good_pbo["pbo"] <= 0.15
    assert good_pbo["passed"] is True

    # Case 2: Regime-inverting spurious trials (first half winners lose in second half & vice versa).
    spurious_trials = []
    for k in range(8):
        row = []
        for t in range(n_obs):
            block = t // 20
            # Alternating sign per block so IS winner systematically underperforms OOS.
            sign = 1.0 if (block + k) % 2 == 0 else -1.5
            row.append(sign * (0.002 + 0.0003 * k) + 0.0005 * math.cos(t + k))
        spurious_trials.append(row)
    bad_pbo = estimate_pbo_cscv(spurious_trials, n_partitions=8)
    assert bad_pbo["status"] == "COMPLETED"
    assert bad_pbo["pbo"] > 0.50
    assert bad_pbo["passed"] is False


def test_deflated_sharpe_ratio_penalizes_multiple_trials_and_fat_tails() -> None:
    single = deflated_sharpe_ratio(1.8, n_obs=250, n_trials=1, periods_per_year=252)
    many = deflated_sharpe_ratio(1.8, n_obs=250, n_trials=200, periods_per_year=252)
    assert single["dsr"] > many["dsr"]
    assert many["benchmark_sharpe"] > single["benchmark_sharpe"]

    # Above the null benchmark (z > 0), negative skewness & high kurtosis widen SE and reduce DSR confidence.
    normal_tails = deflated_sharpe_ratio(2.8, n_obs=250, n_trials=5, skewness=0.0, excess_kurtosis=0.0)
    fat_left_tail = deflated_sharpe_ratio(2.8, n_obs=250, n_trials=5, skewness=-1.5, excess_kurtosis=6.0)
    assert normal_tails["dsr"] > 0.5
    assert fat_left_tail["dsr"] < normal_tails["dsr"]

    skew, kurt = sample_moments([0.01, -0.05, 0.012, 0.009, 0.011, -0.04, 0.01, 0.008])
    assert skew < 0.0
    assert math.isfinite(kurt)


def test_benjamini_hochberg_fdr_and_bonferroni() -> None:
    p_vals = [0.001, 0.012, 0.035, 0.20, 0.85]
    res = multiple_testing_control(p_vals, alpha=0.05)
    assert res["family_size"] == 5
    # BH is less conservative or equal to Bonferroni while controlling FDR:
    assert res["bh_rejected"][0] is True
    assert res["bh_rejected"][1] is True
    assert res["bh_rejected"][-1] is False
    for q, b in zip(res["bh_q_values"], res["bonferroni_p_values"], strict=True):
        assert q <= b + 1e-9


def test_strategy_score_enforces_overfitting_and_marginal_contribution_gates() -> None:
    is_m = {"trade_count": 60}
    oos_m = {
        "trade_count": 30,
        "total_return": 0.18,
        "max_drawdown_pct": 11.0,
        "sharpe": 1.4,
        "sortino": 1.7,
        "win_rate": 0.56,
        "profit_factor": 1.35,
        "calmar": 1.6,
        "max_consecutive_losses": 2,
    }
    overfit = assess_overfitting_gate(
        purged_cv={"status": "COMPLETED", "mean_oos_sharpe": 0.9, "positive_fold_ratio": 0.8, "leakage_detected": False},
        pbo_report={"status": "COMPLETED", "pbo": 0.72},
        dsr_report={"status": "COMPLETED", "dsr": 0.35},
    )
    scored_bad = evaluate_strategy(
        is_m,
        oos_m,
        overfitting=overfit,
        marginal_contribution={"sharpe_delta": -0.25, "return_delta": -0.04},
    )
    assert scored_bad["passed"] is False
    assert "PBO_GATE_FAILED" in scored_bad["failures"]
    assert "DEFLATED_SHARPE_GATE_FAILED" in scored_bad["failures"]
    assert "MARGINAL_CONTRIBUTION_GATE_FAILED" in scored_bad["failures"]
    assert scored_bad["execution_enabled"] is False

    clean_overfit = assess_overfitting_gate(
        purged_cv={"status": "COMPLETED", "mean_oos_sharpe": 1.1, "positive_fold_ratio": 0.8, "leakage_detected": False},
        pbo_report={"status": "COMPLETED", "pbo": 0.18},
        dsr_report={"status": "COMPLETED", "dsr": 0.88},
        fdr_q_value=0.02,
    )
    scored_good = evaluate_strategy(
        is_m,
        oos_m,
        overfitting=clean_overfit,
        marginal_contribution={"sharpe_delta": 0.15, "return_delta": 0.03},
    )
    assert scored_good["passed"] is True
    assert scored_good["gate"] == "PAPER_ELIGIBLE"


def test_extended_phase04_metrics() -> None:
    rets = [0.01, -0.04, 0.015, -0.03, 0.02, 0.005, 0.012, -0.01, 0.018, 0.009]
    bench = [0.005, -0.02, 0.008, -0.015, 0.01, 0.002, 0.006, -0.005, 0.009, 0.004]
    es = expected_shortfall(rets, alpha=0.2)
    assert es is not None and es == pytest.approx(0.035)

    ab = net_alpha(rets, bench, periods_per_year=252)
    assert ab["alpha"] is not None
    assert ab["beta"] is not None and ab["beta"] > 1.5

    trades = [
        SimpleNamespace(quantity=D("2"), entry_price=D("100"), exit_price=D("110")),
        SimpleNamespace(quantity=D("1"), entry_price=D("110"), exit_price=D("105")),
    ]
    assert turnover_ratio(trades, D("1000")) == pytest.approx((420 + 215) / 1000.0)

    mc = marginal_contribution(bench, [0.012, 0.015, -0.002, 0.011, 0.009, 0.014, 0.008, 0.01, 0.013, 0.007])
    assert mc["sharpe_delta"] is not None and mc["sharpe_delta"] > 0
