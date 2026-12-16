import asyncio
from ib_insync import OrderStatus
import csv
import json
import os
from datetime import datetime
from types import SimpleNamespace
from dataclasses import dataclass, fields

from utilities.utils import is_trade_cancelled, write_heartbeat, get_option_name, is_final_hours, CACHED_JSON_PATH, \
    is_night_break, OPTION_TRADER_CONFIG_PATH
from utilities.ib_utils import *
from .market_data_fetcher import MarketDataFetcher

from .max_loss_calculator import MaxLossCalculator
from .opportunity_explorer import OpportunityExplorer
from .predictor import Predictor
from .price_levels_manager import PriceLevelsManager
from .trading_bot import TradingBot


logger = logging.getLogger(__name__)

MINIMAL_SELL_PRICE_TO_CLOSE_POSITION = MINIMAL_SELL_PRICE + 0.05
DEFAULT_ML_SLOT_COUNT = 0
RIGHT_CONFIG_PREFIXES = {'C': 'call', 'P': 'put'}


@dataclass
class PositionData:
    contract_id: int
    ml_derived_count: int = 0


class PositionsManager:
    _instance = None

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super(PositionsManager, cls).__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        self.counter = 1
        if not self._initialized:
            # Accessing the TradingBot singleton internally
            self.trading_bot = TradingBot()
            self.market_data_fetcher = MarketDataFetcher()
            self.max_loss_calculator = MaxLossCalculator()
            self.predictor = Predictor()
            self.done_contract_ids = set()
            self.contract_id_to_position_data = {}
            self.position_initial_state_map = {}
            self._dumped_during_night_break = False
            self.ml_slot_count = {'C': DEFAULT_ML_SLOT_COUNT, 'P': DEFAULT_ML_SLOT_COUNT}
            self._load_cached_position_initial_states()
            self._load_cached_position_data()
            self._load_cached_order_metadata()
            logger.info("PositionsManager singleton initialized.")
            self._initialized = True


    def load_config(self):
        """Reads {put,call}_ml_slot_count from OPTION_TRADER_CONFIG_PATH."""
        try:
            if os.path.exists(OPTION_TRADER_CONFIG_PATH):
                with open(OPTION_TRADER_CONFIG_PATH, "r") as f:
                    config = json.load(f)

                for right, prefix in RIGHT_CONFIG_PREFIXES.items():
                    new_ml_slot_count = config.get(f"{prefix}_ml_slot_count", DEFAULT_ML_SLOT_COUNT)
                    if new_ml_slot_count != self.ml_slot_count[right]:
                        logger.info(f"PositionsManager: {prefix}_ml_slot_count changed from {self.ml_slot_count[right]} to {new_ml_slot_count}")
                        self.ml_slot_count[right] = new_ml_slot_count
        except Exception as e:
            logger.error(f"PositionsManager: Error reading config: {e}")


    def get_available_ml_slots_count(self, right):
        """How many more ML-derived contracts of this right may be sold: the configured
        {put,call}_ml_slot_count minus the quantities of the ML-derived position initial
        states already held, never below 0."""
        self.load_config()
        positions = self.trading_bot.get_short_options()
        ml_derived_positions = [position for position in positions
                               if position.contract.right == right
                               and position.contract.conId in self.contract_id_to_position_data]

        number_of_ml_derived_positions = 0
        for ml_derived_position in ml_derived_positions:
            option = ml_derived_position.contract
            contract_id = ml_derived_position.contract.conId
            ml_derived_count = self.contract_id_to_position_data[contract_id].ml_derived_count
            if not hasattr(option, "ticker") or option.ticker is None:
                number_of_ml_derived_positions += ml_derived_count
                continue

            bid = option.ticker.bid
            ask = option.ticker.ask
            if self.can_buy_options() and bid <= 0.05 and ask <= 0.2:
                continue

            number_of_ml_derived_positions += ml_derived_count

        trades = self.trading_bot.get_open_trades()
        req_id_to_order_metadata = self.trading_bot.req_id_to_order_metadata
        ml_derived_trades = sum(trade.remaining() for trade in trades
                                if trade.contract.right == right
                                and trade.order.orderId in req_id_to_order_metadata
                                and req_id_to_order_metadata[trade.order.orderId] is not None
                                and req_id_to_order_metadata[trade.order.orderId].is_ml_derived)
        ml_derived_taken_slots = number_of_ml_derived_positions + ml_derived_trades
        logger.info(f"Found {number_of_ml_derived_positions} ml derived positions and {ml_derived_trades} trades (right: {right})")
        return max(self.ml_slot_count[right] - ml_derived_taken_slots, 0)


    def _load_cached_position_initial_states(self):
        def as_float(value):
            return float(value) if value not in (None, '') else None

        try:
            with open(CACHED_JSON_PATH, 'r') as f:
                state = json.load(f)
            for pos in state.get('position_initial_states', []):
                logger.info(f"Loading position initial state: {pos}")
                date = pos.get('date')
                strike = pos.get('strike')
                right = pos.get('right')
                con_id = pos.get('contract_id')
                if not con_id:
                    con_id = self.counter
                    self.counter += 1
                if not date or strike is None or not right or not con_id:
                    continue

                logger.info(f"Loading position initial state for {right} {strike} {date} from cache")
                expiry = datetime.strptime(date, "%d/%m/%y").strftime("%Y%m%d")
                key = int(con_id)

                is_executed = pos.get('is_executed')
                strike = float(strike)
                target_delta = as_float(pos.get('target_delta')) or 0.0
                estimated_sell_price = as_float(pos.get('estimated_sell_price')) or 0.0
                stop_loss = as_float(pos.get('stop_loss'))
                bid_delta = as_float(pos.get('bid_delta'))
                ask_delta = as_float(pos.get('ask_delta'))
                max_ask = as_float(pos.get('max_ask'))
                is_max_ask_scan_required = pos.get('is_max_ask_scan_required')
                is_ml_derived = pos.get('is_ml_derived', False)
                last_delta = as_float(pos.get('last_delta'))
                model_delta = as_float(pos.get('model_delta'))
                gamma = as_float(pos.get('gamma'))
                vega = as_float(pos.get('vega'))
                theta = as_float(pos.get('theta'))
                minutes_to_expiration_raw = pos.get('minutes_to_expiration')
                minutes_to_expiration = int(minutes_to_expiration_raw) if minutes_to_expiration_raw not in (None, '') else None
                distance_to_strike_pct = as_float(pos.get('distance_to_strike_pct'))
                distance_to_stop_pct = as_float(pos.get('distance_to_stop_pct'))
                atm_iv = as_float(pos.get('atm_iv'))
                contract_iv = as_float(pos.get('contract_iv'))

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

                self.position_initial_state_map.setdefault(key, []).append(PositionInitialState(
                    is_executed=int(is_executed) if is_executed not in (None, '') else 1,
                    strike=strike, right=right, expiry=expiry,
                    target_delta=target_delta,
                    contract_id=key,
                    estimated_sell_price=estimated_sell_price,
                    stop_loss=stop_loss,
                    bid_delta=bid_delta,
                    ask_delta=ask_delta,
                    max_ask=max_ask,
                    is_max_ask_scan_required=bool(is_max_ask_scan_required),
                    is_ml_derived=bool(is_ml_derived),
                    last_delta=last_delta,
                    model_delta=model_delta,
                    gamma=gamma,
                    vega=vega,
                    theta=theta,
                    minutes_to_expiration=minutes_to_expiration,
                    distance_to_strike_pct=distance_to_strike_pct,
                    distance_to_stop_pct=distance_to_stop_pct,
                    atm_iv=atm_iv,
                    contract_iv=contract_iv,
                    out_of_the_money_probability=out_of_the_money_probability,
                    expected_profit=expected_profit,
                ))
            logger.info(f"Loaded {len(self.position_initial_state_map)} position initial state entries from cache")
        except Exception as e:
            logger.warning(f"Could not load cached position initial states: {e}")

    def _load_cached_position_data(self):
        """Rebuilds contract_id_to_position_data from the 'position_data' list that
        StateUpdater.update_state dumps into CACHED_JSON_PATH."""
        try:
            with open(CACHED_JSON_PATH, 'r') as f:
                state = json.load(f)
            for entry in state.get('position_data', []):
                contract_id = entry.get('contract_id')
                if not contract_id:
                    continue
                contract_id = int(contract_id)
                self.contract_id_to_position_data[contract_id] = PositionData(
                    contract_id=contract_id,
                    ml_derived_count=entry.get('ml_derived_count') or 0,
                )
            logger.info(f"Loaded {len(self.contract_id_to_position_data)} position data entries from cache")
        except Exception as e:
            logger.warning(f"Could not load cached position data: {e}")

    def _load_cached_order_metadata(self):
        """Rebuilds trading_bot.req_id_to_order_metadata from the 'order_metadata' mapping
        (order ID -> PositionInitialState fields) that StateUpdater.update_state dumps into
        CACHED_JSON_PATH. Keys not among PositionInitialState's fields are ignored."""
        try:
            with open(CACHED_JSON_PATH, 'r') as f:
                state = json.load(f)
            field_names = {field.name for field in fields(PositionInitialState)}
            loaded = 0
            for order_id, metadata in state.get('order_metadata', {}).items():
                try:
                    position_initial_state = PositionInitialState(
                        **{key: value for key, value in metadata.items() if key in field_names})
                except TypeError as e:
                    logger.warning(f"Skipping cached order metadata of order ID {order_id}: {e}")
                    continue
                self.trading_bot.req_id_to_order_metadata[int(order_id)] = position_initial_state
                loaded += 1
            logger.info(f"Loaded {loaded} order metadata entries from cache")
        except Exception as e:
            logger.warning(f"Could not load cached order metadata: {e}")

    def find_low_limit_buy_trade(self, option, open_buy_trades) -> Trade | None:
        for open_buy_trade in open_buy_trades:
            if (option.conId == open_buy_trade.contract.conId and open_buy_trade.order.action.upper() == 'BUY' and
                open_buy_trade.order.orderType == 'LMT' and open_buy_trade.order.lmtPrice == 0.05):
                return open_buy_trade
        return None

    async def manage_current_positions(self):
        logger.info("Checking current positions")
        positions = self.trading_bot.get_short_options()
        open_trades = self.trading_bot.get_open_trades()

        open_buy_trades = [trade for trade in open_trades if trade.order.action.upper() == 'BUY' and
                           not is_trade_cancelled(trade) and trade.order.orderType == 'LMT']

        current_con_ids = {p.contract.conId for p in positions}
        self.done_contract_ids &= current_con_ids

        if not self._dumped_during_night_break and is_after_hours():
            await self.dump_positions_initial_states()
        self._dumped_during_night_break &= not is_after_hours()

        # Calls from the highest strike down, puts from the lowest strike up.
        call_positions = sorted((position for position in positions if position.contract.right == 'C'),
                                key=lambda position: position.contract.strike, reverse=True)
        put_positions = sorted((position for position in positions if position.contract.right == 'P'),
                               key=lambda position: position.contract.strike)
        positions_by_right = {'C': call_positions, 'P': put_positions}

        price_levels_manager = PriceLevelsManager()
        for right in ['C', 'P']:
            is_price_level_ml_derived = price_levels_manager.is_price_level_ml_derived(right)
            current_price_level = price_levels_manager.get_last_option_price(right)
            if current_price_level < MINIMAL_SELL_PRICE_TO_CLOSE_POSITION:
                continue

            for position in positions_by_right[right]:
                write_heartbeat()
                option = position.contract

                limit_buy_trade = self.find_low_limit_buy_trade(option, open_buy_trades)
                if limit_buy_trade:
                    continue

                if not hasattr(option, "ticker") or option.ticker is None:
                    logger.info(f"Option {get_option_name(option)} has no ticker")
                    continue

                bid = option.ticker.bid
                ask = option.ticker.ask
                if not self.can_buy_options() or math.isnan(bid) or bid > 0.05 or math.isnan(ask) or ask > 0.2 or ask < 0:
                    continue

                quantity = abs(position.position)
                slots_limit = self.get_available_ml_slots_count(right)
                if slots_limit > 0 and is_price_level_ml_derived:
                    quantity = min(slots_limit, quantity)
                logger.info(
                    f"Submitting a buy trade for position of {get_option_name(position.contract)}, quantity: {quantity}, bid is {bid}, current price level is {current_price_level}")
                close_position_trade = await self.trading_bot.close_short_option(option, quantity, limit=0.05)
                order_id_to_order_data[close_position_trade.order.orderId] = OrderData(comment="Position buyback", is_ml_order_enabler=True)
                if is_price_level_ml_derived:
                    logger.info(f"Following the availability of ML slots, no need to close more positions in this session, "
                                f"because an attempt to close a position was already made")
                    break

    async def dump_positions_initial_states(self):
        logger.info(f"Dumping position initial states, map size: {len(self.position_initial_state_map)}")
        now_nyc = datetime.now(new_york_timezone)
        for key, entries in list(self.position_initial_state_map.items()):
            expiry_date = datetime.strptime(entries[0].expiry, '%Y%m%d').date()
            expiry_datetime = new_york_timezone.localize(datetime.combine(expiry_date, REGULAR_HOURS_END_TIME))
            if expiry_datetime < now_nyc:
                if entries:
                    logger.info(f"Dumping position initial states for {get_option_name(entries[0])}")
                for entry in entries:
                    if entry.is_max_ask_scan_required:
                        max_ask = await self.market_data_fetcher.find_max_ask(entry)
                        if max_ask > entry.max_ask:
                            entry.max_ask = max_ask
                    self._log_close_event(entry)
                del self.position_initial_state_map[key]
        self._dumped_during_night_break = True

    def can_buy_options(self):
        return not is_final_hours()

    def on_fill(self, trade, fill):
        logger.info(
            f"Trade: {get_option_name(trade.contract)} {trade.order.action}, fill: {fill}, number of fills: {len(trade.fills)}")

        contract_id = trade.contract.conId
        position_data = self.contract_id_to_position_data.get(contract_id, None)
        if not position_data:
            position_data = PositionData(contract_id=contract_id)
        self.contract_id_to_position_data[contract_id] = position_data

        position_initial_state = self.trading_bot.req_id_to_order_metadata.get(trade.order.orderId)
        if trade.order.action.upper() == 'SELL' and position_initial_state and position_initial_state.is_ml_derived:
            position_data.ml_derived_count += fill.execution.shares

        if trade.order.action.upper() == 'BUY':
            position_data.ml_derived_count -= min(fill.execution.shares, position_data.ml_derived_count)

    def notify_ml_derived_option_sell_submitted(self, right):
        """Cancels every open trade of the given right ('C' or 'P') whose OrderData has is_ml_order_enabler set."""
        for open_trade in self.trading_bot.get_open_trades():
            if open_trade.contract.right != right:
                continue
            order_data = order_id_to_order_data.get(open_trade.order.orderId)
            if not order_data or not order_data.is_ml_order_enabler:
                continue
            if open_trade.orderStatus.status == OrderStatus.PendingCancel:
                continue
            logger.info(f"An ML-derived {right} option sell was submitted, cancelling the ML order enabler "
                        f"{open_trade.order.action} of {get_option_name(open_trade.contract)} "
                        f"(order ID {open_trade.order.orderId})")
            self.trading_bot.cancel_trade(open_trade)

    def on_filled(self, trade):
        position_initial_state = self.trading_bot.req_id_to_order_metadata.get(trade.order.orderId)
        order_data = order_id_to_order_data.get(trade.order.orderId, None)
        logger.info(f"Trade filled: {get_option_name(trade.contract)} {trade.order.action}, position initial state: {position_initial_state}")
        if trade.order.action.upper() == 'SELL' and position_initial_state is not None:
            self.add_position_entry(position_initial_state, trade)
        if trade.order.action.upper() == 'BUY':
            self.done_contract_ids.add(trade.contract.conId)
            if trade.order.lmtPrice > 0.1:
                c = trade.contract
                for entry in self.position_initial_state_map.get(c.conId, []):
                    entry.is_max_ask_scan_required = True
        if not position_initial_state:
            logger.error(f"Could not find position initial state entry for order ID {trade.order.orderId}, here is what we have:")
            for order_id, entry in self.trading_bot.req_id_to_order_metadata.items():
                logger.info(f"Order ID {order_id} ==> {entry}")
        if order_data and "Margin" in order_data.comment:
            opportunity_explorer = OpportunityExplorer()
            opportunity_explorer.notify_margin_lock_resolution_attempted()

    def _log_close_event(self, position_initial_state: PositionInitialState):
        csv_path = 'cache/close_events.csv'
        write_header = not os.path.exists(csv_path)
        with open(csv_path, 'a', newline='') as f:
            writer = csv.writer(f)
            if write_header:
                writer.writerow([
                    'datetime', 'is_executed', 'right', 'strike', 'expiration',
                    'estimated_sell_price',
                    'target_delta', 'bid_delta', 'ask_delta', 'last_delta', 'model_delta', 'gamma',
                    'vega', 'theta',
                    'minutes_to_expiration', 'atm_iv', 'contract_iv', 'distance_to_strike_pct',
                    'distance_to_stop_pct', 'max_ask', 'stop_loss',
                ])
            writer.writerow([
                datetime.now().isoformat(), position_initial_state.is_executed,
                position_initial_state.right, position_initial_state.strike,
                position_initial_state.expiry,
                position_initial_state.estimated_sell_price,
                position_initial_state.target_delta, position_initial_state.bid_delta,
                position_initial_state.ask_delta, position_initial_state.last_delta,
                position_initial_state.model_delta, position_initial_state.gamma,
                position_initial_state.vega, position_initial_state.theta,
                position_initial_state.minutes_to_expiration,
                position_initial_state.atm_iv, position_initial_state.contract_iv,
                position_initial_state.distance_to_strike_pct,
                position_initial_state.distance_to_stop_pct,
                position_initial_state.max_ask, position_initial_state.stop_loss,
            ])


    def add_position_entry(self, position_initial_state: PositionInitialState, trade):
        c = trade.contract
        key = c.conId
        self.position_initial_state_map.setdefault(key, []).append(position_initial_state)
