"""XGBoost as a ninth survival method, alongside logistic_survival.py's
seventh.

Same reason logistic needs the k-grid replication trick applies here
unchanged: a tree ensemble has no notion of "point prediction plus residual
distribution" to threshold at predict time, so the stop has to be a feature
the model was trained to condition on (log_k = log(stop/credit)), exactly as
in logistic_survival.py. Rather than reimplementing the replicate/predict
scaffolding, this module reuses logistic_survival.build_k_grid,
replicate_for_training, build_predict_frame and columns_for_subset
byte-for-byte -- this is also how "same features as logistic regression" is
guaranteed: both methods search the exact same CANDIDATE_FEATURE_COLUMNS
list, replicated across the exact same k-grid, with log_k always included
and never a candidate for removal.

Where this diverges from logistic: a boosted tree has no coefficient to
sanity-check the sign of (_assert_valid_coefficients has no XGBoost
equivalent), so the "further stop => never-lower survival probability"
invariant is instead enforced structurally via monotone_constraints on
log_k -- XGBoost refuses to fit a tree split that would violate it, rather
than fitting freely and then checking after the fact.

Produces the same best_subset.CandidateResult objects logistic_survival.py
does, meant to be pooled into the same all_candidates list in
select_probability_model.py -- the scorer/CV-loop/report code needs no
changes to accept them.
"""
from __future__ import annotations

import itertools
import logging
import time

import numpy as np
import pandas as pd
from xgboost import XGBClassifier

from .best_subset import MAX_STALE_SIZES, SEARCH_TIME_BUDGET_SEC, CandidateResult, ScoreMethod
from .logistic_survival import (
    LOG_K_COLUMN, build_k_grid, build_predict_frame, columns_for_subset,
    replicate_for_training, select_logistic_recommended, trade_weight,
)
from .regress_max_ask import CV_FOLDS, CV_RANDOM_STATE, GROUP_COLUMN
from .survival_scoring import clip_probabilities, compute_survival_label, make_fold_splits, max_feature_count, tested_rows

logger = logging.getLogger(__name__)

TRANSFORM_NAME = "xgboost"

# --- config -----------------------------------------------------------------
# Deliberately small trees/few rounds: this is fit 2**p - 1 times per fold
# (best-subset search), so per-fit cost matters far more here than it would
# for a single production fit. Raising these just means fewer candidates fit
# inside XGBOOST_SEARCH_TIME_BUDGET_SEC before the search cuts itself off.
XGBOOST_PARAMS = dict(
    n_estimators=100,
    max_depth=3,
    learning_rate=0.1,
    subsample=0.8,
    colsample_bytree=0.8,
    reg_lambda=1.0,
    n_jobs=1,
    random_state=CV_RANDOM_STATE,
    verbosity=0,
)

# reg_lambda is searched as an extra axis alongside the feature subset (see
# search_xgboost_candidates), the same way search_best_subset_with_distribution
# searches the residual distribution alongside the subset -- so the L2
# leaf-weight penalty in XGBOOST_PARAMS above is only the default used for
# cost calibration, not the value every candidate is fit with.
REG_LAMBDA_GRID = [0.0001, 0.001, 0.01, 0.1]

# Best-subset search over p non-log_k features is 2**p - 1 subsets, each
# fitted n_folds times on n_train_trades * n_grid rows -- same shape of cost
# as logistic_survival's search, just a heavier per-fit cost (boosted trees
# vs. a single closed-form-ish logistic fit). search_xgboost_candidates
# enforces this as a running wall-clock deadline: once reached, the search
# stops early (after finishing whatever candidate it was mid-evaluation of)
# and returns the candidates collected so far, rather than running for hours
# or refusing to run at all.
XGBOOST_SEARCH_TIME_BUDGET_SEC = SEARCH_TIME_BUDGET_SEC


# ---------------------------------------------------------------------------
# Fitting
# ---------------------------------------------------------------------------

def _monotone_constraints(columns: list[str]) -> tuple[int, ...]:
    """+1 on log_k (a further-away stop must never make the fitted survival
    probability go down), 0 (unconstrained) on every other column. This is
    the structural equivalent of logistic_survival's
    _assert_valid_coefficients log_k-sign check: here it is enforced by
    XGBoost's tree-building itself, not verified after the fact."""
    return tuple(1 if c == LOG_K_COLUMN else 0 for c in columns)


def fit_xgboost(X_rep: pd.DataFrame, y_rep: np.ndarray, weight_rep: np.ndarray, columns: list[str],
                params: dict = XGBOOST_PARAMS) -> XGBClassifier:
    model = XGBClassifier(**params, monotone_constraints=_monotone_constraints(columns))
    model.fit(X_rep[columns], y_rep, sample_weight=weight_rep)
    return model


# ---------------------------------------------------------------------------
# Cost estimate
# ---------------------------------------------------------------------------

def estimate_cost(X: pd.DataFrame, ctx: pd.DataFrame, feature_names: list[str], k_grid: np.ndarray,
                   fold_splits: list, params: dict = XGBOOST_PARAMS,
                   time_budget_sec: float = XGBOOST_SEARCH_TIME_BUDGET_SEC,
                   reg_lambda_grid: list[float] = REG_LAMBDA_GRID) -> float:
    """Times ONE calibration fit (full feature set, fold 0's training split)
    and projects the total search time, purely for visibility --
    search_xgboost_candidates itself enforces time_budget_sec as a running
    wall-clock deadline (see there), stopping early and returning whatever
    candidates were evaluated by then rather than refusing to run at all."""
    n_subsets = 2 ** len(feature_names) - 1
    n_total_fits = n_subsets * len(fold_splits) * len(reg_lambda_grid)

    train_idx0, _ = fold_splits[0]
    X_train0, ctx_train0 = X.iloc[train_idx0], ctx.iloc[train_idx0]
    columns = columns_for_subset(feature_names)

    X_rep0, y_rep0, w_rep0, _ = replicate_for_training(X_train0, ctx_train0, feature_names, k_grid)

    t0 = time.time()
    fit_xgboost(X_rep0, y_rep0, w_rep0, columns, params)
    calibration_fit_seconds = time.time() - t0

    estimated_total_sec = calibration_fit_seconds * n_total_fits
    logger.info(f"    xgboost best-subset search: {n_subsets} subsets x {len(fold_splits)} folds x "
          f"{len(reg_lambda_grid)} reg_lambda values = {n_total_fits} fits; calibration fit took "
          f"{calibration_fit_seconds:.3f}s -> estimated total {estimated_total_sec / 60:.1f} min "
          f"(budget {time_budget_sec / 60:.1f} min, enforced as a running deadline on the search itself)")
    return estimated_total_sec


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

def search_xgboost_candidates(X: pd.DataFrame, ctx: pd.DataFrame, feature_names: list[str],
                               score_method: ScoreMethod, cv: int = CV_FOLDS,
                               params: dict = XGBOOST_PARAMS,
                               time_budget_sec: float = XGBOOST_SEARCH_TIME_BUDGET_SEC,
                               reg_lambda_grid: list[float] = REG_LAMBDA_GRID,
                               fold_splits: list | None = None) -> list[CandidateResult]:
    """Exhaustive best-subset search over feature_names (log_k is always
    included and never a candidate for removal -- see module docstring),
    crossed with reg_lambda_grid the same way
    search_best_subset_with_distribution crosses each subset with every
    residual distribution. Fits on the replicated grid, scores on the
    one-row-per-trade prediction representation (see
    logistic_survival.build_predict_frame) using score_method -- the exact
    representation every other registered method is scored on. Returns every
    evaluated CandidateResult (transform_name="xgboost", distribution=None),
    meant to be pooled into the same list the other methods' candidates go
    into."""
    # Passed in by the caller so every method is scored on the same folds; built
    # here only when this search runs on its own.
    if fold_splits is None:
        fold_splits = make_fold_splits(ctx, cv)
    tested = tested_rows(fold_splits)

    k_grid = build_k_grid()

    estimate_cost(X, ctx, feature_names, k_grid, fold_splits, params, time_budget_sec, reg_lambda_grid)

    y_survived_trades = compute_survival_label(ctx)
    weight_trades = trade_weight(ctx)

    deadline = time.time() + time_budget_sec
    results: list[CandidateResult] = []
    best_score = np.inf
    best_subset = []
    best_reg_lambda = None
    stale_sizes = 0
    stop_search = False
    # Size 0 is the log_k-only baseline; the cap limits the features added on top of log_k.
    for size in range(0, max_feature_count(ctx, len(feature_names)) + 1):
        logger.info(f"    Working on size {size}")
        improved_this_size = False
        for subset in itertools.combinations(feature_names, size):
            subset = list(subset)
            columns = columns_for_subset(subset)

            for reg_lambda in reg_lambda_grid:
                fit_params = {**params, "reg_lambda": reg_lambda}

                oof_p = np.full(len(X), np.nan)
                fold_scores = []
                for fold_idx, (train_idx, test_idx) in enumerate(fold_splits):
                    X_train, ctx_train = X.iloc[train_idx], ctx.iloc[train_idx]
                    X_rep, y_rep, w_rep, _ = replicate_for_training(X_train, ctx_train, subset, k_grid)

                    model = fit_xgboost(X_rep, y_rep, w_rep, columns, fit_params)

                    X_test_pred = build_predict_frame(X.iloc[test_idx], ctx.iloc[test_idx], subset)
                    p_raw = model.predict_proba(X_test_pred[columns])[:, 1]
                    p_clipped, _ = clip_probabilities(p_raw)
                    oof_p[test_idx] = p_clipped

                    w_fold = weight_trades[test_idx] if score_method.needs_weight else None
                    fold_scores.append(score_method.compute(p_clipped, y_survived_trades[test_idx], w_fold))

                w_tested = weight_trades[tested] if score_method.needs_weight else None
                score = score_method.compute(oof_p[tested], y_survived_trades[tested], w_tested)
                results.append(CandidateResult(TRANSFORM_NAME, subset, None, score, fold_scores,
                                                reg_lambda=reg_lambda))
                if score < best_score:
                    best_score = score
                    best_subset = subset
                    best_reg_lambda = reg_lambda
                    improved_this_size = True

                # Checked only after a candidate's full CV is complete, so every
                # CandidateResult in `results` is always fully evaluated -- never
                # cut off mid-fold. Guarantees at least one candidate is returned
                # even if time_budget_sec is smaller than a single candidate's cost.
                if time.time() >= deadline:
                    stop_search = True
                    break
            if stop_search:
                break
        if stop_search:
            logger.info(f"    Time budget of {time_budget_sec / 60:.1f} min reached after {len(results)} "
                  f"candidate(s); stopping the search early and using the results collected so far.")
            break

        if improved_this_size:
            stale_sizes = 0
            logger.info(f"    Size {size} improves best score to {best_score:.4f}, features: {best_subset}, "
                  f"reg_lambda: {best_reg_lambda}")
        else:
            stale_sizes += 1
            if stale_sizes >= MAX_STALE_SIZES:
                logger.info(f"    No improvement for {MAX_STALE_SIZES} consecutive sizes, stopping at size {size}")
                break

    return results


# ---------------------------------------------------------------------------
# Recommended-subset tie-break (display/diagnostic only)
# ---------------------------------------------------------------------------

# select_logistic_recommended is fully generic over CandidateResult.score/
# .subset/.fold_scores -- nothing in it is logistic-specific -- so it is
# reused here as-is rather than duplicated.
select_xgboost_recommended = select_logistic_recommended


# ---------------------------------------------------------------------------
# Shipped-artifact wrapper
# ---------------------------------------------------------------------------

class XgboostSurvivalClassifier:
    """Same (X_new, threshold) -> (probability, y_hat) calling convention as
    ProbabilityClassifier/TransformedResidualClassifier/
    LogisticSurvivalClassifier, so downstream code doesn't need to branch on
    which method won. There is no dollar point-estimate for this model
    either, so y_hat is NaN, same as LogisticSurvivalClassifier."""

    def __init__(self, model: XGBClassifier, subset: list[str], columns: list[str]):
        self.model = model
        self.subset = subset
        self.columns = columns

    def __call__(self, X_new: pd.DataFrame, threshold):
        from .survival_scoring import CREDIT_COLUMN  # local import: avoids a module-level cycle risk

        credit = X_new[CREDIT_COLUMN].to_numpy()
        log_k = np.log(np.asarray(threshold, dtype=float) / credit)
        X_pred = X_new[self.subset].reset_index(drop=True).copy()
        X_pred[LOG_K_COLUMN] = log_k
        X_pred = X_pred[self.columns]

        nan_mask = X_pred.isna().any()
        if nan_mask.any():
            raise ValueError(f"XgboostSurvivalClassifier: NaN input in column(s) "
                              f"{nan_mask.index[nan_mask].tolist()}; refusing to call predict_proba")

        p_raw = self.model.predict_proba(X_pred)[:, 1]
        p_clipped, clip_rate = clip_probabilities(p_raw)
        logger.info(f"XgboostSurvivalClassifier: p = model.predict_proba(X[{self.columns}])[:, 1] "
                    f"from the persisted fit on subset={self.subset}; log_k=log(threshold/credit) ranged "
                    f"[{log_k.min():.3f}, {log_k.max():.3f}] over {len(p_raw)} row(s); "
                    f"{clip_rate:.1%} of raw probabilities fell outside [eps, 1-eps] and were clipped.")
        y_hat = np.full(len(X_new), np.nan)
        return p_clipped, y_hat

    def get_feature_subset(self) -> list[str]:
        """The X_new columns __call__ actually reads: subset plus
        CREDIT_COLUMN (used to compute log_k)."""
        from .survival_scoring import CREDIT_COLUMN  # local import: avoids a module-level cycle risk

        features = list(self.subset)
        if CREDIT_COLUMN not in features:
            features.append(CREDIT_COLUMN)
        return features
