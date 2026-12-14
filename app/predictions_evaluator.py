import asyncio
import bisect
import csv
import glob
import itertools
import logging
import math
import os
from collections import defaultdict
from datetime import datetime, timezone


from utilities.utils import new_york_timezone, REGULAR_HOURS_END_TIME, is_early_closing_time, is_early_trade, \
    is_first_five_minutes_of_closing_time, ISRAEL_TIMEZONE, UNLIMITED_PREDICTION_EVALUATION_DIR, \
    LIMITED_PREDICTION_EVALUATION_DIR
from .market_data_fetcher import MarketDataFetcher

logger = logging.getLogger(__name__)

# Analysis-time windows: every record, records sampled during early trade, and records
# sampled in the first five minutes of closing time. Each has its own percentage buckets
# and quantiles folder.
WINDOWS = ('all', 'early_trade', 'very_early_trade')


class EvaluationPaths:
    """The files of one evaluation folder: the daily predictions_<expiry>.csv files
    StrikeFinder logs into it, and every file PredictionsEvaluator derives from them."""

    def __init__(self, base_dir):
        self.base_dir = base_dir
        self.name = os.path.basename(base_dir)
        self.predictions_csv_pattern = f"{base_dir}/predictions_*.csv"
        self.all_predictions_csv = f"{base_dir}/predictions.csv"
        self.prediction_averages_csv = f"{base_dir}/prediction_averages.csv"
        self.percentage_buckets_dir = f"{base_dir}/percentage_buckets"
        self.quantiles_dir = f"{base_dir}/quantiles"
        # {window: that window's probability buckets file}
        self.probability_buckets_csv = {window: f"{self.percentage_buckets_dir}/{window}/probability_buckets.csv"
                                        for window in WINDOWS}

    def quantiles_csv(self, window, number_of_quantiles):
        """The quantiles file of one window and division."""
        return f"{self.quantiles_dir}/{window}/quantiles_{number_of_quantiles}.csv"


UNLIMITED_EVALUATION_PATHS = EvaluationPaths(UNLIMITED_PREDICTION_EVALUATION_DIR)
LIMITED_EVALUATION_PATHS = EvaluationPaths(LIMITED_PREDICTION_EVALUATION_DIR)
# Every folder PredictionsEvaluator processes, each on its own.
EVALUATION_PATHS = (UNLIMITED_EVALUATION_PATHS, LIMITED_EVALUATION_PATHS)

# The unlimited folder's files: the Predictor's calibration and the rebuild utility read these.
PREDICTIONS_CSV_PATTERN = UNLIMITED_EVALUATION_PATHS.predictions_csv_pattern
ALL_PREDICTIONS_CSV = UNLIMITED_EVALUATION_PATHS.all_predictions_csv
PREDICTION_AVERAGES_CSV_PATH = UNLIMITED_EVALUATION_PATHS.prediction_averages_csv
PERCENTAGE_BUCKETS_DIR = UNLIMITED_EVALUATION_PATHS.percentage_buckets_dir
PROBABILITY_BUCKETS_CSV_PATH = UNLIMITED_EVALUATION_PATHS.probability_buckets_csv['all']
EARLY_TRADE_PROBABILITY_BUCKETS_CSV_PATH = UNLIMITED_EVALUATION_PATHS.probability_buckets_csv['early_trade']
VERY_EARLY_TRADE_PROBABILITY_BUCKETS_CSV_PATH = UNLIMITED_EVALUATION_PATHS.probability_buckets_csv['very_early_trade']
QUANTILES_DIR = UNLIMITED_EVALUATION_PATHS.quantiles_dir
# After each processed expiration, every division in QUANTILE_DIVISIONS of every window of
# that expiration's folder gets rows appended to its own file, quantiles_<n>.csv (see
# EvaluationPaths.quantiles_csv): one per right and equal-count quantile of all that right's
# evaluated predictions in the folder's predictions.csv.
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
# Columns _append_to_all_predictions adds to every row of a folder's predictions.csv: the
# expiration the record was evaluated for, and whether its stop loss was hit (True/False;
# blank when the record could not be evaluated, e.g. no bars were found for its option).
EXPIRATION_DATE_COLUMN = 'expiration_date'
HIT_STOP_LOSS_COLUMN = 'hit_stop_loss'

def quantiles_csv_path(window, number_of_quantiles):
    """The quantiles file of one window and division in the unlimited folder."""
    return UNLIMITED_EVALUATION_PATHS.quantiles_csv(window, number_of_quantiles)


def record_windows(record_time):
    """The WINDOWS a record sampled at record_time (NY-localized) belongs to."""
    windows = ['all']
    # Same window is_early_closing_hours() checks, applied to when the record was sampled.
    if is_early_closing_time(record_time) or is_early_trade(record_time):
        windows.append('early_trade')
    if is_first_five_minutes_of_closing_time(record_time):
        windows.append('very_early_trade')
    return windows


def load_evaluated_records(predictions_csv=ALL_PREDICTIONS_CSV):
    """The rows of predictions_csv that carry an evaluation result (HIT_STOP_LOSS_COLUMN is
    True/False) and a probability, each as a dict with expiration_date, right, probability,
    hit_stop_loss, estimated_sell_price, stop_loss, expected_profit, minutes_to_expiration
    and the windows it belongs to; and how many rows were skipped, by reason (rows appended
    before HIT_STOP_LOSS_COLUMN existed, rows that could not be evaluated, rows without a
    probability)."""
    records = []
    skipped = defaultdict(int)
    with open(predictions_csv, 'r', newline='') as f:
        for row in csv.DictReader(f, delimiter='\t'):
            hit_stop_loss = (row.get(HIT_STOP_LOSS_COLUMN) or '').strip()
            if hit_stop_loss not in ('True', 'False'):
                skipped['without an evaluation result'] += 1
                continue
            probability = float(row['probability'])
            if math.isnan(probability):
                skipped['without a probability'] += 1
                continue

            records.append({
                'expiration_date': row[EXPIRATION_DATE_COLUMN],
                'right': row['right'],
                'probability': probability,
                'hit_stop_loss': hit_stop_loss == 'True',
                'estimated_sell_price': float(row['estimated_sell_price']),
                'stop_loss': float(row['stop_loss']),
                'expected_profit': float(row['expected_profit']),
                'minutes_to_expiration': int(row['minutes_to_expiration']),
                'windows': record_windows(PredictionsEvaluator._parse_record_time(row['datetime'])),
            })
    return records, dict(skipped)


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
        """Processes the expired predictions files of every folder in EVALUATION_PATHS, each
        into that folder's own result files."""
        now_nyc = datetime.now(new_york_timezone)
        processed_unlimited_file = False
        for paths in EVALUATION_PATHS:
            for csv_path in glob.glob(paths.predictions_csv_pattern):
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

                evaluated_rows = await self._process_file(csv_path, expiration_date_str, paths)
                if evaluated_rows is not None:
                    if paths is UNLIMITED_EVALUATION_PATHS:
                        processed_unlimited_file = True
                    self._append_to_all_predictions(csv_path, evaluated_rows, expiration_date_str,
                                                    paths.all_predictions_csv)
                    self._log_quantiles(expiration_date_str, paths)
                    os.remove(csv_path)
                    logger.info(f"PredictionsEvaluator: Deleted {csv_path} after processing")

        # The calibration reads only the unlimited folder's aggregated buckets.
        if processed_unlimited_file:
            # The aggregated bucket files just got new rows, so the predictor's calibration
            # corrections are stale. Imported here: predictor imports this module.
            from .predictor import Predictor
            Predictor().load_calibration_corrections()

    @staticmethod
    def _append_to_all_predictions(csv_path, evaluated_rows, expiration_date_str, all_predictions_csv):
        """Appends evaluated_rows (every row of csv_path, in file order, as _process_file
        returned them) to all_predictions_csv (the predictions.csv of csv_path's folder) with
        csv_path's columns plus EXPIRATION_DATE_COLUMN and HIT_STOP_LOSS_COLUMN, so that the
        whole evaluation can be rebuilt from that one file
        (utilities/rebuild_prediction_evaluation.py).

        When all_predictions_csv doesn't exist yet, it is created with a header first. When
        its header lacks some of these columns (it was written before they were added), it
        is rewritten first with the missing columns added, blank in its existing rows."""
        with open(csv_path, 'r', newline='') as f:
            file_columns = next(csv.reader(f, delimiter='\t'), [])
        if not file_columns:
            return
        columns = file_columns + [c for c in (EXPIRATION_DATE_COLUMN, HIT_STOP_LOSS_COLUMN) if c not in file_columns]

        os.makedirs(os.path.dirname(all_predictions_csv), exist_ok=True)
        write_header = not os.path.exists(all_predictions_csv)
        if not write_header:
            columns = PredictionsEvaluator._extend_all_predictions_columns(columns, all_predictions_csv)

        with open(all_predictions_csv, 'a', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=columns, delimiter='\t', restval='', extrasaction='ignore')
            if write_header:
                writer.writeheader()
            for row in evaluated_rows:
                hit_stop_loss = row.get(HIT_STOP_LOSS_COLUMN)
                writer.writerow({**row, EXPIRATION_DATE_COLUMN: expiration_date_str,
                                 HIT_STOP_LOSS_COLUMN: '' if hit_stop_loss is None else bool(hit_stop_loss)})
        logger.info(f"PredictionsEvaluator: Appended {len(evaluated_rows)} row(s) of {csv_path} to {all_predictions_csv}")

    @staticmethod
    def _extend_all_predictions_columns(columns, all_predictions_csv):
        """Returns the columns to append to the existing all_predictions_csv with: its own
        header's columns, followed by those of columns that it lacks. When it lacks any, the
        file is first rewritten (to a temporary file that is then swapped in) with them added
        to its header and left blank in its existing rows."""
        with open(all_predictions_csv, 'r', newline='') as f:
            reader = csv.DictReader(f, delimiter='\t')
            existing_columns = list(reader.fieldnames or [])
            missing_columns = [c for c in columns if c not in existing_columns]
            if not missing_columns:
                return existing_columns
            existing_rows = list(reader)

        extended_columns = existing_columns + missing_columns
        temporary_path = f"{all_predictions_csv}.tmp"
        with open(temporary_path, 'w', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=extended_columns, delimiter='\t', restval='')
            writer.writeheader()
            writer.writerows(existing_rows)
        os.replace(temporary_path, all_predictions_csv)
        logger.info(f"PredictionsEvaluator: Added the column(s) {missing_columns} to {all_predictions_csv} "
                    f"(blank in its {len(existing_rows)} existing row(s))")
        return extended_columns

    @staticmethod
    def _extract_expiration_date(csv_path):
        filename = os.path.basename(csv_path)
        prefix, suffix = "predictions_", ".csv"
        if not (filename.startswith(prefix) and filename.endswith(suffix)):
            return None
        return filename[len(prefix):-len(suffix)]

    async def _process_file(self, csv_path, expiration_date_str, paths):
        """Groups every sampled record in csv_path by (strike, right) -- the
        same option can appear many times, once per sampling pass during the
        day -- sorted by minutes_to_expiration. For each (strike, right)
        group, fetches that option's minute bars once (covering the group's
        earliest sample through expiration) and, for every record, finds the
        maximal high from that record's own sampling time until expiration
        to decide whether the stop loss was hit: realized_profit is
        estimated_sell_price if not, or estimated_sell_price - stop_loss if
        it was. Finally averages realized_profit across every record in the
        file. The averages and buckets are written to the files of paths (csv_path's folder).

        Returns every row of csv_path, in file order, each evaluated one carrying max_high,
        hit_stop_loss and realized_profit; or None when no record could be evaluated (then
        nothing is logged)."""

        logger.info(f"Processing the {paths.name} predictions for {expiration_date_str}")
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
                windows = record_windows(record_start_time)
                is_early_trade_record = 'early_trade' in windows
                is_very_early_trade_record = 'very_early_trade' in windows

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
        self._log_averages(paths.prediction_averages_csv, expiration_date_str, expected_profits_of_right,
                           realized_profits_of_right)
        self._log_buckets(paths.probability_buckets_csv['all'], expiration_date_str, bucket_record_counts,
                          bucket_hit_counts)
        self._log_buckets(paths.probability_buckets_csv['early_trade'], expiration_date_str,
                          early_closing_bucket_record_counts, early_closing_bucket_hit_counts)
        self._log_buckets(paths.probability_buckets_csv['very_early_trade'], expiration_date_str,
                          very_early_closing_bucket_record_counts, very_early_closing_bucket_hit_counts)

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
    def _log_quantiles(expiration_date_str, paths):
        """For every window and division in QUANTILE_DIVISIONS, appends to its quantiles file
        in paths (paths.quantiles_csv, QUANTILES_FILE_COLUMNS) the quantiles of each right's
        evaluated predictions in the whole paths.all_predictions_csv (see
        load_evaluated_records), under
        results_date expiration_date_str: per right, the predictions ordered by predicted
        probability split into groups of (as near as possible) equal size, one row per group
        with its probability range, mean predicted probability, observed survival rate,
        stop-loss hits and sample count. A right without predictions gets no rows. Nothing
        is written to a quantiles file with a different header (see _has_header)."""
        if not os.path.exists(paths.all_predictions_csv):
            return
        records, _ = load_evaluated_records(paths.all_predictions_csv)
        for window in WINDOWS:
            records_of_right = {right: [record for record in records
                                        if window in record['windows'] and record['right'] == right]
                                for right in RIGHTS}
            if not any(records_of_right.values()):
                continue

            for number_of_quantiles in QUANTILE_DIVISIONS:
                quantiles_file = paths.quantiles_csv(window, number_of_quantiles)
                if not PredictionsEvaluator._has_header(quantiles_file, QUANTILES_FILE_COLUMNS):
                    continue
                os.makedirs(os.path.dirname(quantiles_file), exist_ok=True)
                write_header = not os.path.exists(quantiles_file)
                with open(quantiles_file, 'a', newline='') as f:
                    writer = csv.writer(f, delimiter='\t')
                    if write_header:
                        writer.writerow(QUANTILES_FILE_COLUMNS)
                    for right in RIGHTS:
                        for group_values in PredictionsEvaluator.quantile_values(number_of_quantiles,
                                                                                 records_of_right[right]):
                            writer.writerow([expiration_date_str, right] + group_values)
            counts = ', '.join(f"{right}: {len(records_of_right[right])}" for right in RIGHTS)
            logger.info(f"Logged the {paths.name} quantiles of the {window} window ({counts} prediction(s)) for "
                        f"{expiration_date_str}")

    @staticmethod
    def quantile_values(number_of_quantiles, records):
        """The quantiles of records (each with probability and hit_stop_loss), as one list per
        group: the QUANTILES_COLUMNS values after results_date. The records, ordered by
        probability, are split into number_of_quantiles groups of (as near as possible)
        equal size. Records with the same probability are never split: they all go to the
        group in which the first of them falls, so a group can end up empty when there are
        too few distinct probabilities. Empty when there are no records."""
        total_count = len(records)
        if not total_count:
            return []

        groups = [[] for _ in range(number_of_quantiles)]
        records_before = 0
        for _, same_probability in itertools.groupby(sorted(records, key=lambda r: r['probability']),
                                                     key=lambda r: r['probability']):
            same_probability = list(same_probability)
            group = min(records_before * number_of_quantiles // total_count, number_of_quantiles - 1)
            groups[group].extend(same_probability)
            records_before += len(same_probability)

        values = []
        for group, group_records in enumerate(groups, start=1):
            if not group_records:
                values.append([group, '', '', '', '', 0, 0])
                continue
            samples = len(group_records)
            probabilities = [record['probability'] for record in group_records]
            hits = sum(1 for record in group_records if record['hit_stop_loss'])
            values.append([group, f"{min(probabilities):.4f}", f"{max(probabilities):.4f}",
                           f"{sum(probabilities) / samples:.4f}", f"{(samples - hits) / samples:.4f}", hits, samples])
        return values

    @staticmethod
    def _log_averages(averages_csv, expiration_date_str, expected_profits_of_right, realized_profits_of_right):
        """For each right with evaluated records, one row (AVERAGES_COLUMNS) of averages_csv
        with its average expected profit, average realized profit and their difference. Both
        profit arguments are keyed by right. Nothing is written when averages_csv has a
        different header (see _has_header)."""
        if not PredictionsEvaluator._has_header(averages_csv, AVERAGES_COLUMNS):
            return
        os.makedirs(os.path.dirname(averages_csv), exist_ok=True)
        write_header = not os.path.exists(averages_csv)
        with open(averages_csv, 'a', newline='') as f:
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
        os.makedirs(os.path.dirname(log_file), exist_ok=True)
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
