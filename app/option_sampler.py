import asyncio
import json
import os
import random
from datetime import datetime, timedelta
from types import SimpleNamespace

from utilities.utils import *
from utilities.ib_utils import *

from .max_loss_calculator import MaxLossCalculator
from .target_delta_calculator import TargetDeltaCalculator
from .strike_finder import StrikeFinder
from .price_estimator import PriceEstimator
from .market_data_fetcher import MarketDataFetcher
from .positions_manager import PositionsManager
from .predictor import Predictor
from .limit_adjuster import LimitAdjuster
from .trading_bot import TradingBot

logger = logging.getLogger(__name__)

DEFAULT_NUMBER_OF_SAMPLES_PER_DAY = 4
DEFAULT_TARGET_DELTA_TOP_MULTIPLIER = 3
DEFAULT_RUN_AFTER_HOURS_ONLY = True


class OptionSampler:
    _instance = None

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super(OptionSampler, cls).__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if not self._initialized:
            self.market_data_fetcher = MarketDataFetcher()
            self.max_loss_calculator = MaxLossCalculator()
            self.target_delta_calculator = TargetDeltaCalculator()
            self.strike_finder = StrikeFinder()
            self.trading_bot = TradingBot()
            self.limit_adjuster = LimitAdjuster()
            self.price_estimator = PriceEstimator()
            self.predictor = Predictor()

            self.number_of_samples_per_day = DEFAULT_NUMBER_OF_SAMPLES_PER_DAY
            self.target_delta_top_multiplier = DEFAULT_TARGET_DELTA_TOP_MULTIPLIER
            self.run_after_hours_only = DEFAULT_RUN_AFTER_HOURS_ONLY
            self.schedule_date = None
            self.sample_times = []
            self.collected_samples = []
            self.store_expired_samples_task = None
            self._load_cached_collected_samples()
            self._initialized = True

    def _load_cached_collected_samples(self):
        def as_float(value):
            return float(value) if value not in (None, '') else None

        try:
            with open(CACHED_JSON_PATH, 'r') as f:
                state = json.load(f)
            for sample in state.get('random_states', []):
                date = sample.get('date')
                strike = sample.get('strike')
                right = sample.get('right')
                if not date or strike is None or not right:
                    continue

                expiry = datetime.strptime(date, "%d/%m/%y").strftime("%Y%m%d")

                contract_id_raw = sample.get('contract_id')
                contract_id = int(contract_id_raw) if contract_id_raw not in (None, '') else None
                strike = float(strike)
                target_delta = as_float(sample.get('target_delta')) or 0.0
                estimated_sell_price = as_float(sample.get('estimated_sell_price')) or 0.0
                stop_loss = as_float(sample.get('stop_loss'))
                bid_delta = as_float(sample.get('bid_delta'))
                ask_delta = as_float(sample.get('ask_delta'))
                last_delta = as_float(sample.get('last_delta'))
                model_delta = as_float(sample.get('model_delta'))
                gamma = as_float(sample.get('gamma'))
                vega = as_float(sample.get('vega'))
                theta = as_float(sample.get('theta'))
                minutes_to_expiration_raw = sample.get('minutes_to_expiration')
                minutes_to_expiration = int(minutes_to_expiration_raw) if minutes_to_expiration_raw not in (None, '') else None
                distance_to_strike_pct = as_float(sample.get('distance_to_strike_pct'))
                distance_to_stop_pct = as_float(sample.get('distance_to_stop_pct'))
                atm_iv = as_float(sample.get('atm_iv'))
                contract_iv = as_float(sample.get('contract_iv'))
                max_ask = as_float(sample.get('max_ask')) or 0.0

                out_of_the_money_probability = None
                expected_profit = None

                if stop_loss is not None:
                    stop_loss_per_option = stop_loss - estimated_sell_price
                    option_stub = SimpleNamespace(right=right, strike=strike)
                    out_of_the_money_probability = self.predictor.predict_out_of_the_money_probability(
                        option_stub, right, estimated_sell_price, stop_loss_per_option,
                        bid_delta, ask_delta, last_delta, model_delta, gamma, vega, theta,
                        minutes_to_expiration, atm_iv, contract_iv, distance_to_strike_pct,
                    )
                    expected_profit = calculate_expected_profit(estimated_sell_price, stop_loss_per_option, out_of_the_money_probability)

                self.collected_samples.append(PositionInitialState(
                    is_executed=0,
                    strike=strike, right=right, expiry=expiry,
                    target_delta=target_delta,
                    contract_id=contract_id,
                    estimated_sell_price=estimated_sell_price,
                    stop_loss=stop_loss,
                    bid_delta=bid_delta, ask_delta=ask_delta, last_delta=last_delta, model_delta=model_delta,
                    gamma=gamma, vega=vega, theta=theta,
                    minutes_to_expiration=minutes_to_expiration,
                    distance_to_strike_pct=distance_to_strike_pct,
                    distance_to_stop_pct=distance_to_stop_pct,
                    atm_iv=atm_iv,
                    contract_iv=contract_iv,
                    out_of_the_money_probability=out_of_the_money_probability,
                    expected_profit=expected_profit,
                    max_ask=max_ask,
                ))
            logger.info(f"Loaded {len(self.collected_samples)} random samples from cache")
        except Exception as e:
            logger.warning(f"Could not load cached random samples: {e}")

    def load_config(self):
        """Reads configuration from OPTION_TRADER_CONFIG_PATH."""
        try:
            if os.path.exists(OPTION_TRADER_CONFIG_PATH):
                with open(OPTION_TRADER_CONFIG_PATH, "r") as f:
                    config = json.load(f)

                new_number_of_samples_per_day = config.get("number_of_samples_per_day", DEFAULT_NUMBER_OF_SAMPLES_PER_DAY)
                if new_number_of_samples_per_day != self.number_of_samples_per_day:
                    logger.info(f"OptionSampler: number_of_samples_per_day changed from {self.number_of_samples_per_day} to {new_number_of_samples_per_day}")
                    self.number_of_samples_per_day = new_number_of_samples_per_day
                    self.schedule_date = None

                new_target_delta_top_multiplier = config.get("target_delta_top_multiplier", DEFAULT_TARGET_DELTA_TOP_MULTIPLIER)
                if new_target_delta_top_multiplier != self.target_delta_top_multiplier:
                    logger.info(f"OptionSampler: target_delta_top_multiplier changed from {self.target_delta_top_multiplier} to {new_target_delta_top_multiplier}")
                    self.target_delta_top_multiplier = new_target_delta_top_multiplier

                new_run_after_hours_only = config.get("run_after_hours_only", DEFAULT_RUN_AFTER_HOURS_ONLY)
                if new_run_after_hours_only != self.run_after_hours_only:
                    logger.info(f"OptionSampler: run_after_hours_only changed from {self.run_after_hours_only} to {new_run_after_hours_only}")
                    self.run_after_hours_only = new_run_after_hours_only
        except Exception as e:
            logger.error(f"OptionSampler: Error reading config: {e}")


    def _get_closed_periods(self, cal, start_time, expiration_time):
        """Returns the sorted (start, end) NYC-localized closed-market intervals that fall between
        consecutive trading sessions in [start_time, expiration_time). When those sessions are on
        consecutive calendar days this is just that day's nightly break; when a holiday or weekend
        separates them, the interval spans the whole non-trading gap."""
        sessions = cal.sessions_in_range(start_time.date(), expiration_time.date())
        closed_periods = []
        for prev_session, next_session in zip(sessions[:-1], sessions[1:]):
            period_start = new_york_timezone.localize(datetime.combine(prev_session.date(), AFTER_HOURS_END_TIME))
            period_end = new_york_timezone.localize(
                datetime.combine(next_session.date() - timedelta(days=1), PREMARKET_START_TIME))
            if period_end > period_start:
                closed_periods.append((period_start, period_end))
        return closed_periods

    def _skip_closed_periods(self, start_time, elapsed_open, closed_periods):
        """Maps an elapsed "market open" duration measured from start_time to the actual wall-clock
        time, skipping over any closed_periods encountered along the way."""
        cursor = start_time
        remaining = elapsed_open
        for period_start, period_end in closed_periods:
            if period_start <= cursor:
                continue
            gap = period_start - cursor
            if remaining <= gap:
                return cursor + remaining
            remaining -= gap
            cursor = period_end
        return cursor + remaining

    def build_schedule(self, now_nyc):
        """Divide [previous SPX expiration close, next SPX expiration close) into number_of_samples_per_day
        periods, considering only the time the market is actually open (excluding nightly breaks and any
        holiday/weekend closures in between)."""
        cal = get_nyse_calendar()
        start_time = cal.previous_close(now_nyc).astimezone(new_york_timezone)
        if cal.is_session(now_nyc.date().strftime('%Y-%m-%d')):
            todays_close = new_york_timezone.localize(datetime.combine(now_nyc.date(), REGULAR_HOURS_END_TIME))
            if todays_close <= now_nyc:
                start_time = max(start_time, todays_close)
        current_trading_day = get_current_trading_day()
        next_expiration_date = datetime.strptime(current_trading_day, '%Y%m%d').date()
        expiration_time = new_york_timezone.localize(datetime.combine(next_expiration_date, REGULAR_HOURS_END_TIME))

        closed_periods = self._get_closed_periods(cal, start_time, expiration_time)
        total_closed = sum((end - start for start, end in closed_periods), timedelta())
        open_duration = (expiration_time - start_time) - total_closed

        period_length = open_duration / self.number_of_samples_per_day
        self.sample_times = [
            self._skip_closed_periods(start_time, i * period_length, closed_periods)
            for i in range(self.number_of_samples_per_day)
        ]
        self.schedule_date = current_trading_day

        number_of_collected_samples = sum(
            1 for sample in self.collected_samples
            if new_york_timezone.localize(datetime.combine(datetime.strptime(sample.expiry, '%Y%m%d').date(), REGULAR_HOURS_END_TIME)) >= now_nyc
        )
        self.sample_times = self.sample_times[number_of_collected_samples:]

        if not self.sample_times:
            logger.warning(f"Will not build a schedule since all slots were already used")
            return

        logger.info(
            f"Built a schedule of {len(self.sample_times)} samples "
            f"from {start_time} to {expiration_time}")
        formatted_sample_times = [t.strftime('%d/%m/%Y %H:%M') for t in self.sample_times]
        logger.info(f"Sample times: {formatted_sample_times}")

    async def run(self):
        logger.info("Starting sampling loop...")
        while True:
            try:
                self.load_config()

                now_nyc = datetime.now(new_york_timezone)

                if self.collected_samples and (is_after_hours() or not self.run_after_hours_only):
                    if self.store_expired_samples_task is None or self.store_expired_samples_task.done():
                        self.store_expired_samples_task = asyncio.create_task(self._store_expired_samples())
                    else:
                        logger.info("Previous storing of the expired samples is still running, not starting another")

                if self.schedule_date != get_current_trading_day() and not (
                        NEW_OPTION_EXPLORATION_START_TIME < now_nyc.time() < REGULAR_HOURS_END_TIME):
                    self.build_schedule(now_nyc)

                if self.sample_times and now_nyc >= self.sample_times[0]:
                    logger.info("Checking next sample...")
                    if is_market_open():
                        result = self.collect_sample()
                    else:
                        logger.warning("Market is closed, skipping this sample")
                        result = SUCCESS
                    if result == SUCCESS:
                        self.sample_times.pop(0)

                if is_market_open() and self.collected_samples:
                    cached_options = self.strike_finder.get_cached_options()
                    for sample in self.collected_samples:
                        expiry_date = datetime.strptime(sample.expiry, '%Y%m%d').date()
                        expiry_datetime = new_york_timezone.localize(datetime.combine(expiry_date, REGULAR_HOURS_END_TIME))
                        if expiry_datetime < now_nyc:
                            continue
                        cached_option = cached_options[sample.right].get(sample.strike)
                        if cached_option:
                            current_ask = extract_ask(cached_option.ticker)
                            if current_ask is not None and not math.isnan(current_ask) and current_ask > sample.max_ask:
                                logger.info(f"Got new max ask for {get_option_name(sample)}: {current_ask}")
                                sample.max_ask = current_ask

            except Exception:
                logger.exception("OptionSampler: Loop error:")

            await asyncio.sleep(300)

    async def _store_expired_samples(self):
        try:
            now_nyc = datetime.now(new_york_timezone)
            logger.info("Starting storing the expired samples...")
            for sample in list(self.collected_samples):
                expiry_date = datetime.strptime(sample.expiry, '%Y%m%d').date()
                expiry_datetime = new_york_timezone.localize(datetime.combine(expiry_date, REGULAR_HOURS_END_TIME))
                if expiry_datetime < now_nyc:
                    max_ask = await self.market_data_fetcher.find_max_ask(sample)
                    if max_ask == 0:
                        logger.error(f"No max ask found for {get_option_name(sample)}")
                        continue
                    sample.max_ask = max_ask
                    logger.info(f"Storing an expired sample for {get_option_name(sample)}")
                    PositionsManager()._log_close_event(sample)
                    self.collected_samples.remove(sample)
                    await asyncio.sleep(10)
            logger.info("Done storing the expired samples")
        except Exception:
            logger.exception("OptionSampler: Error while storing the expired samples:")

    def collect_sample(self):
        right = random.choice(['C', 'P'])
        stop_loss_per_option = self.max_loss_calculator.calculate_max_loss(right)
        stop_loss_per_option = random.uniform(stop_loss_per_option * 0.50, stop_loss_per_option * 1.5)
        target_delta_base, _ = self.target_delta_calculator.calculate_max_loss_based_target_delta(right, stop_loss_per_option)
        target_delta_top = target_delta_base * self.target_delta_top_multiplier
        target_delta_bottom = target_delta_base * 0.75
        option = None
        for attempt in range(10):
            target_delta = random.uniform(target_delta_bottom, target_delta_top)
            logger.info(f"Collecting the next sample... target delta: {target_delta:.3f} (picked randomly from ({target_delta_bottom:.3f}, {target_delta_top:.3f}))")
            option = self.strike_finder.get_cached_low_delta_option(target_delta, right)
            if option is not None:
                break
            logger.warning(f"No option could be found for sample collection (right: {right}, target_delta: {target_delta}, attempt: {attempt + 1})")

        if option is None:
            return FAILED

        estimated_sell_price = self.price_estimator.estimate_sell_price(option)
        stop_loss = self.limit_adjuster.adjust_limit_to_market_rules(estimated_sell_price + stop_loss_per_option)
        minimal_sell_price = self.trading_bot.calculate_minimal_sell_price(option.ticker.last, option.lastTradeDateOrContractMonth)
        if estimated_sell_price < minimal_sell_price:
            logger.warning(f"Sampled option is sold for {estimated_sell_price} but the minimal sell price is {minimal_sell_price}")
            return FAILED

        bid_delta, ask_delta, last_delta, model_delta = get_individual_deltas(option.ticker)
        gamma = get_model_gamma(option.ticker)
        vega = get_model_vega(option.ticker)
        theta = get_model_theta(option.ticker)
        minutes_to_expiration = get_minutes_to_expiration(option)
        atm_iv = self.market_data_fetcher.get_cached_spx_implied_volatility(right)
        distance_to_strike_pct = get_distance_to_strike_pct(option, self.market_data_fetcher)
        distance_to_stop_pct = get_distance_to_stop_pct(option, self.market_data_fetcher, stop_loss)
        contract_iv = get_model_iv(option.ticker)

        delta_values = [d for d in (bid_delta, ask_delta, last_delta, model_delta) if d is not None]
        max_delta = max(delta_values) if delta_values else None
        if max_delta and max_delta > target_delta * self.target_delta_top_multiplier:
            logger.info(f"Error during sample collection: max delta ({max_delta}) is greater than the multiplied target delta ({target_delta * self.target_delta_top_multiplier})")
            return FAILED

        out_of_the_money_probability = self.predictor.predict_out_of_the_money_probability(
            option, right, estimated_sell_price, stop_loss_per_option,
            bid_delta, ask_delta, last_delta, model_delta, gamma, vega, theta,
            minutes_to_expiration, atm_iv, contract_iv, distance_to_strike_pct,
        )
        expected_profit = calculate_expected_profit(estimated_sell_price, stop_loss_per_option, out_of_the_money_probability)

        random_sample = PositionInitialState(
            is_executed=0,
            strike=option.strike, right=option.right, expiry=option.lastTradeDateOrContractMonth,
            estimated_sell_price=estimated_sell_price,
            target_delta=target_delta,
            contract_id=option.conId,
            stop_loss=stop_loss,
            bid_delta=bid_delta, ask_delta=ask_delta, last_delta=last_delta, model_delta=model_delta,
            gamma=gamma, vega=vega, theta=theta,
            minutes_to_expiration=minutes_to_expiration,
            atm_iv=atm_iv,
            contract_iv=contract_iv,
            distance_to_strike_pct=distance_to_strike_pct,
            distance_to_stop_pct=distance_to_stop_pct,
            out_of_the_money_probability=out_of_the_money_probability,
            expected_profit=expected_profit,
        )

        self.collected_samples.append(random_sample)
        logger.info(f"Collected sample {get_option_name(option)}, expiration date: {random_sample.expiry}")
        return SUCCESS
