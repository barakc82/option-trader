import asyncio
import bisect
import csv
import glob
import logging
import math
import os
from datetime import datetime, timezone

import numpy as np

from utilities.utils import new_york_timezone, REGULAR_HOURS_END_TIME, is_early_closing_time, is_early_trade, \
    is_first_five_minutes_of_closing_time, ISRAEL_TIMEZONE, PREDICTION_EVALUATION_DIR
from .machine_learning.survival_scoring import minutes_to_expiration_multiplier
from .market_data_fetcher import MarketDataFetcher

logger = logging.getLogger(__name__)

PREDICTIONS_CSV_PATTERN = f"{PREDICTION_EVALUATION_DIR}/predictions_*.csv"
ALL_PREDICTIONS_CSV = f"{PREDICTION_EVALUATION_DIR}/predictions.csv"
PREDICTION_AVERAGES_CSV_PATH = f"{PREDICTION_EVALUATION_DIR}/prediction_averages.csv"
PERCENTAGE_BUCKETS_DIR = f"{PREDICTION_EVALUATION_DIR}/percentage_buckets"
PROBABILITY_BUCKETS_CSV_PATH = f"{PERCENTAGE_BUCKETS_DIR}/all/probability_buckets.csv"
EARLY_TRADE_PROBABILITY_BUCKETS_CSV_PATH = f"{PERCENTAGE_BUCKETS_DIR}/early_trade/probability_buckets.csv"
VERY_EARLY_TRADE_PROBABILITY_BUCKETS_CSV_PATH = f"{PERCENTAGE_BUCKETS_DIR}/very_early_trade/probability_buckets.csv"
QUANTILES_DIR = f"{PREDICTION_EVALUATION_DIR}/quantiles"
HISTOGRAM_CSV_PATH = f"{QUANTILES_DIR}/all/histogram.csv"
EARLY_TRADE_HISTOGRAM_CSV_PATH = f"{QUANTILES_DIR}/early_trade/histogram.csv"
VERY_EARLY_TRADE_HISTOGRAM_CSV_PATH = f"{QUANTILES_DIR}/very_early_trade/histogram.csv"
# Fixed-resolution probability histograms kept in the *HISTOGRAM_CSV_PATH files: one bin per
# 0.01 percentage point from 0.00% to 100.00% (HISTOGRAM_BINS bins, bin i = probability i / 10000).
HISTOGRAM_RESOLUTION = 10000
HISTOGRAM_BINS = HISTOGRAM_RESOLUTION + 1
HISTOGRAM_COLUMNS = ['probability_pct', 'prediction_count', 'survival_count', 'stop_loss_hit_count', 'weight_sum']
# Each *HISTOGRAM_CSV_PATH names a window's folder: the histograms themselves are kept per
# right, in histogram_<right>.csv next to it (see right_histogram_csv_path). After each
# histogram update, every division in QUANTILE_DIVISIONS gets its own file in that folder,
# quantiles_<n>.csv (see quantiles_csv_path), with one row per right and equal-count
# quantile of all that right's predictions so far.
QUANTILE_DIVISIONS = (3, 4)
QUANTILES_COLUMNS = ['results_date', 'bucket', 'min_probability', 'max_probability', 'mean_predicted',
                     'survival_rate', 'hits', 'samples']
QUANTILES_FILE_COLUMNS = QUANTILES_COLUMNS[:1] + ['right'] + QUANTILES_COLUMNS[1:]
PROCESS_LOOP_INTERVAL_SECONDS = 300
BUCKET_LOWER_BOUNDS = [0, 0.7, 0.8, 0.9]
RIGHTS = ('C', 'P')
AVERAGES_COLUMNS = ['expiration_date', 'right', 'average_expected_profit', 'average_realized_profit',
                    'profit_deviation']
BUCKETS_COLUMNS = ['expiration_date', 'right', 'bucket_lower_bound', 'record_count',
                   'not_hit_stop_loss_probability']
# Columns _append_to_all_predictions adds to every row of ALL_PREDICTIONS_CSV: the
# expiration the record was evaluated for, and whether its stop loss was hit (True/False;
# blank when the record could not be evaluated, e.g. no bars were found for its option).
EXPIRATION_DATE_COLUMN = 'expiration_date'
HIT_STOP_LOSS_COLUMN = 'hit_stop_loss'

def right_histogram_csv_path(histogram_file, right):
    """The histogram file of one right, in the same folder as histogram_file."""
    return os.path.join(os.path.dirname(histogram_file), f"histogram_{right}.csv")


def quantiles_csv_path(histogram_file, number_of_quantiles):
    """The quantiles file of one division, in the same folder as its histogram file."""
    return os.path.join(os.path.dirname(histogram_file), f"quantiles_{number_of_quantiles}.csv")


def aggregated_bucket_columns():
    """The columns of an aggregated buckets file after results_date: one per
    BUCKET_LOWER_BOUNDS bucket (e.g. '70-80%'), then distance."""
    upper_bounds = BUCKET_LOWER_BOUNDS[1:] + [1.0]
    return [f"{round(lower * 100)}-{round(upper * 100)}%"
            for lower, upper in zip(BUCKET_LOWER_BOUNDS, upper_bounds)] + ['distance']


def aggregated_bucket_values(total_record_counts, total_not_hit_counts):
    """The aggregated_bucket_columns values for pooled per-bucket record and not-hit
    counts: each bucket's not-hit-stop-loss probability (blank when it has no records),
    then the distance -- how far each bucket's probability falls outside the bucket's own
    [lower, upper] range (0 when inside it), summed over the non-empty buckets."""
    upper_bounds = BUCKET_LOWER_BOUNDS[1:] + [1.0]
    not_hit_probabilities = [
        round(not_hit_count / record_count, 3) if record_count else ''
        for record_count, not_hit_count in zip(total_record_counts, total_not_hit_counts)
    ]
    distance = 0.0
    for lower, upper, probability in zip(BUCKET_LOWER_BOUNDS, upper_bounds, not_hit_probabilities):
        if probability == '':
            continue
        if probability < lower:
            distance += lower - probability
        elif probability > upper:
            distance += probability - upper
    return not_hit_probabilities + [round(distance, 3)]


class PredictionsEvaluator:
    """Groups each day's sampled sell-opportunity predictions by (strike, right) once that
    expiration's regular session has closed, then -- for each record --
    fetches that option's minute-by-minute bar highs from the record's own
    sampling time through expiration to determine whether the stop loss was
    hit, and computes the resulting realized profit. Results are kept in
    memory (self.grouped_predictions / self.average_realized_profit), keyed
    by expiration date -- no output file is written."""

    _instance = None

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super(PredictionsEvaluator, cls).__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if not self._initialized:
            self.market_data_fetcher = MarketDataFetcher()
            self._initialized = True

    async def run(self):
        logger.info("Starting predictions processing loop...")
        while True:
            try:
                 await self.process_expired_prediction_files()
            except Exception:
                logger.exception("PredictionsEvaluator: Loop error:")
            await asyncio.sleep(PROCESS_LOOP_INTERVAL_SECONDS)

    async def process_expired_prediction_files(self):
        now_nyc = datetime.now(new_york_timezone)
        processed_any_file = False
        for csv_path in glob.glob(PREDICTIONS_CSV_PATTERN):
            expiration_date_str = self._extract_expiration_date(csv_path)
            if expiration_date_str is None:
                continue

            try:
                expiration_date = datetime.strptime(expiration_date_str, '%Y%m%d').date()
            except ValueError:
                logger.warning(f"PredictionsEvaluator: Could not parse expiration date from {csv_path}")
                continue

            regular_hours_end = new_york_timezone.localize(datetime.combine(expiration_date, REGULAR_HOURS_END_TIME))
            if now_nyc <= regular_hours_end:
                continue

            evaluated_rows = await self._process_file(csv_path, expiration_date_str)
            if evaluated_rows is not None:
                processed_any_file = True
                self._append_to_all_predictions(csv_path, evaluated_rows, expiration_date_str)
                os.remove(csv_path)
                logger.info(f"PredictionsEvaluator: Deleted {csv_path} after processing")

        if processed_any_file:
            # The aggregated bucket files just got new rows, so the predictor's calibration
            # corrections are stale. Imported here: predictor imports this module.
            from .predictor import Predictor
            Predictor().load_calibration_corrections()

    @staticmethod
    def _append_to_all_predictions(csv_path, evaluated_rows, expiration_date_str):
        """Appends evaluated_rows (every row of csv_path, in file order, as _process_file
        returned them) to ALL_PREDICTIONS_CSV with csv_path's columns plus
        EXPIRATION_DATE_COLUMN and HIT_STOP_LOSS_COLUMN, so that the whole evaluation can be
        rebuilt from that one file (utilities/rebuild_prediction_evaluation.py).

        When ALL_PREDICTIONS_CSV doesn't exist yet, it is created with a header first. When
        its header lacks some of these columns (it was written before they were added), it
        is rewritten first with the missing columns added, blank in its existing rows."""
        with open(csv_path, 'r', newline='') as f:
            file_columns = next(csv.reader(f, delimiter='\t'), [])
        if not file_columns:
            return
        columns = file_columns + [c for c in (EXPIRATION_DATE_COLUMN, HIT_STOP_LOSS_COLUMN) if c not in file_columns]

        os.makedirs(os.path.dirname(ALL_PREDICTIONS_CSV), exist_ok=True)
        write_header = not os.path.exists(ALL_PREDICTIONS_CSV)
        if not write_header:
            columns = PredictionsEvaluator._extend_all_predictions_columns(columns)

        with open(ALL_PREDICTIONS_CSV, 'a', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=columns, delimiter='\t', restval='', extrasaction='ignore')
            if write_header:
                writer.writeheader()
            for row in evaluated_rows:
                hit_stop_loss = row.get(HIT_STOP_LOSS_COLUMN)
                writer.writerow({**row, EXPIRATION_DATE_COLUMN: expiration_date_str,
                                 HIT_STOP_LOSS_COLUMN: '' if hit_stop_loss is None else bool(hit_stop_loss)})
        logger.info(f"PredictionsEvaluator: Appended {len(evaluated_rows)} row(s) of {csv_path} to {ALL_PREDICTIONS_CSV}")

    @staticmethod
    def _extend_all_predictions_columns(columns):
        """Returns the columns to append to the existing ALL_PREDICTIONS_CSV with: its own
        header's columns, followed by those of columns that it lacks. When it lacks any, the
        file is first rewritten (to a temporary file that is then swapped in) with them added
        to its header and left blank in its existing rows."""
        with open(ALL_PREDICTIONS_CSV, 'r', newline='') as f:
            reader = csv.DictReader(f, delimiter='\t')
            existing_columns = list(reader.fieldnames or [])
            missing_columns = [c for c in columns if c not in existing_columns]
            if not missing_columns:
                return existing_columns
            existing_rows = list(reader)

        extended_columns = existing_columns + missing_columns
        temporary_path = f"{ALL_PREDICTIONS_CSV}.tmp"
        with open(temporary_path, 'w', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=extended_columns, delimiter='\t', restval='')
            writer.writeheader()
            writer.writerows(existing_rows)
        os.replace(temporary_path, ALL_PREDICTIONS_CSV)
        logger.info(f"PredictionsEvaluator: Added the column(s) {missing_columns} to {ALL_PREDICTIONS_CSV} "
                    f"(blank in its {len(existing_rows)} existing row(s))")
        return extended_columns

    @staticmethod
    def _extract_expiration_date(csv_path):
        filename = os.path.basename(csv_path)
        prefix, suffix = "predictions_", ".csv"
        if not (filename.startswith(prefix) and filename.endswith(suffix)):
            return None
        return filename[len(prefix):-len(suffix)]

    async def _process_file(self, csv_path, expiration_date_str):
        """Groups every sampled record in csv_path by (strike, right) -- the
        same option can appear many times, once per sampling pass during the
        day -- sorted by minutes_to_expiration. For each (strike, right)
        group, fetches that option's minute bars once (covering the group's
        earliest sample through expiration) and, for every record, finds the
        maximal high from that record's own sampling time until expiration
        to decide whether the stop loss was hit: realized_profit is
        estimated_sell_price if not, or estimated_sell_price - stop_loss if
        it was. Finally averages realized_profit across every record in the
        file.

        Returns every row of csv_path, in file order, each evaluated one carrying max_high,
        hit_stop_loss and realized_profit; or None when no record could be evaluated (then
        nothing is logged)."""

        logger.info(f"Processing predictions for {expiration_date_str}")
        grouped = {}
        with open(csv_path, 'r', newline='') as f:
            rows = list(csv.DictReader(f, delimiter='\t'))
            for row in rows:
                key = f"{row['strike']}_{row['right']}"
                grouped.setdefault(key, []).append(row)

        for records in grouped.values():
            records.sort(key=lambda row: int(row['minutes_to_expiration']))

        expected_profits = []
        realized_profits = []
        expected_profits_of_right = {right: [] for right in RIGHTS}
        realized_profits_of_right = {right: [] for right in RIGHTS}
        bucket_record_counts = {right: [0] * len(BUCKET_LOWER_BOUNDS) for right in RIGHTS}
        bucket_hit_counts = {right: [0] * len(BUCKET_LOWER_BOUNDS) for right in RIGHTS}
        histogram = {right: self._empty_histogram() for right in RIGHTS}
        early_trade_histogram = {right: self._empty_histogram() for right in RIGHTS}
        very_early_trade_histogram = {right: self._empty_histogram() for right in RIGHTS}
        early_closing_bucket_record_counts = {right: [0] * len(BUCKET_LOWER_BOUNDS) for right in RIGHTS}
        early_closing_bucket_hit_counts = {right: [0] * len(BUCKET_LOWER_BOUNDS) for right in RIGHTS}
        very_early_closing_bucket_record_counts = {right: [0] * len(BUCKET_LOWER_BOUNDS) for right in RIGHTS}
        very_early_closing_bucket_hit_counts = {right: [0] * len(BUCKET_LOWER_BOUNDS) for right in RIGHTS}
        for option_index, (key, records) in enumerate(grouped.items(), start=1):
            strike = float(records[0]['strike'])
            right = records[0]['right']
            logger.info(f"Processing the predictions for {right} {strike} "
                        f"({option_index}/{len(grouped)}, {option_index / len(grouped):.0%})")
            oldest_minutes_to_expiration = int(records[-1]['minutes_to_expiration'])

            bars = await self.market_data_fetcher.get_minute_bars(
                strike, right, expiration_date_str, oldest_minutes_to_expiration,
            )
            # Paces successive reqHistoricalDataAsync calls across distinct (strike, right)
            # groups so this loop doesn't trip IB's historical-data pacing limits.
            await asyncio.sleep(4)
            if not bars:
                logger.warning(f"No bars found for {right} {strike} ({expiration_date_str}); "
                               f"skipping its {len(records)} record(s)")
                continue

            for record in records:
                expected_profit = float(record['expected_profit'])
                if math.isnan(expected_profit):
                    logger.error(f"Could not find expected profits for {right} {strike}")
                    continue

                record_start_time = self._parse_record_time(record['datetime'])
                # bar.date is tz-aware in TWS's timezone (US/Central) while record_start_time
                # is NY-localized; comparing aware datetimes accounts for the offset.
                highest_bar = max(
                    (bar for bar in bars if bar.date >= record_start_time),
                    key=lambda bar: bar.high,
                    default=None,
                )
                if not highest_bar:
                    highest_bar = bars[-1]
                max_high = highest_bar.high

                estimated_sell_price = float(record['estimated_sell_price'])
                stop_loss = float(record['stop_loss'])
                hit_stop_loss = max_high >= stop_loss
                realized_profit = estimated_sell_price - stop_loss if hit_stop_loss else estimated_sell_price
                if realized_profit < 0:
                    israel_time = record['israel_time']
                    hit_time = highest_bar.date
                    hit_israel_time = hit_time.astimezone(ISRAEL_TIMEZONE).strftime('%d/%m/%Y %H:%M')
                    logger.info(f"Negative realized profit for {right} {strike}: {realized_profit:.2f}, "
                                f"max high: {max_high:.2f}, stop loss: {stop_loss}, "
                                f"record start time (Israel): {israel_time}, hit time (Israel): {hit_israel_time}")

                record['max_high'] = max_high
                record['hit_stop_loss'] = hit_stop_loss
                record['realized_profit'] = realized_profit

                expected_profits.append(expected_profit)
                realized_profits.append(realized_profit)
                expected_profits_of_right[right].append(expected_profit)
                realized_profits_of_right[right].append(realized_profit)

                probability = float(record['probability'])
                # Same window is_early_closing_hours() checks, applied to when the record was sampled.
                is_early_trade_record = is_early_closing_time(record_start_time) or is_early_trade(record_start_time)
                is_very_early_trade_record = is_first_five_minutes_of_closing_time(record_start_time)

                histogram_args = (probability, hit_stop_loss, estimated_sell_price, stop_loss,
                                  int(record['minutes_to_expiration']))
                self._add_to_histogram(histogram[right], *histogram_args)
                if is_early_trade_record:
                    self._add_to_histogram(early_trade_histogram[right], *histogram_args)
                if is_very_early_trade_record:
                    self._add_to_histogram(very_early_trade_histogram[right], *histogram_args)

                bucket_index = bisect.bisect_right(BUCKET_LOWER_BOUNDS, probability) - 1
                if bucket_index >= 0:
                    bucket_record_counts[right][bucket_index] += 1
                    if hit_stop_loss:
                        bucket_hit_counts[right][bucket_index] += 1
                    if is_early_trade_record:
                        early_closing_bucket_record_counts[right][bucket_index] += 1
                        if hit_stop_loss:
                            early_closing_bucket_hit_counts[right][bucket_index] += 1
                    if is_very_early_trade_record:
                        very_early_closing_bucket_record_counts[right][bucket_index] += 1
                        if hit_stop_loss:
                            very_early_closing_bucket_hit_counts[right][bucket_index] += 1

        if not realized_profits:
            logger.error(f"Could not find any realized profits for {expiration_date_str}")
            return None

        average_realized_profit = round(sum(realized_profits) / len(realized_profits), 3)
        average_expected_profit = round(sum(expected_profits) / len(expected_profits), 3)
        self._log_averages(expiration_date_str, expected_profits_of_right, realized_profits_of_right)
        self._log_buckets(PROBABILITY_BUCKETS_CSV_PATH, expiration_date_str, bucket_record_counts, bucket_hit_counts)
        self._log_buckets(EARLY_TRADE_PROBABILITY_BUCKETS_CSV_PATH, expiration_date_str,
                          early_closing_bucket_record_counts, early_closing_bucket_hit_counts)
        self._log_buckets(VERY_EARLY_TRADE_PROBABILITY_BUCKETS_CSV_PATH, expiration_date_str,
                          very_early_closing_bucket_record_counts, very_early_closing_bucket_hit_counts)
        self._update_probability_histogram(HISTOGRAM_CSV_PATH, histogram, expiration_date_str)
        self._update_probability_histogram(EARLY_TRADE_HISTOGRAM_CSV_PATH, early_trade_histogram, expiration_date_str)
        self._update_probability_histogram(VERY_EARLY_TRADE_HISTOGRAM_CSV_PATH, very_early_trade_histogram,
                                           expiration_date_str)

        logger.info(f"PredictionsEvaluator: Processed {csv_path} into {len(grouped)} strike/right group(s); "
                    f"average expected profit over {len(expected_profits)} record(s) = {average_expected_profit:.4f}; "
                    f"average realized profit = {average_realized_profit:.4f}")
        return rows

    @staticmethod
    def _parse_record_time(datetime_str):
        """The record's sampling time, NY-localized. A naive value (e.g.
        2026-10-15T20:00:14.862913) is UTC, so it's tagged as UTC before converting --
        never read as NY wall-clock time."""
        record_time = datetime.fromisoformat(datetime_str)
        if record_time.tzinfo is None:
            record_time = record_time.replace(tzinfo=timezone.utc)
        return record_time.astimezone(new_york_timezone)

    @staticmethod
    def _empty_histogram():
        return {
            'prediction_count': np.zeros(HISTOGRAM_BINS, dtype=np.int64),
            'survival_count': np.zeros(HISTOGRAM_BINS, dtype=np.int64),
            'stop_loss_hit_count': np.zeros(HISTOGRAM_BINS, dtype=np.int64),
            'weight_sum': np.zeros(HISTOGRAM_BINS, dtype=float),
        }

    @staticmethod
    def _add_to_histogram(histogram, probability, hit_stop_loss, estimated_sell_price, stop_loss,
                          minutes_to_expiration):
        """Adds one evaluated record to its 0.01-percentage-point bin. The sample weight is
        the one model selection scores with (survival_scoring.trade_weight): the
        minutes-to-expiration range multiplier."""
        if math.isnan(probability):
            return
        bin_index = min(max(round(probability * HISTOGRAM_RESOLUTION), 0), HISTOGRAM_RESOLUTION)
        histogram['prediction_count'][bin_index] += 1
        if hit_stop_loss:
            histogram['stop_loss_hit_count'][bin_index] += 1
        else:
            histogram['survival_count'][bin_index] += 1
        weight = minutes_to_expiration_multiplier([minutes_to_expiration])[0]
        histogram['weight_sum'][bin_index] += weight

    @staticmethod
    def _update_probability_histogram(histogram_file, histograms, expiration_date_str):
        """For each right, adds this file's histogram of that right (histograms is keyed by
        right) to the running one in right_histogram_csv_path(histogram_file, right), then
        logs the running histograms' quantiles for every division in QUANTILE_DIVISIONS,
        each to its own file."""
        totals_of_right = {}
        for right in RIGHTS:
            right_histogram_file = right_histogram_csv_path(histogram_file, right)
            totals = PredictionsEvaluator.read_histogram(right_histogram_file)
            for column in totals:
                totals[column] += histograms[right][column]
            PredictionsEvaluator.write_histogram(right_histogram_file, totals)
            logger.info(f"Updated the probability histogram in {right_histogram_file}: "
                        f"{int(histograms[right]['prediction_count'].sum())} new prediction(s), "
                        f"{int(totals['prediction_count'].sum())} in total")
            totals_of_right[right] = totals

        for number_of_quantiles in QUANTILE_DIVISIONS:
            PredictionsEvaluator._log_quantiles(quantiles_csv_path(histogram_file, number_of_quantiles),
                                                number_of_quantiles, totals_of_right, expiration_date_str)

    @staticmethod
    def read_histogram(histogram_file):
        """The histogram kept in histogram_file, or an empty one when it doesn't exist."""
        totals = PredictionsEvaluator._empty_histogram()
        if os.path.exists(histogram_file):
            with open(histogram_file, 'r', newline='') as f:
                for bin_index, row in enumerate(csv.DictReader(f, delimiter='\t')):
                    for column in ('prediction_count', 'survival_count', 'stop_loss_hit_count'):
                        totals[column][bin_index] = int(row[column])
                    totals['weight_sum'][bin_index] = float(row['weight_sum'])
        return totals

    @staticmethod
    def write_histogram(histogram_file, totals):
        """Writes all HISTOGRAM_BINS rows of totals to histogram_file, to a temporary file
        first that is then swapped in, so a crash mid-write can't leave a partial histogram."""
        os.makedirs(os.path.dirname(histogram_file), exist_ok=True)
        temporary_path = f"{histogram_file}.tmp"
        with open(temporary_path, 'w', newline='') as f:
            writer = csv.writer(f, delimiter='\t')
            writer.writerow(HISTOGRAM_COLUMNS)
            for bin_index in range(HISTOGRAM_BINS):
                writer.writerow([f"{bin_index * 100 / HISTOGRAM_RESOLUTION:.2f}",
                                 totals['prediction_count'][bin_index], totals['survival_count'][bin_index],
                                 totals['stop_loss_hit_count'][bin_index], round(totals['weight_sum'][bin_index], 4)])
        os.replace(temporary_path, histogram_file)

    @staticmethod
    def _log_quantiles(quantiles_file, number_of_quantiles, totals_of_right, expiration_date_str):
        """For each right (totals_of_right is keyed by right), splits all predictions in its
        running histogram, ordered by predicted probability, into number_of_quantiles groups
        of (as near as possible) equal size and appends one row per group to quantiles_file
        (QUANTILES_FILE_COLUMNS): the right, the group's probability range, mean predicted
        probability, observed survival rate, stop-loss hits and sample count. A right
        without predictions yet gets no rows. Bins are never split, so a group holds every
        prediction of each bin it covers; a bin goes to the group in which its first
        prediction falls. Nothing is written when quantiles_file has a different header
        (see _has_header)."""
        if not any(totals['prediction_count'].sum() for totals in totals_of_right.values()):
            return
        if not PredictionsEvaluator._has_header(quantiles_file, QUANTILES_FILE_COLUMNS):
            return

        os.makedirs(os.path.dirname(quantiles_file), exist_ok=True)
        write_header = not os.path.exists(quantiles_file)
        with open(quantiles_file, 'a', newline='') as f:
            writer = csv.writer(f, delimiter='\t')
            if write_header:
                writer.writerow(QUANTILES_FILE_COLUMNS)
            for right in RIGHTS:
                for group_values in PredictionsEvaluator.quantile_values(number_of_quantiles, totals_of_right[right]):
                    writer.writerow([expiration_date_str, right] + group_values)
        counts = ', '.join(f"{right}: {int(totals_of_right[right]['prediction_count'].sum())}" for right in RIGHTS)
        logger.info(f"Logged {number_of_quantiles} quantile(s) per right of the predictions ({counts}) to {quantiles_file}")

    @staticmethod
    def quantile_values(number_of_quantiles, totals):
        """The quantiles of the predictions in the histogram totals (see _log_quantiles), as
        one list per group: the QUANTILES_COLUMNS values after results_date. Empty when the
        histogram has no predictions."""
        counts = totals['prediction_count']
        total_count = int(counts.sum())
        if not total_count:
            return []

        probabilities = np.arange(HISTOGRAM_BINS) / HISTOGRAM_RESOLUTION
        predictions_before_bin = np.cumsum(counts) - counts
        group_of_bin = np.minimum(predictions_before_bin * number_of_quantiles // total_count, number_of_quantiles - 1)

        groups = []
        for group in range(number_of_quantiles):
            in_group = (group_of_bin == group) & (counts > 0)
            samples = int(counts[in_group].sum())
            if not samples:
                # Too few distinct bins to fill every group (e.g. very few predictions so far).
                groups.append([group + 1, '', '', '', '', 0, 0])
                continue
            group_probabilities = probabilities[in_group]
            mean_predicted = float((group_probabilities * counts[in_group]).sum() / samples)
            survival_rate = float(totals['survival_count'][in_group].sum() / samples)
            hits = int(totals['stop_loss_hit_count'][in_group].sum())
            groups.append([group + 1, f"{group_probabilities.min():.4f}", f"{group_probabilities.max():.4f}",
                           f"{mean_predicted:.4f}", f"{survival_rate:.4f}", hits, samples])
        return groups

    @staticmethod
    def _log_averages(expiration_date_str, expected_profits_of_right, realized_profits_of_right):
        """For each right with evaluated records, one row (AVERAGES_COLUMNS) with its average
        expected profit, average realized profit and their difference. Both arguments are
        keyed by right. Nothing is written when PREDICTION_AVERAGES_CSV_PATH has a different
        header (see _has_header)."""
        if not PredictionsEvaluator._has_header(PREDICTION_AVERAGES_CSV_PATH, AVERAGES_COLUMNS):
            return
        write_header = not os.path.exists(PREDICTION_AVERAGES_CSV_PATH)
        with open(PREDICTION_AVERAGES_CSV_PATH, 'a', newline='') as f:
            writer = csv.writer(f, delimiter='	')
            if write_header:
                writer.writerow(AVERAGES_COLUMNS)
            for right in RIGHTS:
                expected_profits = expected_profits_of_right[right]
                realized_profits = realized_profits_of_right[right]
                if not realized_profits:
                    continue
                average_expected_profit = round(sum(expected_profits) / len(expected_profits), 3)
                average_realized_profit = round(sum(realized_profits) / len(realized_profits), 3)
                writer.writerow([expiration_date_str, right, average_expected_profit, average_realized_profit,
                                 round(average_realized_profit - average_expected_profit, 3)])

    @staticmethod
    def _log_buckets(log_file, expiration_date_str, bucket_record_counts, bucket_hit_counts):
        """For each right, one row per BUCKET_LOWER_BOUNDS bucket (BUCKETS_COLUMNS): how many
        records of that right fell in it, and the fraction of those that didn't hit the stop
        loss (blank if the bucket is empty). bucket_record_counts and bucket_hit_counts are
        keyed by right. When log_file exists with a different header (written before the
        right column was added), nothing is written to it or to its aggregated file, since
        its rows can't be split by right; rebuild both with
        utilities/rebuild_prediction_evaluation.py and copy them in place."""
        if not PredictionsEvaluator._has_header(log_file, BUCKETS_COLUMNS):
            return
        write_header = not os.path.exists(log_file)
        with open(log_file, 'a', newline='') as f:
            writer = csv.writer(f, delimiter='	')
            if write_header:
                writer.writerow(BUCKETS_COLUMNS)
            for right in RIGHTS:
                for lower_bound, record_count, hit_count in zip(BUCKET_LOWER_BOUNDS, bucket_record_counts[right],
                                                                bucket_hit_counts[right]):
                    not_hit_probability = round((record_count - hit_count) / record_count, 3) if record_count else ''
                    writer.writerow([expiration_date_str, right, lower_bound, record_count, not_hit_probability])

        PredictionsEvaluator._log_aggregated_buckets(log_file, expiration_date_str)

    @staticmethod
    def _has_header(log_file, columns):
        """True when log_file doesn't exist yet or its header is columns; otherwise (it was
        written with an earlier layout, e.g. before the right column was added, so new rows
        can't be appended to it) logs an error and returns False."""
        if not os.path.exists(log_file):
            return True
        with open(log_file, 'r', newline='') as f:
            header = next(csv.reader(f, delimiter='	'), [])
        if header == columns:
            return True
        logger.error(f"Not logging to {log_file}: its header {header} isn't {columns}. Rebuild it with "
                     f"utilities/rebuild_prediction_evaluation.py and copy the rebuilt file in place")
        return False

    @staticmethod
    def _log_aggregated_buckets(log_file, expiration_date_str):
        """Appends one row per right to aggregated_<log_file>: each bucket's
        not-hit-stop-loss probability of that right, pooled over every expiration logged in
        log_file so far (blank if the bucket has no records of that right yet)."""
        logger.info(f"Writing aggregated buckets to {log_file}...")
        total_record_counts = {right: [0] * len(BUCKET_LOWER_BOUNDS) for right in RIGHTS}
        total_not_hit_counts = {right: [0] * len(BUCKET_LOWER_BOUNDS) for right in RIGHTS}
        skipped_rows = 0
        with open(log_file, 'r', newline='') as f:
            for row in csv.DictReader(f, delimiter='	'):
                record_count = int(row['record_count'])
                if not record_count:
                    continue
                right = row['right']
                lower_bound = float(row['bucket_lower_bound'])
                if right not in RIGHTS or lower_bound not in BUCKET_LOWER_BOUNDS:
                    # Written with an earlier bucket layout; it can't be pooled into the current buckets.
                    skipped_rows += 1
                    continue
                bucket_index = BUCKET_LOWER_BOUNDS.index(lower_bound)
                total_record_counts[right][bucket_index] += record_count
                # The probability was rounded to 3 decimals, so rounding back recovers the exact count.
                total_not_hit_counts[right][bucket_index] += round(
                    float(row['not_hit_stop_loss_probability']) * record_count)
        if skipped_rows:
            logger.warning(f"Skipped {skipped_rows} row(s) of {log_file} whose right isn't one of {RIGHTS} or whose "
                           f"bucket lower bound isn't one of {BUCKET_LOWER_BOUNDS} (written with an earlier layout)")

        aggregated_log_file = os.path.join(os.path.dirname(log_file), f"aggregated_{os.path.basename(log_file)}")
        write_header = not os.path.exists(aggregated_log_file)
        with open(aggregated_log_file, 'a', newline='') as f:
            writer = csv.writer(f, delimiter='	')
            if write_header:
                writer.writerow(['results_date', 'right'] + aggregated_bucket_columns())
            for right in RIGHTS:
                writer.writerow([expiration_date_str, right] + aggregated_bucket_values(
                    total_record_counts[right], total_not_hit_counts[right]))
