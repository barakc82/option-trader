import asyncio
import math
from datetime import datetime, date, timedelta

from utilities.utils import *
from utilities.ib_utils import *
from .account_data import AccountData
from .market_data_fetcher import MarketDataFetcher
from .max_loss_calculator import MaxLossCalculator
from .net_worth_calculator import NetWorthCalculator
from .option_data_fetcher import OptionDataFetcher
from .predictor import Predictor
from .price_estimator import PriceEstimator
from .price_levels_manager import PriceLevelsManager
from .strike_finder import StrikeFinder
from .target_delta_calculator import TargetDeltaCalculator
from .connection_manager import ConnectionManager
from .limit_adjuster import LimitAdjuster
from .trading_bot import TradingBot

TIME_UNTIL_NEXT_SELL_CHECK = 120
MINIMAL_SELL_PRICE_FOR_GENERAL_MARGIN_REDUCTION = MINIMAL_SELL_PRICE + 0.1
# How many of the latest candidate progress entries are kept per right.
MAX_CANDIDATE_PROGRESS_ENTRIES = 3

logger = logging.getLogger(__name__)


def candidate_progress_timestamp():
    """The time of a candidate progress entry or log entry: Israel time, e.g. 25/11/26 17:03:42."""
    return datetime.now(ISRAEL_TIMEZONE).strftime('%d/%m/%y %H:%M:%S')


def find_all_buy_trades(option, open_buy_trades):
    buy_trades_for_position = []
    for open_buy_trade in open_buy_trades:
        if option.conId == open_buy_trade.contract.conId and open_buy_trade.order.action.upper() == 'BUY':
            buy_trades_for_position.append(open_buy_trade)
    return buy_trades_for_position


class OpportunityExplorer:
    _instance = None

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super(OpportunityExplorer, cls).__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if not self._initialized:
            self.ib = ConnectionManager().ib
            self.account_data = AccountData()
            self.market_data_fetcher = MarketDataFetcher()
            self.option_data_fetcher = OptionDataFetcher()
            self.trading_bot = TradingBot()
            self.limit_adjuster = LimitAdjuster()
            self.price_estimator = PriceEstimator()
            self.predictor = Predictor()
            self.net_worth_calculator = NetWorthCalculator()
            self.max_loss_calculator = MaxLossCalculator()
            # Imported here, not at the top: pending_trades_manager imports this module.
            from .pending_trades_manager import PendingTradesManager
            self.pending_trades_manager = PendingTradesManager()
            self.last_submit_order_attempt_time = 0
            self.can_submit_orders = True
            self.price_levels_manager = PriceLevelsManager()
            self.call_margin_reduction = None
            self.put_margin_reduction = None
            self.last_call_margin_reduction_record_time = 0
            self.last_put_margin_reduction_record_time = 0
            self.last_margin_lock_resolution_attempt_time = 0
            # Per right, the latest entries (oldest first) monitoring the progress of the
            # candidate options for selling; written to the state file by StateUpdater.
            self.candidate_progress = {'C': [], 'P': []}
            # Per right, the most recent entry of candidate_progress[right] (None until the
            # first one); its log gets an entry every time that candidate fails.
            self.current_candidate_entry = {'C': None, 'P': None}

            # Dynamic config fields
            self.should_write_options_overnight = True
            self.should_monitor_only = False
            self.should_resolve_margin_locks = True

            self._initialized = True

    def load_config(self):
        """Reads configuration from OPTION_TRADER_CONFIG_PATH."""
        config_path = OPTION_TRADER_CONFIG_PATH
        try:
            if os.path.exists(config_path):
                with open(config_path, "r") as f:
                    config = json.load(f)

                    new_write_overnight = config.get("should_write_options_overnight", True)
                    if new_write_overnight != self.should_write_options_overnight:
                        logger.info(
                            f"OpportunityExplorer: should_write_options_overnight changed from {self.should_write_options_overnight} to {new_write_overnight}")
                        self.should_write_options_overnight = new_write_overnight

                    new_monitor_only = config.get("should_monitor_only", False)
                    if new_monitor_only != self.should_monitor_only:
                        logger.info(
                            f"OpportunityExplorer: should_monitor_only changed from {self.should_monitor_only} to {new_monitor_only}")
                        self.should_monitor_only = new_monitor_only

                    new_resolve_margin_locks = config.get("should_resolve_margin_locks", True)
                    if new_resolve_margin_locks != self.should_resolve_margin_locks:
                        logger.info(
                            f"OpportunityExplorer: should_resolve_margin_locks changed from {self.should_resolve_margin_locks} to {new_resolve_margin_locks}")
                        self.should_resolve_margin_locks = new_resolve_margin_locks

        except Exception as e:
            logger.error(f"OpportunityExplorer: Error reading config: {e}")

    async def explore_opportunities(self):
        # 1. Refresh dynamic config at the start of each iteration
        self.load_config()

        current_time = time.time()
        if self.call_margin_reduction and current_time - self.last_call_margin_reduction_record_time > 120:
            self.call_margin_reduction = None
        if self.put_margin_reduction and current_time - self.last_put_margin_reduction_record_time > 120:
            self.put_margin_reduction = None

        logger.info("Exploring new opportunities")
        reference_price = self.market_data_fetcher.get_reference_price()
        if math.isnan(reference_price):
            logger.error("Reference price is NaN, cannot explore opportunities")
            return
        date = get_current_trading_day()
        options = await self.option_data_fetcher.get_options(date)
        options = [option for option in options if (option.right == 'P' and option.strike < reference_price) or (
                option.right == 'C' and option.strike > reference_price)]
        open_trades = self.trading_bot.get_open_trades()
        short_options = self.trading_bot.get_short_options()

        # Build a mapping of conId -> contract from existing trades and positions
        # These contract objects might already have tickers attached
        existing_contracts = {t.contract.conId: t.contract for t in open_trades}
        for pos in short_options:
            if pos.contract.conId not in existing_contracts:
                existing_contracts[pos.contract.conId] = pos.contract

        # Replace options in the list with existing ones if found
        for i, option in enumerate(options):
            if option.conId in existing_contracts:
                options[i] = existing_contracts[option.conId]

        self.can_submit_orders = time.time() - self.last_submit_order_attempt_time > TIME_UNTIL_NEXT_SELL_CHECK

        # During after hours trading it is ok to submit orders close in time
        if is_switched_to_overnight_trading():
            # Using dynamic config value
            self.can_submit_orders = self.should_write_options_overnight

        self.can_submit_orders &= not self.should_monitor_only

        if self.can_submit_orders:
            logger.info("Trying to sell put options")
            sell_put_option_result = await self.try_to_sell_put_options(open_trades, options)

            logger.info("Trying to sell call options")
            sell_call_option_result = await self.try_to_sell_call_options(open_trades, options)

            if sell_call_option_result.success or sell_put_option_result.success:
                self.last_submit_order_attempt_time = time.time()
            logger.info("Done exploring possible opportunities")
        else:
            next_sell_check_time = self.last_submit_order_attempt_time + TIME_UNTIL_NEXT_SELL_CHECK
            date_str = datetime.fromtimestamp(next_sell_check_time).strftime("%H:%M")
            logger.info(f"Next sell check will be at {date_str}")

    async def try_to_sell_call_options(self, open_trades, options):
        if not self.limit_adjuster.is_ready():
            return SellOptionResult()

        call_options = [option for option in options if option.right == 'C']
        if not call_options:
            logger.error("No call options found")
            return SellOptionResult()

        target_delta_calculator = TargetDeltaCalculator()
        target_delta = await target_delta_calculator.calculate_target_delta('C')

        call_option, is_ml_derived, slots_limit = await self.find_call_candidate(call_options, target_delta)

        if not call_option:
            return SellOptionResult()
        ml_suffix = " (ML)" if is_ml_derived else ""
        self.add_candidate_progress_entry('C', f"Checking candidate option {get_option_name(call_option)}{ml_suffix}")

        estimated_sell_price = self.price_estimator.estimate_sell_price(call_option)
        if estimated_sell_price < 0:
            self.report_candidate_log_entry('C', f"Failed to estimate the selling price of {get_option_name(call_option)}",
                                            logging.ERROR)
            return SellOptionResult()
        self.price_levels_manager.update_last_option_price(estimated_sell_price, 'C', is_ml_derived)

        stop_loss_per_option = self.max_loss_calculator.calculate_max_loss('C')
        if stop_loss_per_option < estimated_sell_price:
            self.report_candidate_log_entry(
                'C', f"Failed to sell {get_option_name(call_option)} since the acceptable loss ({stop_loss_per_option:2f})"
                     f" is smaller than the option price ({estimated_sell_price})")
            return SellOptionResult()

        max_options_for_market_rise = await self.calculate_max_allowed_call_options(call_option)
        if not max_options_for_market_rise:
            return SellOptionResult()

        await self.cancel_all_buy_trades(open_trades, call_option)

        bid_delta, ask_delta, last_delta, model_delta = get_individual_deltas(call_option.ticker)
        stop_loss = self.limit_adjuster.adjust_limit_to_market_rules(estimated_sell_price + stop_loss_per_option)
        gamma = get_model_gamma(call_option.ticker)
        vega = get_model_vega(call_option.ticker)
        theta = get_model_theta(call_option.ticker)
        minutes_to_expiration = get_minutes_to_expiration(call_option)
        atm_iv = self.market_data_fetcher.get_cached_spx_implied_volatility('C')
        distance_to_strike_pct = get_distance_to_strike_pct(call_option, self.market_data_fetcher)
        distance_to_stop_pct = get_distance_to_stop_pct(call_option, self.market_data_fetcher, stop_loss)
        contract_iv = get_model_iv(call_option.ticker)

        out_of_the_money_probability = self.predictor.predict_out_of_the_money_probability(
            call_option, 'C', estimated_sell_price, stop_loss_per_option,
            bid_delta, ask_delta, last_delta, model_delta, gamma, vega, theta,
            minutes_to_expiration, atm_iv, contract_iv, distance_to_strike_pct,
        )
        expected_profit = calculate_expected_profit(estimated_sell_price, stop_loss_per_option,
                                                    out_of_the_money_probability)
        quantity = min(slots_limit, max_options_for_market_rise, 2)

        position_initial_state = PositionInitialState(
            is_executed=1,
            strike=call_option.strike, right=call_option.right, expiry=call_option.lastTradeDateOrContractMonth,
            estimated_sell_price=estimated_sell_price,
            target_delta=0 if is_ml_derived else target_delta,
            contract_id=call_option.conId,
            stop_loss=stop_loss,
            bid_delta=bid_delta, ask_delta=ask_delta, last_delta=last_delta, model_delta=model_delta,
            max_ask=extract_ask(call_option.ticker),
            gamma=gamma,
            vega=vega, theta=theta,
            minutes_to_expiration=minutes_to_expiration,
            atm_iv=atm_iv,
            contract_iv=contract_iv,
            distance_to_strike_pct=distance_to_strike_pct,
            distance_to_stop_pct=distance_to_stop_pct,
            out_of_the_money_probability=out_of_the_money_probability,
            expected_profit=expected_profit,
            is_ml_derived=is_ml_derived,
        )

        logger.info(f"Testing sell of {quantity} options of {get_option_name(call_option)}")
        sell_option_result = await self.try_to_sell(call_option, quantity, position_initial_state)
        if sell_option_result.success:
            return sell_option_result

        logger.info('C', f"Failed to sell {quantity} options of {get_option_name(call_option)}")
        if quantity == 2:
            if sell_option_result.no_option_above_minimal_sell_price:
                logger.info("Skipping the testing of selling 1 option since the estimated sell price is below the "
                            "minimal sell price")
            else:
                logger.info(f"Testing sell 1 option of {get_option_name(call_option)}")
                sell_option_result = await self.try_to_sell(call_option, 1, position_initial_state)
                if not sell_option_result.success:
                    logger.info('C', f"Failed to sell 1 option of {get_option_name(call_option)}")

        await self.handle_call_sell_failure(call_option, sell_option_result, call_options, open_trades)
        self.no_call_options_above_minimal_sell_price = sell_option_result.no_option_above_minimal_sell_price
        if sell_option_result.no_option_above_minimal_sell_price:
            self.max_loss_calculator.notify_below_minimal_price_level('C')
        return sell_option_result

    async def handle_call_sell_failure(self, call_option, sell_option_result, call_options, open_trades):
        if sell_option_result.required_initial_margin and not is_switched_to_overnight_trading():
            result = await self.try_to_reduce_initial_margin_for_call_options(call_option,
                                                                              sell_option_result.required_initial_margin,
                                                                              sell_option_result.initial_margin_after,
                                                                              call_options)
            position_options = self.trading_bot.get_short_options()
            number_of_position_calls = sum(
                [-position.position for position in position_options if position.contract.right == 'C'])
            number_of_position_puts = sum(
                [-position.position for position in position_options if position.contract.right == 'P'])
            if result == FAILED and number_of_position_calls * 2 < number_of_position_puts:
                logger.info(
                    f"Margin lock detected, only {number_of_position_calls} call options versus {number_of_position_puts} put options")
                position_puts = [position.contract for position in position_options if position.contract.right == 'P']
                candidate = min(position_puts, key=lambda option: option.strike)
                is_margin_lock_trade_already_open = any(
                    trade.contract.right == 'P' and trade.contract.strike == candidate.strike and trade.order.action.upper() == 'BUY' and trade.order.lmtPrice > 0.05
                    for trade in open_trades)
                if is_margin_lock_trade_already_open:
                    logger.info(f"Margin lock buy trade for {get_option_name(candidate)} is already open")
                elif not self.should_resolve_margin_locks:
                    logger.info("Margin lock resolution is disabled by configuration")
                else:
                    missing_sum = sell_option_result.required_initial_margin - sell_option_result.initial_margin_after
                    calls_fraction = number_of_position_calls / (number_of_position_calls + number_of_position_puts)
                    await self.try_to_resolve_margin_lock(candidate, missing_sum, calls_fraction)
                    return

        self.try_to_publish_available_cheap_option('C')

    async def find_call_candidate(self, call_options, target_delta):
        """Returns (call_option, is_ml_derived): is_ml_derived is True when the option came
        from the max expected-profit path, which is taken while a call ML slot is free."""
        from .positions_manager import PositionsManager  # local import: positions_manager imports this module

        strike_finder = StrikeFinder()
        available_ml_slots_count = PositionsManager().get_available_ml_slots_count('C')
        if available_ml_slots_count > 0:
            logger.info(f"Found available ML slots for {available_ml_slots_count} call options")
            call_option = await strike_finder.get_max_expected_profit_option(call_options, 'C')
            if call_option:
                logger.info(f"Max expected-profit call option found: {get_option_name(call_option)}")
                return call_option, True, available_ml_slots_count
            logger.warning("No max expected-profit call option found, falling back to the low-delta call option")

        call_option = await strike_finder.get_low_delta_call_option(call_options, target_delta)
        if not call_option:
            logger.error("Call option candidate for selling could not be found")
            self.add_candidate_progress_entry('C', f"Call option candidate for selling could not be found")
        return call_option, False, np.inf

    async def calculate_max_allowed_call_options(self, call_option):
        logger.info(f"Testing sell capacity for {get_option_name(call_option)}")
        max_options = await self.net_worth_calculator.calculate_max_options_for_market_rise(call_option)
        if not max_options:
            self.report_candidate_log_entry('C', f"Failed to sell {get_option_name(call_option)} due to projected exposure fee")
        return max_options

    def add_candidate_progress_entry(self, right, title):
        """Appends an entry to right's candidate progress list, keeping only the latest
        MAX_CANDIDATE_PROGRESS_ENTRIES entries, and makes it right's current candidate entry.
        Each entry has its title, the time it was added and a log of the candidate's failures
        (see report_candidate_failure)."""
        entry = {'title': title, 'timestamp': candidate_progress_timestamp(), 'log': []}
        entries = self.candidate_progress[right]
        entries.append(entry)
        del entries[:-MAX_CANDIDATE_PROGRESS_ENTRIES]
        self.current_candidate_entry[right] = entry

    def report_candidate_log_entry(self, right, text, log_level=logging.WARNING):
        """Logs text and appends it, with its time, to the log of right's current candidate
        entry."""
        if log_level:
            logger.log(log_level, text)
        entry = self.current_candidate_entry[right]
        if entry is not None:
            entry['log'].append({'timestamp': candidate_progress_timestamp(), 'text': text})

    def try_to_publish_available_cheap_option(self, right):
        strike_finder = StrikeFinder()
        available_cheap_option = strike_finder.find_first_cheap_option(right)
        if available_cheap_option:
            reduction_data = {
                'option': get_option_name(available_cheap_option)
            }
            if right == 'C' and not self.call_margin_reduction:
                self.call_margin_reduction = reduction_data
                self.last_call_margin_reduction_record_time = time.time()
            elif right == 'P' and not self.put_margin_reduction:
                self.put_margin_reduction = reduction_data
                self.last_put_margin_reduction_record_time = time.time()

    async def try_to_sell(self, option, quantity, position_initial_state: PositionInitialState):
        target_delta = position_initial_state.target_delta
        delta = get_delta_for_sell(option.ticker)
        if delta > target_delta and not position_initial_state.is_ml_derived:
            self.report_candidate_log_entry(option.right, f"Failed to sell {get_option_name(option)} since the delta "
                                                        f"has risen to {delta:.3f}, beyond the target delta of "
                                                        f"{target_delta:.3f}")
            result = SellOptionResult()
            result.success = False
            return result

        start_time = time.time()
        result = await self.trading_bot.try_to_sell(option, quantity, position_initial_state)
        end_time = time.time()
        duration_of_sell_operation = end_time - start_time

        delta = get_delta_for_sell(option.ticker)
        if result.success and delta > target_delta and not position_initial_state.is_ml_derived:
            logger.warning(f"After selling {get_option_name(option)},the delta has risen to {delta:.2f}, "
                           f"beyond the target delta of {target_delta:.2f}. "
                           f"The sell took {duration_of_sell_operation:.2f} seconds")

        if result.success:
            comment = f"Delta: {delta:.3f}, target delta: {target_delta:.3f}"
            order_id_to_order_data[result.trade.order.orderId] = OrderData(comment=comment)
            logger.info(f"Submitted sell option of {get_option_name(option)}, order ID: {result.trade.order.orderId}, "
                        f"target delta: {target_delta:.3f}")
            if position_initial_state.is_ml_derived:
                self.pending_trades_manager.notify_ml_derived_option_sell_submitted(option)
                from .positions_manager import PositionsManager  # local import: positions_manager imports this module
                PositionsManager().notify_ml_derived_option_sell_submitted(option.right)
        elif result.required_initial_margin:
            missing_sum = abs(result.required_initial_margin - result.initial_margin_after)
            self.report_candidate_log_entry(option.right,
                                            text=f"Failed to sell {quantity} options of {get_option_name(option)} because "
                                               f"the required equity is missing {missing_sum:.0f}")
        elif result.no_option_above_minimal_sell_price:
            self.report_candidate_log_entry(option.right,
                                            text=f"Failed to sell {quantity} options of {get_option_name(option)} because "
                                               f"the estimated sell price is below the minimum sell price")
        return result

    async def try_to_sell_put_options(self, open_trades, options):
        if not self.limit_adjuster.is_ready():
            return SellOptionResult()

        put_options = [option for option in options if option.right == 'P']
        if not put_options:
            logger.error("Np put options found")
            return SellOptionResult()

        target_delta_calculator = TargetDeltaCalculator()
        target_delta = await target_delta_calculator.calculate_target_delta('P')

        put_option, is_ml_derived, slots_limit = await self.find_put_candidate(put_options, target_delta)
        if not put_option:
            return SellOptionResult()
        ml_suffix = " (ML)" if is_ml_derived else ""
        self.add_candidate_progress_entry('P', f"Checking candidate option {get_option_name(put_option)}{ml_suffix}")

        estimated_sell_price = self.price_estimator.estimate_sell_price(put_option)
        if estimated_sell_price < 0:
            self.report_candidate_log_entry('P', f"Failed to estimate the selling price of {get_option_name(put_option)}",
                                            logging.ERROR)
            return SellOptionResult()
        self.price_levels_manager.update_last_option_price(estimated_sell_price, 'P', is_ml_derived)

        stop_loss_per_option = self.max_loss_calculator.calculate_max_loss('P')
        if stop_loss_per_option < estimated_sell_price:
            self.report_candidate_log_entry(
                'P', f"Failed to sell {get_option_name(put_option)} since the acceptable loss ({stop_loss_per_option}) "
                     f"is smaller than the option price ({estimated_sell_price})")
            return SellOptionResult()

        max_options_for_market_drop = await self.calculate_max_allowed_put_options(put_option)
        if not max_options_for_market_drop:
            return SellOptionResult()

        await self.cancel_all_buy_trades(open_trades, put_option)

        bid_delta, ask_delta, last_delta, model_delta = get_individual_deltas(put_option.ticker)
        stop_loss = self.limit_adjuster.adjust_limit_to_market_rules(estimated_sell_price + stop_loss_per_option)
        gamma = get_model_gamma(put_option.ticker)
        vega = get_model_vega(put_option.ticker)
        theta = get_model_theta(put_option.ticker)
        minutes_to_expiration = get_minutes_to_expiration(put_option)
        atm_iv = self.market_data_fetcher.get_cached_spx_implied_volatility('P')
        distance_to_strike_pct = get_distance_to_strike_pct(put_option, self.market_data_fetcher)
        distance_to_stop_pct = get_distance_to_stop_pct(put_option, self.market_data_fetcher, stop_loss)
        contract_iv = get_model_iv(put_option.ticker)

        out_of_the_money_probability = self.predictor.predict_out_of_the_money_probability(
            put_option, 'P', estimated_sell_price, stop_loss_per_option,
            bid_delta, ask_delta, last_delta, model_delta, gamma, vega, theta,
            minutes_to_expiration, atm_iv, contract_iv, distance_to_strike_pct,
        )
        expected_profit = calculate_expected_profit(estimated_sell_price, stop_loss_per_option,
                                                    out_of_the_money_probability)
        quantity = min(slots_limit, max_options_for_market_drop, 2)

        position_initial_state = PositionInitialState(
            is_executed=1,
            strike=put_option.strike, right=put_option.right, expiry=put_option.lastTradeDateOrContractMonth,
            estimated_sell_price=estimated_sell_price,
            target_delta=0 if is_ml_derived else target_delta,
            contract_id=put_option.conId,
            stop_loss=stop_loss,
            bid_delta=bid_delta, ask_delta=ask_delta, last_delta=last_delta, model_delta=model_delta,
            max_ask=extract_ask(put_option.ticker),
            gamma=gamma,
            vega=vega, theta=theta,
            minutes_to_expiration=minutes_to_expiration,
            atm_iv=atm_iv,
            contract_iv=contract_iv,
            distance_to_strike_pct=distance_to_strike_pct,
            distance_to_stop_pct=distance_to_stop_pct,
            out_of_the_money_probability=out_of_the_money_probability,
            expected_profit=expected_profit,
            is_ml_derived=is_ml_derived,
        )

        sell_option_result = await self.try_to_sell(put_option, quantity, position_initial_state)
        if sell_option_result.success:
            return sell_option_result

        logger.info('P', f"Failed to sell {quantity} options of {get_option_name(put_option)}")

        if quantity == 2:
            if sell_option_result.no_option_above_minimal_sell_price:
                logger.info("Skipping the testing of selling 1 option since the estimated sell price is below the "
                            "minimal sell price")
            else:
                logger.info(f"Testing sell 1 option of {get_option_name(put_option)}")
                sell_option_result = await self.try_to_sell(put_option, 1, position_initial_state)
                if sell_option_result.success:
                    return sell_option_result
                logger.info('P', f"Failed to sell 1 option of {get_option_name(put_option)}")

        await self.handle_put_sell_failure(put_option, sell_option_result, put_options, open_trades)
        if sell_option_result.no_option_above_minimal_sell_price:
            self.max_loss_calculator.notify_below_minimal_price_level('P')

        return sell_option_result

    async def find_put_candidate(self, put_options, target_delta):
        """Returns (put_option, is_ml_derived): is_ml_derived is True when the option came
        from the max expected-profit path, which is taken while a put ML slot is free."""
        from .positions_manager import PositionsManager  # local import: positions_manager imports this module

        strike_finder = StrikeFinder()
        available_ml_slots_count = PositionsManager().get_available_ml_slots_count('P')
        if available_ml_slots_count > 0:
            logger.info(f"Found available ML slots for {available_ml_slots_count} put options")
            put_option = await strike_finder.get_max_expected_profit_option(put_options, 'P')
            if put_option:
                logger.info(f"Max expected-profit put option found: {get_option_name(put_option)}")
                return put_option, True, available_ml_slots_count
            logger.warning("No max expected-profit put option found, falling back to the low-delta put option")

        logger.info("Searching for a suitable low-delta put option")
        put_option = await strike_finder.get_low_delta_put_option(put_options, target_delta)
        if not put_option:
            logger.error("Put option candidate for selling could not be found")
            self.add_candidate_progress_entry('P', f"Put option candidate for selling could not be found")
        return put_option, False, np.inf

    async def calculate_max_allowed_put_options(self, put_option):
        logger.info(f"Testing sell capacity for {get_option_name(put_option)}")
        max_options = await self.net_worth_calculator.calculate_max_options_for_market_drop(put_option)
        if not max_options:
            self.report_candidate_log_entry('P', f"Failed to sell {get_option_name(put_option)} due to projected exposure fee")
        return max_options

    async def handle_put_sell_failure(self, put_option, sell_option_result, put_options, open_trades):
        if sell_option_result.required_initial_margin and not is_switched_to_overnight_trading():
            result = await self.try_to_reduce_initial_margin_for_put_options(put_option,
                                                                             sell_option_result.required_initial_margin,
                                                                             sell_option_result.initial_margin_after,
                                                                             put_options)
            position_options = self.trading_bot.get_short_options()
            number_of_position_calls = sum(
                [-position.position for position in position_options if position.contract.right == 'C'])
            number_of_position_puts = sum(
                [-position.position for position in position_options if position.contract.right == 'P'])
            if result == FAILED and number_of_position_puts * 2 < number_of_position_calls:
                logger.info(
                    f"Margin lock detected, only {number_of_position_puts} put options versus {number_of_position_calls} call options")
                position_calls = [position.contract for position in position_options if
                                  position.contract.right == 'C']
                candidate = max(position_calls, key=lambda option: option.strike)
                is_margin_lock_trade_already_open = any(
                    trade.contract.right == 'C' and trade.contract.strike == candidate.strike and trade.order.action.upper() == 'BUY' and trade.order.lmtPrice > 0.05
                    for trade in open_trades)
                if is_margin_lock_trade_already_open:
                    logger.info(f"Margin lock buy trade for {get_option_name(candidate)} is already open")
                elif not self.should_resolve_margin_locks:
                    logger.info("Margin lock resolution is disabled by configuration")
                else:
                    missing_sum = sell_option_result.required_initial_margin - sell_option_result.initial_margin_after
                    puts_fraction = number_of_position_puts / (number_of_position_puts + number_of_position_calls)
                    await self.try_to_resolve_margin_lock(candidate, missing_sum, puts_fraction)
                    return

        self.try_to_publish_available_cheap_option('P')

    async def cancel_all_buy_trades(self, open_buy_trades, option):
        open_buy_trades_for_option = find_all_buy_trades(option, open_buy_trades)
        if not open_buy_trades_for_option:
            return

        for open_buy_trade in open_buy_trades_for_option:
            logger.info(f"Cancelling the buy order for {get_option_name(option)}")
            self.trading_bot.cancel_trade(open_buy_trade)

        # Wait for all trades to reach a final status
        for _ in range(50):
            if all(trade.isDone() for trade in open_buy_trades_for_option):
                break
            await asyncio.sleep(0.1)

    async def try_to_reduce_initial_margin_for_call_options(self, call_option_to_be_sold, required_initial_margin,
                                                            initial_margin_after_sell, call_options):
        last_option_price = self.price_levels_manager.get_last_option_price('C')
        if last_option_price < MINIMAL_SELL_PRICE_FOR_GENERAL_MARGIN_REDUCTION:
            logger.info(
                f"Will not try to reduce initial margin for call options since the price level of call options is {last_option_price} while the minimal sell price to close is {MINIMAL_SELL_PRICE_FOR_GENERAL_MARGIN_REDUCTION}")
            return FAILED

        positions = self.trading_bot.get_short_options()
        strike_finder = StrikeFinder()
        min_strike = min(position.contract.strike for position in positions)
        available_cheap_call_option = await strike_finder.get_available_cheap_call_option(call_options, min_strike)
        initial_margin_change = await self.trading_bot.get_initial_margin_change(available_cheap_call_option, 1)
        logger.info(
            f"try_to_reduce_initial_margin_for_call_options, required initial margin: {required_initial_margin}, initial margin after sell: {initial_margin_after_sell},"
            f"initial margin change due to buy: {initial_margin_change}, option to be sold: {get_option_name(call_option_to_be_sold)}, option to buy: {get_option_name(available_cheap_call_option)}")

        missing_sum = required_initial_margin - initial_margin_after_sell
        if initial_margin_change == 0:
            logger.info(
                f"Initial margin change for buying {get_option_name(available_cheap_call_option)} is 0, will not buy it. Margin lock suspected")
            self.call_margin_reduction = {
                'option': get_option_name(available_cheap_call_option),
                'margin_deficiency': round(abs(missing_sum))
            }
            self.last_call_margin_reduction_record_time = time.time()
            return FAILED

        required_number_of_units = math.ceil(missing_sum / initial_margin_change)

        margin_change = round(abs(initial_margin_change))
        required_level = round(self.calculate_required_level(required_number_of_units), 2)
        if margin_change < 100:
            margin_change = 0
        if required_level > 100:
            required_level = 0

        self.call_margin_reduction = {
            'option': get_option_name(available_cheap_call_option),
            'margin_deficiency': round(abs(missing_sum)),
            'margin_change': margin_change,
            'required_level': required_level
        }
        self.last_call_margin_reduction_record_time = time.time()

        logger.info(
            f"try_to_reduce_initial_margin_for_call_options, required initial margin: {required_initial_margin}, initial margin after sell: {initial_margin_after_sell:.0f}, "
            f"initial margin change due to buy: {initial_margin_change:.0f}, option to be sold: {get_option_name(call_option_to_be_sold)}, option to buy: {get_option_name(available_cheap_call_option)}, missing sum: {missing_sum:.0f}, required number of units = {required_number_of_units}, last call price: {last_option_price}")

        if required_number_of_units < 0:
            logger.error(f"The required number of units is {required_number_of_units}")
            return FAILED

        if last_option_price * 0.4 > 0.07 * required_number_of_units + 0.02:
            logger.info(
                f"Buying {required_number_of_units} units of {get_option_name(available_cheap_call_option)} would relax the required initial margin")
            trade = self.trading_bot.buy_low_cost(available_cheap_call_option, required_number_of_units)
            comment = f"Margin Reduction of {round(abs(initial_margin_change))}"
            order_id_to_order_data[trade.order.orderId] = OrderData(comment=comment)
            self.can_submit_orders = True
            self.max_loss_calculator.notify_spread_usage('C')
            return SUCCESS

        logger.info(
            f"Will not buy {get_option_name(available_cheap_call_option)} since the potential sell price is too low ({last_option_price})")
        return FAILED

    def calculate_required_level(self, required_number_of_units):
        """Calculates the required level based on the number of units."""
        return math.ceil((0.07 * required_number_of_units + 0.02) / 0.02) * 0.05

    async def try_to_reduce_initial_margin_for_put_options(self, put_option_to_be_sold, required_initial_margin,
                                                           initial_margin_after_sell, put_options):

        last_option_price = self.price_levels_manager.get_last_option_price('P')
        if last_option_price < MINIMAL_SELL_PRICE_FOR_GENERAL_MARGIN_REDUCTION:
            logger.info(
                f"Will not try to reduce initial margin for put options since the price level of put options is {last_option_price} while the minimal sell price to close is {MINIMAL_SELL_PRICE_FOR_GENERAL_MARGIN_REDUCTION}")
            return FAILED

        strike_finder = StrikeFinder()
        positions = self.trading_bot.get_short_options()
        max_strike = max(position.contract.strike for position in positions)
        available_cheap_put_option = await strike_finder.get_available_cheap_put_option(put_options, max_strike)
        initial_margin_change = await self.trading_bot.get_initial_margin_change(available_cheap_put_option, 1)
        missing_sum = required_initial_margin - initial_margin_after_sell
        if initial_margin_change == 0:
            logger.info(
                f"Initial margin change for buying {get_option_name(available_cheap_put_option)} is 0, will not buy it. Margin lock suspected")
            initial_margin_change = await self.trading_bot.get_initial_margin_change(available_cheap_put_option, 2)
            logger.info(
                f"barak: Initial margin change for 2 units is {initial_margin_change}")
            self.put_margin_reduction = {
                'option': get_option_name(available_cheap_put_option),
                'margin_deficiency': round(abs(missing_sum))
            }
            self.last_put_margin_reduction_record_time = time.time()
            return FAILED

        required_number_of_units = math.ceil(missing_sum / initial_margin_change)
        margin_change = round(abs(initial_margin_change))
        required_level = round(self.calculate_required_level(required_number_of_units), 2)
        if margin_change < 100:
            margin_change = 0
        if required_level > 100:
            required_level = 0

        self.put_margin_reduction = {
            'option': get_option_name(available_cheap_put_option),
            'margin_deficiency': round(abs(missing_sum)),
            'margin_change': margin_change,
            'required_level': required_level
        }
        self.last_put_margin_reduction_record_time = time.time()

        #self.add_candidate_progress_entry('P', f"")
        logger.info(
            f"try_to_reduce_initial_margin_for_put_options, required initial margin: {required_initial_margin:.0f}, initial margin after sell: {initial_margin_after_sell:.0f}, "
            f"initial margin change due to buy: {initial_margin_change:.0f}, option to be sold: {get_option_name(put_option_to_be_sold)}, option to buy: {get_option_name(available_cheap_put_option)}, missing sum: {missing_sum:.0f}, required number of units = {required_number_of_units}, last put price: {last_option_price}")

        if required_number_of_units < 0:
            logger.error(f"The required number of units is {required_number_of_units}")
            return FAILED

        if last_option_price * 0.4 > 0.07 * required_number_of_units + 0.02:
            logger.info(
                f"Buying {required_number_of_units} units of {get_option_name(available_cheap_put_option)} would relax the required initial margin")
            trade = self.trading_bot.buy_low_cost(available_cheap_put_option, required_number_of_units)
            comment = f"Margin Reduction of {round(abs(initial_margin_change))}"
            order_id_to_order_data[trade.order.orderId] = OrderData(comment=comment)
            self.can_submit_orders = True
            return SUCCESS

        logger.info(
            f"Will not buy {get_option_name(available_cheap_put_option)} since the potential sell price is too low ({last_option_price})")
        return FAILED

    async def try_to_resolve_margin_lock(self, candidate_option, missing_sum, minority_fraction):
        time_from_last_margin_lock_resolution_attempt = time.time() - self.last_margin_lock_resolution_attempt_time
        if time_from_last_margin_lock_resolution_attempt < 15 * 60:
            time_to_next_margin_lock_resolution_attempt = 15 * 60 - time_from_last_margin_lock_resolution_attempt
            logger.warning(
                f"An attempt to resolve the margin lock has been carried out recently, more time is required for the next attempt ({time_to_next_margin_lock_resolution_attempt} seconds)")
            return

        initial_margin_change = await self.trading_bot.get_initial_margin_change(candidate_option, quantity=1,
                                                                                 limit=0.1)
        initial_margin_change_coefficient = 2 if minority_fraction < 0.25 else 1
        if initial_margin_change_coefficient * abs(initial_margin_change) < abs(missing_sum):
            logger.info(
                f"Initial margin change for buying {get_option_name(candidate_option)} is {initial_margin_change}, "
                f"which is not enough to cover for the missing sum of {missing_sum}, will not buy it as part of margin lock resolution")
            return

        logger.info(f"Initial margin change for buying {get_option_name(candidate_option)} is {initial_margin_change}, "
                    f"which is enough to cover for the missing sum of {missing_sum}, going to buy it as part of margin lock resolution")
        trade = self.trading_bot.buy_low_cost(candidate_option, quantity=1, limit=0.1)
        comment = f"Margin lock resolution"
        order_id_to_order_data[trade.order.orderId] = OrderData(comment=comment)

    def notify_margin_lock_resolution_attempted(self):
        self.last_margin_lock_resolution_attempt_time = time.time()
