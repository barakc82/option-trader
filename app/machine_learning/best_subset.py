"""Exhaustive best-subset feature selection via walk-forward CV (expanding
window, grouped by expiration -- survival_scoring.walk_forward_splits), plus the
pluggable SCORE_FN family used to judge candidate subsets.

Three scoring methods are registered in SCORE_METHODS:
  - "rss": dollar-space (or log-space, or log-ratio-space) squared error of
    the point prediction against the fitting target. This is the ORIGINAL
    criterion (best_subset_for_target, unchanged below) and is still
    available, but is no longer the default -- least-squares against
    max_ask minimises dollar-space squared error by construction, so
    scoring candidates on it hands the "raw" target the metric it was
    fitted to, and different transforms' RSS values are not directly
    comparable (hence the old dollar-space rescoring step in
    select_probability_model.py, still used only for this method).
  - "logloss": logloss of P(max_ask < stop), the shared question every
    target transform answers once its point prediction is converted to a
    probability via a residual distribution (normal or empirical, see
    survival_scoring.py). Comparable across transforms directly, with no
    rescoring step needed.
  - "weighted_logloss" (DEFAULT): same as "logloss", but each row's
    contribution is weighted by survival_scoring.trade_weight (the
    minutes-to-expiration range multiplier) rather than every row
    counting equally.

search_best_subset_with_distribution implements the logloss-family search:
for each candidate feature subset, ONE pass over the walk-forward folds produces
per-fold training residuals and OOF point predictions (identical cost to
the RSS path's fold loop); if the active score method needs a
residual distribution, BOTH "normal" and "empirical" variants are derived
cheaply from those same per-fold residuals (fitting a residual distribution
is O(n), not another regression fit) -- so the (subset x distribution) axis
costs only a little more than subset alone, not twice the regression
fitting. Every evaluated (subset, distribution) combination is returned,
not just the best, so callers can compute a standard error from the
winner's per-fold scores and count how many combinations fall within it
(the "one-standard-error rule" convention -- e.g. glmnet's lambda.1se --
for flagging when the apparent winner isn't distinguishable from its
runners-up).
"""
import itertools
import logging
from dataclasses import dataclass

import numpy as np
import pandas as pd
from sklearn.linear_model import LinearRegression

from .regress_max_ask import CV_FOLDS
from .survival_scoring import (
    CREDIT_COLUMN, EPS, GROUP_COLUMN, RESIDUAL_DISTRIBUTIONS, STOP_COLUMN, TARGET_COLUMN,
    clip_probabilities, compute_survival_label, logloss, make_fold_splits, make_linear_regression, max_feature_count,
    tested_rows, trade_weight, walk_forward_splits,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# RSS path -- unchanged
# ---------------------------------------------------------------------------

def rss_score(y_true: np.ndarray, y_pred: np.ndarray) -> float:
    """Lower is better."""
    return float(np.sum((y_true - y_pred) ** 2))


SCORE_FN = rss_score


def best_subset_for_target(X: pd.DataFrame, y: pd.Series, groups: pd.Series, feature_names: list[str],
                            score_fn=SCORE_FN, cv: int = CV_FOLDS,
                            max_features: int | None = None) -> tuple[list[str], float, np.ndarray]:
    """Exhaustive best-subset selection via walk-forward CV with an expanding
    window over `groups` (see survival_scoring.walk_forward_splits), scored
    by score_fn on y's own scale over the rows some fold tests on.
    Generalizes regress_max_ask.py's select_best_subset to take y and
    score_fn as inputs (that function hardcodes RSS on the raw target and is
    left unmodified).

    Whatever (X, y, groups) this is called with is treated as the entire
    universe of fittable data -- callers that want a nested, nothing-leaks
    subset search need only restrict X/y/groups to a training fold before
    calling this.

    Returns (best_subset, best_score, oof_predictions_for_best_subset). The
    OOF predictions are NaN for the rows of the first walk-forward block,
    which no fold tests on.
    """
    logger.info(f"  Number of trade days: {groups.nunique()}, number of samples: {X.shape[0]}")
    fold_splits = walk_forward_splits(groups, cv)
    tested = tested_rows(fold_splits)

    best_subset, best_score, best_oof_pred = [], np.inf, None
    y_arr = y.to_numpy()
    max_size = len(feature_names) if max_features is None else min(max_features, len(feature_names))
    for size in range(1, max_size + 1):
        logger.info(f"    Working on size {size}")
        for subset in itertools.combinations(feature_names, size):
            subset = list(subset)
            X_subset = X[subset].to_numpy()
            y_pred = np.full(len(X), np.nan)
            for train_idx, test_idx in fold_splits:
                lr = LinearRegression().fit(X_subset[train_idx], y_arr[train_idx])
                y_pred[test_idx] = lr.predict(X_subset[test_idx])
            score = score_fn(y_arr[tested], y_pred[tested])
            if score < best_score:
                best_subset, best_score, best_oof_pred = subset, score, y_pred
                logger.info(f"    Number of features: {len(subset)}, best score: {score:.4f}, features: {subset}")

    return best_subset, best_score, best_oof_pred


# ---------------------------------------------------------------------------
# Logloss-family scoring
# ---------------------------------------------------------------------------

def logloss_score(p: np.ndarray, y: np.ndarray, weight: np.ndarray | None = None) -> float:
    """Unweighted logloss. `weight` is accepted (and ignored) so this has
    the same call signature as weighted_logloss_score."""
    return logloss(p, y)


def weighted_logloss_score(p: np.ndarray, y: np.ndarray, weight: np.ndarray) -> float:
    """Logloss with each row weighted by `weight` (survival_scoring.trade_weight
    -- the minutes-to-expiration range multiplier) instead of counting every
    row equally."""
    p = np.clip(p, EPS, 1 - EPS)
    per_row = -(y * np.log(p) + (1 - y) * np.log(1 - p))
    w = np.asarray(weight, dtype=float)
    total_w = np.sum(w)
    if total_w <= 0:
        return float("nan")
    return float(np.sum(w * per_row) / total_w)


@dataclass(frozen=True)
class ScoreMethod:
    name: str
    needs_distribution: bool  # requires a residual distribution to turn a point prediction into a probability
    needs_weight: bool
    compute: object  # Callable[[np.ndarray, np.ndarray, np.ndarray | None], float] or Callable[[np.ndarray, np.ndarray], float] for rss


SCORE_METHODS: dict[str, ScoreMethod] = {
    "rss": ScoreMethod("rss", needs_distribution=False, needs_weight=False, compute=rss_score),
    "logloss": ScoreMethod("logloss", needs_distribution=True, needs_weight=False, compute=logloss_score),
    "weighted_logloss": ScoreMethod("weighted_logloss", needs_distribution=True, needs_weight=True,
                                     compute=weighted_logloss_score),
}
DEFAULT_SCORE_METHOD_NAME = "weighted_logloss"

# Stop growing the subset size once this many consecutive sizes fail to
# improve on the best score seen so far.
MAX_STALE_SIZES = 4

# Shared wall-clock search budget (seconds) for the logistic and xgboost
# methods (see logistic_survival.py / xgboost_survival.py). Lives here,
# rather than in select_probability_model.py, because both of those modules
# need it and select_probability_model.py imports both of them -- defining
# it there would create a circular import.
SEARCH_TIME_BUDGET_SEC = 3600


@dataclass
class CandidateResult:
    transform_name: str
    subset: list[str]
    distribution: str | None  # None for point-based (rss) candidates, and for methods with no distribution axis at all (e.g. "logistic")
    score: float
    fold_scores: list[float]
    # Optional, method-specific extras -- None for the six (transform x
    # distribution) candidates. Added so a method like "logistic" that
    # carries its own coefficient diagnostics can still be pooled through
    # this exact same dataclass/list, satisfying "the scorer, the CV loop
    # and the report must need no changes" for the code that only ever
    # reads .score/.fold_scores/.subset. Purely additive: existing
    # candidates never set these, so nothing about the six existing
    # methods' values or behavior changes.
    log_k_coef: float | None = None
    max_abs_coef: float | None = None
    reg_lambda: float | None = None  # xgboost only -- which L2 leaf-weight penalty this candidate was fit with
    logistic_c: float | None = None  # logistic only -- which inverse-regularization strength this candidate was fit with
    n_neighbors: int | None = None  # knn only -- how many neighbours this candidate's share was taken over


def search_best_subset_with_distribution(X: pd.DataFrame, ctx: pd.DataFrame, transform: dict, transform_name: str,
                                          feature_names: list[str], score_method: ScoreMethod,
                                          cv: int = CV_FOLDS,
                                          fold_splits: list | None = None) -> list[CandidateResult]:
    """See module docstring. Returns every evaluated (subset[, distribution])
    CandidateResult for this one transform; only meaningful for
    score_method.needs_distribution -- callers wanting the RSS path should
    use best_subset_for_target instead."""
    y_raw = ctx[TARGET_COLUMN].to_numpy()
    extra_col = transform["extra_column"]
    extra_arr = ctx[extra_col].to_numpy() if extra_col is not None else None
    y_transformed = transform["forward"](y_raw, extra_arr)
    stop_scale = transform["forward"](ctx[STOP_COLUMN].to_numpy(), extra_arr)
    y_survived = compute_survival_label(ctx)
    weight = trade_weight(ctx)

    # Passed in by the caller so every method is scored on the same folds; built
    # here only when this search runs on its own.
    if fold_splits is None:
            fold_splits = make_fold_splits(ctx, cv)
    tested = tested_rows(fold_splits)

    distribution_kinds = list(RESIDUAL_DISTRIBUTIONS) if score_method.needs_distribution else [None]

    results: list[CandidateResult] = []
    best_score = np.inf
    best_dist_kind = None
    best_subset = None
    stale_sizes = 0
    # Size 0 is the zero-feature baseline (intercept-only regression); the cap limits the
    # features added on top of it.
    for size in range(0, max_feature_count(ctx, len(feature_names)) + 1):
        logger.info(f"    Working on size {size}")
        improved_this_size = False
        for subset in itertools.combinations(feature_names, size):
            subset = list(subset)
            X_subset = X[subset].to_numpy()

            oof_mu = np.full(len(X), np.nan)
            fold_train_residuals = []
            for train_idx, test_idx in fold_splits:
                lr = make_linear_regression(len(subset))
                lr.fit(X_subset[train_idx], y_transformed[train_idx])
                mu_train = lr.predict(X_subset[train_idx])
                oof_mu[test_idx] = lr.predict(X_subset[test_idx])
                fold_train_residuals.append(y_transformed[train_idx] - mu_train)

            if not score_method.needs_distribution:
                score = score_method.compute(y_transformed[tested], oof_mu[tested])
                fold_scores = [score_method.compute(y_transformed[test_idx], oof_mu[test_idx])
                               for _, test_idx in fold_splits]
                results.append(CandidateResult(transform_name, subset, None, score, fold_scores))
                if score < best_score:
                    best_score = score
                    improved_this_size = True
                    logger.info(f"    Size {size} improves best score to {score:.4f}, features: {subset}")
                continue

            for dist_kind in distribution_kinds:
                oof_p = np.full(len(X), np.nan)
                for (train_idx, test_idx), train_res in zip(fold_splits, fold_train_residuals):
                    dist = RESIDUAL_DISTRIBUTIONS[dist_kind]()
                    dist.fit(train_res)
                    t_minus_mu = stop_scale[test_idx] - oof_mu[test_idx]
                    p_raw = dist.survival_prob(t_minus_mu)
                    p_clipped, _ = clip_probabilities(p_raw)
                    oof_p[test_idx] = p_clipped

                w_tested = weight[tested] if score_method.needs_weight else None
                score = score_method.compute(oof_p[tested], y_survived[tested], w_tested)
                fold_scores = []
                for _, test_idx in fold_splits:
                    w_fold = weight[test_idx] if score_method.needs_weight else None
                    fold_scores.append(score_method.compute(oof_p[test_idx], y_survived[test_idx], w_fold))
                results.append(CandidateResult(transform_name, subset, dist_kind, score, fold_scores))
                if score < best_score:
                    best_score = score
                    best_dist_kind = dist_kind
                    best_subset = subset
                    improved_this_size = True

        if improved_this_size:
            stale_sizes = 0
            logger.info(f"    Size {size} improves best score to {best_score:.4f}, "
                  f"distribution: {best_dist_kind}, features: {best_subset}")
        else:
            stale_sizes += 1
            if stale_sizes >= MAX_STALE_SIZES:
                logger.info(f"    No improvement for {MAX_STALE_SIZES} consecutive sizes, stopping at size {size}")
                break

    return results


def standard_error_from_fold_scores(fold_scores: list[float]) -> float:
    """Standard error of the K-fold CV score estimate, treating each fold's
    held-out score as one quasi-independent replicate: std(fold_scores,
    ddof=1) / sqrt(K). This is the convention behind the well-known
    "one-standard-error rule" for model selection (e.g. glmnet's
    lambda.1se): a model within one SE of the apparent best is not
    statistically distinguishable from it on this sample."""
    arr = np.asarray(fold_scores, dtype=float)
    if len(arr) < 2:
        return float("nan")
    return float(np.std(arr, ddof=1) / np.sqrt(len(arr)))


def select_one_se_fewest_features(candidates: list[CandidateResult]) -> tuple[CandidateResult, CandidateResult, float]:
    """The selection rule: among the candidates within one standard error of the best
    score (score <= best.score + SE, the SE taken from the best candidate's per-fold
    scores), choose the one with the fewest features; if several have that many, the
    one with the best score. Returns (chosen, best, se). If the SE isn't a usable
    number (fewer than 2 folds), the best-scoring candidate is chosen."""
    best = min(candidates, key=lambda c: c.score)
    se = standard_error_from_fold_scores(best.fold_scores)
    within_se = [c for c in candidates if c.score <= best.score + se] if np.isfinite(se) else [best]
    chosen = min(within_se, key=lambda c: (len(c.subset), c.score))
    return chosen, best, se


def count_within_one_se(candidates: list[CandidateResult], best_score: float, se: float) -> int:
    """How many candidates (including the best itself) have score <=
    best_score + se. Returns 1 (only the best) if se isn't a usable number
    (e.g. fewer than 2 folds) -- we can't say anything about "within SE"
    without one."""
    if not np.isfinite(se):
        return 1
    return sum(1 for c in candidates if c.score <= best_score + se)
