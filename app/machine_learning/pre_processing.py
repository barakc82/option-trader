from pathlib import Path

import numpy as np
import pandas as pd

from .survival_scoring import is_stop_loss_hit

CSV_PATH = "machine_learning/data/options_data.csv"

DELTA_COLUMNS = ["bid_delta", "ask_delta", "last_delta", "model_delta"]

STOP_LOSS_SEED = 42

TRADING_DAY_COLUMN = "expiration"
STOP_LOSS_HIT_ON_PREVIOUS_DAY_COLUMN = "stop_loss_hit_on_previous_day"
STOP_LOSS_HITS_IN_PAST_DAYS_COLUMN = "stop_loss_hits_in_past_7_days"
CONSECUTIVE_STOP_LOSS_HIT_DAYS_COLUMN = "consecutive_stop_loss_hit_days"

PAST_TRADING_DAYS_WINDOW = 7


def stop_loss_hit_by_day(df: pd.DataFrame) -> pd.Series:
    """Per trading day (expiration date present in the data, across both rights), in date
    order: whether at least one of its rows had max_ask >= stop_loss (a tie counts as a hit)."""
    return is_stop_loss_hit(df["max_ask"], df["stop_loss"]).groupby(df[TRADING_DAY_COLUMN]).any().sort_index()


def stop_loss_hit_on_previous_day(df: pd.DataFrame) -> pd.Series:
    """1 for every row whose previous trading day (the previous expiration date present in
    the data, across both rights) had at least one row with max_ask >= stop_loss (a tie counts as a hit), else 0.
    Rows on the earliest trading day have no previous day and get 0."""
    hit_on_previous_day = stop_loss_hit_by_day(df).shift(1, fill_value=False).astype(int)
    return df[TRADING_DAY_COLUMN].map(hit_on_previous_day)


def stop_loss_hits_in_past_days(df: pd.DataFrame, number_of_days: int = PAST_TRADING_DAYS_WINDOW) -> pd.Series:
    """For every row, how many of the number_of_days trading days before its own (not counting
    it) had a stop loss hit, as in stop_loss_hit_on_previous_day. Rows near the start of the
    data count only the days that exist."""
    hits_in_past_days = (stop_loss_hit_by_day(df).astype(int).shift(1, fill_value=0)
                         .rolling(number_of_days, min_periods=1).sum().astype(int))
    return df[TRADING_DAY_COLUMN].map(hits_in_past_days)


def consecutive_stop_loss_hit_days(df: pd.DataFrame) -> pd.Series:
    """For every row, the number of consecutive trading days right before its own (not
    counting it) that each had a stop loss hit, as in stop_loss_hit_on_previous_day; 0 when
    the previous trading day had none."""
    consecutive_days = {}
    streak = 0
    for day, hit in stop_loss_hit_by_day(df).items():
        consecutive_days[day] = streak
        streak = streak + 1 if hit else 0
    return df[TRADING_DAY_COLUMN].map(consecutive_days)


def main():
    df = pd.read_csv(CSV_PATH)
    changed = False

    if "max_delta" not in df.columns:
        df["max_delta"] = df[DELTA_COLUMNS].max(axis=1)
        changed = True

    # Recomputed every run, since rows appended for a new day change the following days' values.
    for column, compute in ((STOP_LOSS_HIT_ON_PREVIOUS_DAY_COLUMN, stop_loss_hit_on_previous_day),
                            (STOP_LOSS_HITS_IN_PAST_DAYS_COLUMN, stop_loss_hits_in_past_days),
                            (CONSECUTIVE_STOP_LOSS_HIT_DAYS_COLUMN, consecutive_stop_loss_hit_days)):
        values = compute(df)
        if column not in df.columns or not df[column].equals(values):
            df[column] = values
            changed = True

    if changed:
        df.to_csv(CSV_PATH, index=False)

    return df


if __name__ == "__main__":
    main()
