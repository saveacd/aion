"""Independent anti-overfitting validation referee (v2.17-A).

Implements deterministic, model-free statistical referees isolated from LLM
agents:

1. Purged K-Fold Cross-Validation with Embargo (López de Prado, 2018)
2. Probability of Backtest Overfitting via Combinatorially Symmetric
   Cross-Validation (PBO / CSCV — Bailey, Borwein, López de Prado & Zhu, 2017)
3. Deflated Sharpe Ratio (DSR — Bailey & López de Prado, 2014)
4. Multiple Hypothesis Testing Control (Benjamini–Hochberg FDR & Bonferroni)

This module never places orders, modifies risk limits, or enables execution.
"""

from __future__ import annotations

import datetime as dt
import itertools
import math
import statistics
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from aion.quant import metrics

EULER_GAMMA = 0.5772156649015329


@dataclass(frozen=True, slots=True)
class PurgedFold:
    fold: int
    train_indices: tuple[int, ...]
    test_indices: tuple[int, ...]
    purged_count: int
    embargoed_count: int


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Acklam rational approximation for standard normal inverse CDF."""
    if not (0.0 < p < 1.0):
        raise ValueError(f"probability p must be in (0, 1), got {p}")
    a = (
        -3.969683028665376e01,
        2.209460984245205e02,
        -2.759285104469687e02,
        1.383577518672690e02,
        -3.066479806614716e01,
        2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01,
        1.615858368580409e02,
        -1.556989798598866e02,
        6.680131188771972e01,
        -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e00,
        -2.549732539343734e00,
        4.374664141464968e00,
        2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e00,
        3.754408661907416e00,
    )
    plow = 0.02425
    phigh = 1.0 - plow
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    if p <= phigh:
        q = p - 0.5
        r = q * q
        return (
            (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5])
            * q
            / (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)
        )
    q = math.sqrt(-2.0 * math.log(1.0 - p))
    return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
        (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
    )


def purged_kfold_splits(
    n_samples: int,
    *,
    n_splits: int = 5,
    label_horizon_bars: int = 1,
    embargo_pct: float = 0.01,
    embargo_bars: int = 0,
    event_spans: Sequence[tuple[dt.datetime, dt.datetime]] | None = None,
) -> list[PurgedFold]:
    """Generate K contiguous test folds with label-overlap purging and post-test embargo."""
    if n_splits < 2:
        raise ValueError("n_splits must be >= 2")
    if n_samples < n_splits * 4:
        raise ValueError(f"n_samples ({n_samples}) must be >= {n_splits * 4} for {n_splits}-fold purged CV")
    if label_horizon_bars < 1:
        raise ValueError("label_horizon_bars must be >= 1")
    if not (0.0 <= embargo_pct < 0.5):
        raise ValueError("embargo_pct must be in [0.0, 0.5)")
    if embargo_bars < 0:
        raise ValueError("embargo_bars must be >= 0")
    if event_spans is not None and len(event_spans) != n_samples:
        raise ValueError("event_spans length must match n_samples")

    embargo_width = max(embargo_bars, math.ceil(n_samples * embargo_pct) if embargo_pct > 0 else 0)

    if event_spans is not None:
        spans = [(start, max(start, end)) for start, end in event_spans]
    else:
        base = dt.datetime(2020, 1, 1, tzinfo=dt.UTC)
        spans = [
            (
                base + dt.timedelta(minutes=i),
                base + dt.timedelta(minutes=min(n_samples - 1, i + label_horizon_bars)),
            )
            for i in range(n_samples)
        ]

    base_size, remainder = divmod(n_samples, n_splits)
    folds: list[PurgedFold] = []
    cursor = 0
    for fold_idx in range(n_splits):
        fold_size = base_size + (1 if fold_idx < remainder else 0)
        test_start = cursor
        test_end = cursor + fold_size
        cursor = test_end

        test_indices = tuple(range(test_start, test_end))
        test_span_start = min(spans[i][0] for i in test_indices)
        test_span_end = max(spans[i][1] for i in test_indices)
        embargo_range = set(range(test_end, min(n_samples, test_end + embargo_width)))

        train_list: list[int] = []
        purged_count = 0
        embargoed_count = 0
        for idx in range(n_samples):
            if test_start <= idx < test_end:
                continue
            obs_start, obs_end = spans[idx]
            overlaps_test = obs_start <= test_span_end and obs_end >= test_span_start
            if overlaps_test:
                purged_count += 1
                continue
            if idx in embargo_range:
                embargoed_count += 1
                continue
            train_list.append(idx)

        folds.append(
            PurgedFold(
                fold=fold_idx + 1,
                train_indices=tuple(train_list),
                test_indices=test_indices,
                purged_count=purged_count,
                embargoed_count=embargoed_count,
            )
        )
    return folds


def evaluate_purged_cv(
    returns_or_samples: Sequence[float | Decimal | Any],
    evaluator: Callable[[ tuple[int, ...], tuple[int, ...] ], Sequence[float | Decimal]] | None = None,
    *,
    n_splits: int = 5,
    label_horizon_bars: int = 1,
    embargo_pct: float = 0.01,
    embargo_bars: int = 0,
    periods_per_year: int = 365,
    event_spans: Sequence[tuple[dt.datetime, dt.datetime]] | None = None,
) -> dict[str, Any]:
    """Run Purged K-Fold CV with Embargo and summarize out-of-fold stability."""
    n_samples = len(returns_or_samples)
    if n_samples < max(20, n_splits * 4):
        return {
            "status": "INSUFFICIENT_SAMPLES",
            "n_samples": n_samples,
            "n_splits": n_splits,
            "passed": False,
        }
    folds = purged_kfold_splits(
        n_samples,
        n_splits=n_splits,
        label_horizon_bars=label_horizon_bars,
        embargo_pct=embargo_pct,
        embargo_bars=embargo_bars,
        event_spans=event_spans,
    )

    fold_reports: list[dict[str, Any]] = []
    fold_sharpes: list[float] = []
    all_oos_returns: list[float] = []
    leakage_detected = False

    for fold in folds:
        if set(fold.train_indices) & set(fold.test_indices):
            leakage_detected = True
        if not fold.train_indices:
            return {
                "status": "EMPTY_TRAIN_FOLD",
                "fold": fold.fold,
                "passed": False,
            }
        if evaluator is not None:
            raw_test = evaluator(fold.train_indices, fold.test_indices)
        else:
            raw_test = [returns_or_samples[i] for i in fold.test_indices]
        test_returns = [float(x) for x in raw_test if x is not None and math.isfinite(float(x))]
        all_oos_returns.extend(test_returns)
        sr = metrics.sharpe(test_returns, periods_per_year=periods_per_year)
        mean_ret = statistics.fmean(test_returns) if test_returns else 0.0
        if sr is not None:
            fold_sharpes.append(sr)
        fold_reports.append(
            {
                "fold": fold.fold,
                "train_size": len(fold.train_indices),
                "test_size": len(fold.test_indices),
                "purged_count": fold.purged_count,
                "embargoed_count": fold.embargoed_count,
                "oos_sharpe": round(sr, 6) if sr is not None else None,
                "oos_mean_return": round(mean_ret, 8),
            }
        )

    mean_sr = statistics.fmean(fold_sharpes) if fold_sharpes else None
    median_sr = statistics.median(fold_sharpes) if fold_sharpes else None
    pos_ratio = (
        sum(1 for sr in fold_sharpes if sr > 0.0) / len(fold_sharpes)
        if fold_sharpes
        else 0.0
    )
    pooled_sr = metrics.sharpe(all_oos_returns, periods_per_year=periods_per_year)
    return {
        "status": "COMPLETED",
        "n_samples": n_samples,
        "n_splits": n_splits,
        "label_horizon_bars": label_horizon_bars,
        "embargo_pct": embargo_pct,
        "total_purged": sum(f.purged_count for f in folds),
        "total_embargoed": sum(f.embargoed_count for f in folds),
        "leakage_detected": leakage_detected,
        "mean_oos_sharpe": round(mean_sr, 6) if mean_sr is not None else None,
        "median_oos_sharpe": round(median_sr, 6) if median_sr is not None else None,
        "pooled_oos_sharpe": round(pooled_sr, 6) if pooled_sr is not None else None,
        "positive_fold_ratio": round(pos_ratio, 6),
        "folds": fold_reports,
        "passed": (
            not leakage_detected
            and mean_sr is not None
            and mean_sr > 0.0
            and pos_ratio >= 0.5
        ),
    }


def _trial_score(values: Sequence[float], periods_per_year: int) -> float:
    if len(values) < 2:
        return values[0] if values else 0.0
    mean = math.fsum(values) / len(values)
    var = math.fsum((v - mean) ** 2 for v in values) / (len(values) - 1)
    if var <= 1e-18:
        return mean * math.sqrt(periods_per_year)
    return (mean / math.sqrt(var)) * math.sqrt(periods_per_year)


def _average_rank(target_idx: int, scores: Sequence[float]) -> float:
    """1-indexed average rank (1 = lowest, N = highest)."""
    target = scores[target_idx]
    less = sum(1 for s in scores if s < target - 1e-12)
    ties = sum(1 for s in scores if abs(s - target) <= 1e-12)
    return less + (ties + 1) / 2.0


def estimate_pbo_cscv(
    trial_returns: Sequence[Sequence[float | Decimal]],
    *,
    n_partitions: int = 8,
    max_combinations: int = 252,
    periods_per_year: int = 365,
) -> dict[str, Any]:
    """Estimate Probability of Backtest Overfitting (PBO) via CSCV.

    ``trial_returns`` has shape ``[n_trials][n_observations]`` where ``n_trials >= 2``
    and all trials share the same chronological observation grid.
    """
    n_trials = len(trial_returns)
    if n_trials < 2:
        return {
            "status": "INSUFFICIENT_TRIALS",
            "n_trials": n_trials,
            "pbo": None,
            "passed": False,
        }
    lengths = {len(row) for row in trial_returns}
    if len(lengths) != 1:
        raise ValueError("all trial return series must have identical length")
    n_obs = next(iter(lengths))
    if n_partitions < 4 or n_partitions % 2 != 0:
        raise ValueError("n_partitions must be an even integer >= 4")
    if max_combinations < 4:
        raise ValueError("max_combinations must be >= 4")
    block_len = n_obs // n_partitions
    if block_len < 4:
        return {
            "status": "INSUFFICIENT_OBSERVATIONS",
            "n_trials": n_trials,
            "n_observations": n_obs,
            "n_partitions": n_partitions,
            "pbo": None,
            "passed": False,
        }

    usable_len = block_len * n_partitions
    blocks: list[list[list[float]]] = []
    for part in range(n_partitions):
        start = part * block_len
        end = start + block_len
        blocks.append([[float(trial_returns[t][i]) for i in range(start, end)] for t in range(n_trials)])

    half = n_partitions // 2
    all_combos = list(itertools.combinations(range(n_partitions), half))
    if len(all_combos) > max_combinations:
        step = len(all_combos) / max_combinations
        combos = [all_combos[min(len(all_combos) - 1, int(round(i * step)))] for i in range(max_combinations)]
        # Deduplicate while preserving deterministic order.
        combos = list(dict.fromkeys(combos))
    else:
        combos = all_combos

    all_parts = tuple(range(n_partitions))
    logits: list[float] = []
    is_winner_scores: list[float] = []
    oos_winner_scores: list[float] = []

    for is_parts in combos:
        is_set = set(is_parts)
        oos_parts = [p for p in all_parts if p not in is_set]

        is_scores: list[float] = []
        oos_scores: list[float] = []
        for trial_idx in range(n_trials):
            is_series = [val for p in is_parts for val in blocks[p][trial_idx]]
            oos_series = [val for p in oos_parts for val in blocks[p][trial_idx]]
            is_scores.append(_trial_score(is_series, periods_per_year))
            oos_scores.append(_trial_score(oos_series, periods_per_year))

        best_idx = max(range(n_trials), key=lambda idx: (is_scores[idx], -idx))
        rank = _average_rank(best_idx, oos_scores)
        omega = min(max(rank / (n_trials + 1.0), 1e-6), 1.0 - 1e-6)
        logit = math.log(omega / (1.0 - omega))

        logits.append(logit)
        is_winner_scores.append(is_scores[best_idx])
        oos_winner_scores.append(oos_scores[best_idx])

    pbo = sum(1 for val in logits if val <= 0.0) / len(logits)
    prob_oos_loss = sum(1 for val in oos_winner_scores if val <= 0.0) / len(oos_winner_scores)

    slope = 0.0
    if len(is_winner_scores) >= 2:
        mean_x = statistics.fmean(is_winner_scores)
        mean_y = statistics.fmean(oos_winner_scores)
        denom = math.fsum((x - mean_x) ** 2 for x in is_winner_scores)
        if denom > 1e-12:
            slope = math.fsum(
                (x - mean_x) * (y - mean_y)
                for x, y in zip(is_winner_scores, oos_winner_scores, strict=True)
            ) / denom

    return {
        "status": "COMPLETED",
        "n_trials": n_trials,
        "n_observations": usable_len,
        "n_partitions": n_partitions,
        "combinations_evaluated": len(logits),
        "pbo": round(pbo, 6),
        "prob_oos_loss": round(prob_oos_loss, 6),
        "mean_logit": round(statistics.fmean(logits), 6),
        "median_logit": round(statistics.median(logits), 6),
        "degradation_slope": round(slope, 6),
        "passed": pbo <= 0.50 and prob_oos_loss < 0.50,
    }


def sample_moments(returns: Sequence[float | Decimal]) -> tuple[float, float]:
    """Return ``(skewness, excess_kurtosis)`` for a return series."""
    xs = [float(x) for x in returns if x is not None and math.isfinite(float(x))]
    n = len(xs)
    if n < 4:
        return 0.0, 0.0
    mean = math.fsum(xs) / n
    m2 = math.fsum((x - mean) ** 2 for x in xs) / n
    if m2 <= 1e-18:
        return 0.0, 0.0
    sd = math.sqrt(m2)
    skew = (math.fsum(((x - mean) / sd) ** 3 for x in xs) / n)
    excess_kurt = (math.fsum(((x - mean) / sd) ** 4 for x in xs) / n) - 3.0
    return skew, excess_kurt


def deflated_sharpe_ratio(
    observed_sharpe: float,
    *,
    n_obs: int,
    n_trials: int = 1,
    skewness: float = 0.0,
    excess_kurtosis: float = 0.0,
    trial_sharpe_std: float | None = None,
    periods_per_year: int = 365,
) -> dict[str, Any]:
    """Bailey & López de Prado (2014) Deflated Sharpe Ratio (DSR)."""
    if n_obs < 5 or periods_per_year <= 0 or not math.isfinite(observed_sharpe):
        return {
            "status": "INSUFFICIENT_OBSERVATIONS",
            "dsr": None,
            "p_value": 1.0,
            "benchmark_sharpe": None,
        }
    n_trials_eff = max(1, int(n_trials))
    root_ppy = math.sqrt(periods_per_year)
    sr_per_period = observed_sharpe / root_ppy

    if n_trials_eff <= 1:
        sr0_per_period = 0.0
    else:
        if trial_sharpe_std is not None and trial_sharpe_std > 0:
            std_per_period = trial_sharpe_std / root_ppy
        else:
            std_per_period = 1.0 / math.sqrt(max(n_obs - 1, 1))
        z1 = _norm_ppf(1.0 - 1.0 / n_trials_eff)
        z2 = _norm_ppf(1.0 - 1.0 / (n_trials_eff * math.e))
        sr0_per_period = std_per_period * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)

    kurtosis = 3.0 + excess_kurtosis
    variance_term = 1.0 - skewness * sr_per_period + ((kurtosis - 1.0) / 4.0) * (sr_per_period ** 2)
    denom = math.sqrt(max(1e-12, variance_term))
    z_score = (sr_per_period - sr0_per_period) * math.sqrt(max(n_obs - 1, 1)) / denom
    dsr = _norm_cdf(z_score)
    p_value = max(0.0, min(1.0, 1.0 - dsr))
    return {
        "status": "COMPLETED",
        "dsr": round(dsr, 6),
        "p_value": round(p_value, 6),
        "z_score": round(z_score, 6),
        "benchmark_sharpe": round(sr0_per_period * root_ppy, 6),
        "n_obs": n_obs,
        "n_trials": n_trials_eff,
    }


def multiple_testing_control(
    p_values: Sequence[float],
    *,
    alpha: float = 0.05,
) -> dict[str, Any]:
    """Control False Discovery Rate (Benjamini–Hochberg) and FWER (Bonferroni)."""
    if not (0.0 < alpha < 1.0):
        raise ValueError("alpha must be in (0, 1)")
    m = len(p_values)
    if m == 0:
        return {
            "family_size": 0,
            "alpha": alpha,
            "bh_q_values": [],
            "bh_rejected": [],
            "bonferroni_p_values": [],
            "bonferroni_rejected": [],
        }
    clean = [min(1.0, max(0.0, float(p))) for p in p_values]
    order = sorted(range(m), key=lambda i: clean[i])
    q_sorted = [1.0] * m
    running_min = 1.0
    for rank_rev in range(m - 1, -1, -1):
        orig_idx = order[rank_rev]
        rank = rank_rev + 1
        raw_q = clean[orig_idx] * m / rank
        running_min = min(running_min, raw_q)
        q_sorted[rank_rev] = min(1.0, running_min)

    bh_q = [1.0] * m
    for rank_idx, orig_idx in enumerate(order):
        bh_q[orig_idx] = round(q_sorted[rank_idx], 6)

    bonf_p = [round(min(1.0, p * m), 6) for p in clean]
    return {
        "family_size": m,
        "alpha": alpha,
        "bh_q_values": bh_q,
        "bh_rejected": [q <= alpha for q in bh_q],
        "bonferroni_p_values": bonf_p,
        "bonferroni_rejected": [p <= alpha for p in bonf_p],
    }


def assess_overfitting_gate(
    *,
    purged_cv: Mapping[str, Any] | None = None,
    pbo_report: Mapping[str, Any] | None = None,
    dsr_report: Mapping[str, Any] | None = None,
    fdr_q_value: float | None = None,
    max_pbo: float = 0.50,
    min_dsr: float = 0.60,
    min_purged_cv_sharpe: float = 0.0,
    max_fdr_q: float = 0.10,
    require_pbo: bool = True,
    require_purged_cv: bool = True,
) -> dict[str, Any]:
    """Combine independent anti-overfitting diagnostics into a deterministic gate.

    Missing required evidence (PBO or Purged CV) leaves the gate in
    ``PENDING_EVIDENCE`` with ``passed=False`` rather than silently passing (A07).
    """
    failures: list[str] = []
    missing_evidence: list[str] = []

    cv_sharpe = None
    if purged_cv is None:
        if require_purged_cv:
            missing_evidence.append("PURGED_CV_EVIDENCE_MISSING")
            failures.append("PURGED_CV_EVIDENCE_MISSING")
    else:
        if purged_cv.get("leakage_detected"):
            failures.append("PURGED_CV_LEAKAGE_DETECTED")
        cv_sharpe = purged_cv.get("mean_oos_sharpe")
        if purged_cv.get("status") != "COMPLETED" or cv_sharpe is None or float(cv_sharpe) <= min_purged_cv_sharpe:
            failures.append("PURGED_CV_GATE_FAILED")
        if float(purged_cv.get("positive_fold_ratio") or 0.0) < 0.5:
            failures.append("PURGED_CV_UNSTABLE_FOLDS")

    pbo_val = None
    if pbo_report is None:
        if require_pbo:
            missing_evidence.append("PBO_EVIDENCE_MISSING")
            failures.append("PBO_EVIDENCE_MISSING")
    else:
        pbo_val = pbo_report.get("pbo")
        if pbo_report.get("status") != "COMPLETED" or pbo_val is None or float(pbo_val) > max_pbo:
            failures.append("PBO_GATE_FAILED")

    dsr_val = None
    if dsr_report is not None:
        dsr_val = dsr_report.get("dsr")
        if dsr_report.get("status") != "COMPLETED" or dsr_val is None or float(dsr_val) < min_dsr:
            failures.append("DEFLATED_SHARPE_GATE_FAILED")

    if fdr_q_value is not None and float(fdr_q_value) > max_fdr_q:
        failures.append("FDR_GATE_FAILED")

    if not failures:
        status = "PASSED"
    elif missing_evidence and len(missing_evidence) == len(failures):
        status = "PENDING_EVIDENCE"
    else:
        status = "FAILED"

    return {
        "status": status,
        "passed": not failures,
        "failures": failures,
        "missing_evidence": missing_evidence,
        "pbo": pbo_val,
        "dsr": dsr_val,
        "purged_cv_mean_sharpe": cv_sharpe,
        "fdr_q_value": round(float(fdr_q_value), 6) if fdr_q_value is not None else None,
        "thresholds": {
            "max_pbo": max_pbo,
            "min_dsr": min_dsr,
            "min_purged_cv_sharpe": min_purged_cv_sharpe,
            "max_fdr_q": max_fdr_q,
        },
        "execution_enabled": False,
    }
