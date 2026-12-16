import time
import json
import logging
import math
import os
import shutil
import sys
import aiohttp
import asyncio
import pytz
from dataclasses import asdict
from datetime import datetime
from statistics import mean

from utilities.ib_utils import order_id_to_order_data, OrderData, interpolate_es_price, get_es_option_name, calculate_distance_to_stop
from utilities.utils import *

from .account_data import AccountData
from .market_data_fetcher import MarketDataFetcher
from .max_loss_calculator import MaxLossCalculator
from .target_delta_calculator import TargetDeltaCalculator
from .limit_adjuster import LimitAdjuster
from .trading_bot import TradingBot
from .opportunity_explorer import OpportunityExplorer
from .price_levels_manager import PriceLevelsManager
from .subscription_manager import SubscriptionManager
from .positions_manager import PositionsManager
from .option_sampler import OptionSampler


TEMP_PATH = 'shared/state_temp.json'
SUPERVISOR_TEMP_PATH = 'shared/supervisor_state_temp.json'
API_URL = "https://option-trader.onrender.com/api"
UPDATE_SUPERVISOR_STATE_URL = API_URL + "/update-supervisor-state"

BACKUP_DIR = 'cache/backup'
BACKUP_INTERVAL_SECONDS = 3 * 60 * 60
BACKUP_FILES_TO_KEEP = 10

logger = logging.getLogger(__name__)

class StateUpdater:
    _instance = None

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super(StateUpdater, cls).__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if not self._initialized:
            self.account_data = AccountData()
            self.market_data_fetcher = MarketDataFetcher()
            self.trading_bot = TradingBot()
            self.limit_adjuster = LimitAdjuster()
            self.subscription_manager = SubscriptionManager()
            self.target_delta_calculator = TargetDeltaCalculator()
            self.max_loss_calculator = MaxLossCalculator()
            self.last_backup_time = 0.0

            self._initialized = True


    async def run(self):
        """Background task to periodically update the system state."""
        logger.info("StateUpdater: Starting background state update loop...")
        while True:
            try:
                from .option_safeguard import OptionSafeguard
                safeguard = OptionSafeguard()
                if time.time() - safeguard.last_run_end_time > SAFEGUARD_MAX_CADENCE:
                    await asyncio.sleep(0)
                    continue

                if self.trading_bot.ib.isConnected():
                    is_open = is_market_open()
                    state = {
                        'market_state': 'Open' if is_open else 'Closed',
                        'status': 'Active' if is_open else 'Closed'
                    }
                    await self.update_state(state)
            except Exception:
                logger.exception("Error in StateUpdater loop:")

            await asyncio.sleep(5)

    async def _post_data(self, url, data):
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json=data, timeout=15) as response:
                response.raise_for_status()

    def store_state_locally(self, state):
        os.makedirs(os.path.dirname(TEMP_PATH), exist_ok=True)
        with open(TEMP_PATH, 'w') as file:
            json.dump(state, file, indent=4)
        os.replace(TEMP_PATH, SHARED_JSON_PATH)
        if state.get('spx_premium'):
            with open(CACHED_JSON_PATH, 'w') as file:
                json.dump(state, file, indent=4)
            self._backup_cached_state_if_due()

    def _backup_cached_state_if_due(self):
        now = time.time()
        if now - self.last_backup_time < BACKUP_INTERVAL_SECONDS:
            return
        self.last_backup_time = now
        try:
            os.makedirs(BACKUP_DIR, exist_ok=True)
            backup_path = os.path.join(BACKUP_DIR, f"state_{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}.json")
            shutil.copyfile(CACHED_JSON_PATH, backup_path)
            logger.info(f"Backed up cached state to {backup_path}")
            self._prune_old_backups()
        except Exception as e:
            logger.warning(f"Could not back up cached state: {e}")

    def _prune_old_backups(self):
        backups = sorted(f for f in os.listdir(BACKUP_DIR) if f.startswith('state_') and f.endswith('.json'))
        for stale in backups[:-BACKUP_FILES_TO_KEEP]:
            os.remove(os.path.join(BACKUP_DIR, stale))

    def _read_cached_after_hours_profit(self):
        try:
            with open(CACHED_JSON_PATH, 'r') as file:
                cached_state = json.load(file)
            return cached_state.get('after_hours_profit', 0)
        except Exception as e:
            logger.warning(f"Could not read cached after_hours_profit: {e}")
            return 0

    def store_supervisor_state_locally(self, supervisor_state):
        os.makedirs(os.path.dirname(SUPERVISOR_TEMP_PATH), exist_ok=True)
        with open(SUPERVISOR_TEMP_PATH, 'w') as file:
            json.dump(supervisor_state, file, indent=4)
        os.replace(SUPERVISOR_TEMP_PATH, SUPERVISOR_JSON_PATH)

    async def update_state(self, base_state):
        """Orchestrates the asynchronous collection and reporting of bot state."""
        state = base_state.copy()
        premium = self.market_data_fetcher.calculate_spx_es_difference()
        if not premium:
            logger.error("Cannot update state since the SPX premium is 0")
            return

        state['spx_premium'] = round(premium, 2)

        # 1. Gather account metrics
        _, cash = self.account_data.get_cash_balance_value()
        state['cash'] = round(cash)
        excess_liq = self.account_data.get_cached_excess_liquidity()
        state['excess_liquidity'] = '' if excess_liq == sys.float_info.max else round(excess_liq)
        state['cushion'] = round(self.account_data.get_cached_cushion(), 2)
        
        # Set last_updated in Israel time
        israel_tz = pytz.timezone('Asia/Jerusalem')
        state['last_updated'] = datetime.now(israel_tz).strftime("%d/%m/%y %H:%M")

        # 2. Gather logic metrics

        call_target_delta = self.target_delta_calculator.get_cached_target_delta('C')
        put_target_delta = self.target_delta_calculator.get_cached_target_delta('P')
        
        state['call_target_delta'] = round(call_target_delta, 4)
        state['put_target_delta'] = round(put_target_delta, 4)
        state['call_target_delta_increase'] = round(self.target_delta_calculator.last_target_delta_increase['C'], 4)
        state['put_target_delta_increase'] = round(self.target_delta_calculator.last_target_delta_increase['P'], 4)
        
        state['call_risk_fraction'] = round(self.max_loss_calculator.risk_fraction['C'], 2)
        state['put_risk_fraction'] = round(self.max_loss_calculator.risk_fraction['P'], 2)
        state['call_implied_volatility'] = round(self.market_data_fetcher.get_cached_spx_implied_volatility('C'), 2)
        state['put_implied_volatility'] = round(self.market_data_fetcher.get_cached_spx_implied_volatility('P'), 2)

        # 3. Gather positions and trades
        positions = self.trading_bot.get_short_options()
        open_trades = self.trading_bot.get_open_trades()

        if positions:
            await self.limit_adjuster.fetch_price_increments(positions[0].contract)

        state_positions = []
        position_initial_states = []
        contract_id_to_delta = {}
        subscription_manager = SubscriptionManager()
        position_initial_state_map = PositionsManager().position_initial_state_map
        contract_id_to_position_data = PositionsManager().contract_id_to_position_data
        is_reg_hours = is_regular_hours()
        indices_difference = self.market_data_fetcher.calculate_spx_es_difference()
        spot_price = self.market_data_fetcher.get_spx_price() if is_reg_hours else self.market_data_fetcher.get_es_price() + indices_difference
        r = self.market_data_fetcher.get_cached_risk_free_rate()

        stop_loss = ''
        distance_to_stop = 0
        for position in positions:
            option = position.contract
            delta = self.market_data_fetcher.get_delta(option)
            market_price = round(self.market_data_fetcher.get_market_price(option), 2)

            stop_loss_per_option = self.max_loss_calculator.calculate_max_loss(option.right)
            if not math.isnan(stop_loss_per_option):
                raw_stop_loss = position.avgCost / 100 + stop_loss_per_option
                stop_loss = self.limit_adjuster.adjust_limit_to_market_rules(raw_stop_loss)
            
                ticker = self.market_data_fetcher.get_ticker(option)
                distance_to_stop = calculate_distance_to_stop(option, ticker, stop_loss, spot_price, r) if ticker else math.nan
                distance_to_stop_roundness = 1 if distance_to_stop < 100 else 0
                distance_to_stop = round(distance_to_stop, distance_to_stop_roundness)

            position_date = await self.extract_date_string(option)
            position_data = contract_id_to_position_data.get(option.conId)
            pos_data = {
                'right': option.right, 'strike': option.strike, 'quantity': position.position,
                'date': position_date,
                'delta': delta, 'market_price': str(market_price) if not math.isnan(market_price) else '',
                'stop_loss': stop_loss,
                'distance_to_stop': distance_to_stop if distance_to_stop and not math.isnan(distance_to_stop) else '',
                'ml_derived_count': position_data.ml_derived_count if position_data else 0,
            }

            es_options = subscription_manager.spx_to_es_map.get(option.conId)
            if es_options and len(es_options) == 2:
                lower_es, upper_es = es_options
                equivalent_es_strike = option.strike - indices_difference
                if equivalent_es_strike < lower_es.strike or equivalent_es_strike > upper_es.strike:
                    self.subscription_manager.invalidate_key(option)
                    logger.error(
                        f"The equivalent ES strike price of {get_option_name(option)} is {equivalent_es_strike:.2f}, "
                        f"but the current matching ES options are {get_es_option_name(lower_es)} and {get_es_option_name(upper_es)}, "
                        f"going to set new matching ES options")
                else:
                    lower_ticker = self.market_data_fetcher.get_ticker(lower_es)
                    upper_ticker = self.market_data_fetcher.get_ticker(upper_es)
                    if lower_ticker and upper_ticker:
                        lower_price = lower_ticker.marketPrice()
                        upper_price = upper_ticker.marketPrice()
                        if not math.isnan(lower_price) and not math.isnan(upper_price):
                            adjusted_es_ask = interpolate_es_price(option.strike, indices_difference, lower_es, upper_es, lower_price, upper_price)
                            pos_data['es_price'] = str(round(adjusted_es_ask, 2))

            state_positions.append(pos_data)
            contract_id_to_delta[option.conId] = delta
        state['positions'] = sorted(state_positions, key=lambda x: (x['right'], x['date'], x['strike']))

        for td_entries in position_initial_state_map.values():
            for td_entry in td_entries:
                date = datetime.strptime(td_entry.expiry, '%Y%m%d').strftime('%d/%m/%y')
                position_initial_states.append({
                    'right': td_entry.right, 'strike': td_entry.strike, 'date': date,
                    'contract_id': td_entry.contract_id if td_entry and td_entry.contract_id is not None else '',
                    'estimated_sell_price': round(td_entry.estimated_sell_price, 3) if td_entry else '',
                    'target_delta': round(td_entry.target_delta, 3) if td_entry else '',
                    'bid_delta': round(td_entry.bid_delta, 3) if td_entry and td_entry.bid_delta is not None else '',
                    'ask_delta': round(td_entry.ask_delta, 3) if td_entry and td_entry.ask_delta is not None else '',
                    'last_delta': round(td_entry.last_delta, 3) if td_entry and td_entry.last_delta is not None else '',
                    'model_delta': round(td_entry.model_delta, 3) if td_entry and td_entry.model_delta is not None else '',
                    'gamma': round(td_entry.gamma, 4) if td_entry and td_entry.gamma is not None else '',
                    'vega': round(td_entry.vega, 4) if td_entry and td_entry.vega is not None else '',
                    'theta': round(td_entry.theta, 4) if td_entry and td_entry.theta is not None else '',
                    'minutes_to_expiration': td_entry.minutes_to_expiration if td_entry and td_entry.minutes_to_expiration is not None else '',
                    'distance_to_strike_pct': round(td_entry.distance_to_strike_pct,
                                                    2) if td_entry and td_entry.distance_to_strike_pct is not None else '',
                    'distance_to_stop_pct': round(td_entry.distance_to_stop_pct,
                                                  2) if td_entry and td_entry.distance_to_stop_pct is not None else '',
                    'atm_iv': round(td_entry.atm_iv, 3) if td_entry and td_entry.atm_iv is not None else '',
                    'contract_iv': round(td_entry.contract_iv, 3) if td_entry and td_entry.contract_iv is not None else '',
                    'stop_loss': round(td_entry.stop_loss, 3) if td_entry and td_entry.stop_loss is not None else '',
                    'out_of_the_money_probability': round(td_entry.out_of_the_money_probability,
                                                          3) if td_entry and td_entry.out_of_the_money_probability is not None else '',
                    'expected_profit': round(td_entry.expected_profit,
                                             3) if td_entry and td_entry.expected_profit is not None else '',
                    'max_ask': round(td_entry.max_ask, 3) if td_entry and td_entry.max_ask is not None else '',
                    'is_max_ask_scan_required': td_entry.is_max_ask_scan_required if td_entry else False,
                    'is_ml_derived': td_entry.is_ml_derived if td_entry else False,
                })
        state['position_initial_states'] = sorted(position_initial_states, key=lambda x: (x['right'], x['date'], x['strike']))
        # Only the data of positions that are still held; entries of closed/expired positions are dropped.
        state['position_data'] = [asdict(contract_id_to_position_data[position.contract.conId])
                                  for position in positions
                                  if position.contract.conId in contract_id_to_position_data]
        # Only the metadata of orders that are still open; entries of finished orders are dropped.
        req_id_to_order_metadata = self.trading_bot.req_id_to_order_metadata
        state['order_metadata'] = {
            str(trade.order.orderId): asdict(req_id_to_order_metadata[trade.order.orderId])
            for trade in open_trades
            if req_id_to_order_metadata.get(trade.order.orderId) is not None
        }

        # 3b. Gather randomly collected samples from OptionSampler
        random_states = []
        for sample in OptionSampler().collected_samples:
            sample_date = datetime.strptime(sample.expiry, '%Y%m%d').strftime('%d/%m/%y')
            random_states.append({
                'right': sample.right, 'strike': sample.strike,
                'date': sample_date,
                'contract_id': sample.contract_id if sample.contract_id is not None else '',
                'estimated_sell_price': round(sample.estimated_sell_price, 3),
                'target_delta': round(sample.target_delta, 3),
                'bid_delta': round(sample.bid_delta, 3) if sample.bid_delta is not None else '',
                'ask_delta': round(sample.ask_delta, 3) if sample.ask_delta is not None else '',
                'last_delta': round(sample.last_delta, 3) if sample.last_delta is not None else '',
                'model_delta': round(sample.model_delta, 3) if sample.model_delta is not None else '',
                'gamma': round(sample.gamma, 4) if sample.gamma is not None else '',
                'vega': round(sample.vega, 4) if sample.vega is not None else '',
                'theta': round(sample.theta, 4) if sample.theta is not None else '',
                'minutes_to_expiration': sample.minutes_to_expiration if sample.minutes_to_expiration is not None else '',
                'distance_to_strike_pct': round(sample.distance_to_strike_pct, 2) if sample.distance_to_strike_pct is not None else '',
                'distance_to_stop_pct': round(sample.distance_to_stop_pct, 2) if sample.distance_to_stop_pct is not None and not math.isnan(sample.distance_to_stop_pct) else '',
                'atm_iv': round(sample.atm_iv, 3) if sample.atm_iv is not None else '',
                'contract_iv': round(sample.contract_iv, 3) if sample.contract_iv is not None else '',
                'stop_loss': round(sample.stop_loss, 3) if sample.stop_loss is not None else '',
                'out_of_the_money_probability': round(sample.out_of_the_money_probability, 3) if sample.out_of_the_money_probability is not None else '',
                'expected_profit': round(sample.expected_profit, 3) if sample.expected_profit is not None else '',
                'max_ask': round(sample.max_ask, 3) if sample.max_ask is not None else '',
            })
        state['random_states'] = sorted(random_states, key=lambda x: (x['right'], x['date'], x['strike']))

        # 4. Process open trades
        state_trades = []
        is_open = is_market_open()
        for t in open_trades:
            if t.orderStatus.status == 'PendingCancel' and not is_open:
                continue
            option = t.contract
            delta = self.market_data_fetcher.get_delta(option) or contract_id_to_delta.get(option.conId, '')
            limit = t.order.lmtPrice if t.order.orderType == 'LMT' else (t.order.auxPrice if t.order.orderType == 'STP LMT' else '')

            state_trades.append({
                'action': t.order.action, 'right': option.right, 'strike': option.strike,
                'quantity': t.remaining(), 'date': datetime.strptime(option.lastTradeDateOrContractMonth, "%Y%m%d").strftime("%d/%m/%y"),
                'delta': delta, 'order_type': t.order.orderType, 'limit': limit
            })
        state['trades'] = sorted(state_trades, key=lambda x: (x['order_type'], x['action'], x['right'], x['date'], x['strike']))

        # 5. Process fills
        fills = self.trading_bot.ib.fills()
        state_fills = []
        daily_profit = 0
        # has_fill_not_from_today = False
        has_expired_fill = False
        for f in fills:
            if f.contract.secType != 'OPT': continue
            comment = 'Liquidation' if f.execution.liquidation == 1 else order_id_to_order_data.get(f.execution.orderId, OrderData()).comment
            state_fills.append({
                'action': f.execution.side, 'right': f.contract.right, 'strike': f.contract.strike,
                'quantity': f.execution.shares, 'price': f.execution.price,
                'time': f.time.timestamp(), 'comment': comment
            })
            # if f.time.astimezone(new_york_timezone).date() != today_date and REGULAR_HOURS_END_TIME < f.time.astimezone(new_york_timezone).time() < AFTER_HOURS_END_TIME:
            #     has_fill_not_from_today = True
            expiry_date = datetime.strptime(f.contract.lastTradeDateOrContractMonth, '%Y%m%d').date()
            expiry_datetime = new_york_timezone.localize(datetime.combine(expiry_date, REGULAR_HOURS_END_TIME))
            if datetime.now(new_york_timezone) < expiry_datetime:
                sign = 1 if f.execution.side == 'SLD' else -1
                daily_profit += sign * f.execution.price * f.execution.shares * 100
            elif f.execution.price > 0:
                has_expired_fill = True

        state['fills'] = sorted(state_fills, key=lambda x: x['time'], reverse=True)

        state['daily_profit'] = round(daily_profit)
        if is_after_hours():
            state['after_hours_profit'] = round(daily_profit)
        else:
            state['after_hours_profit'] = self._read_cached_after_hours_profit()
            if not has_expired_fill:
                state['daily_profit'] += state['after_hours_profit']

        opportunity_explorer = OpportunityExplorer()
        price_levels_manager = PriceLevelsManager()
        for right, key in (('P', 'last_put_option_price'), ('C', 'last_call_option_price')):
            price = round(price_levels_manager.get_last_option_price(right), 2)
            state[key] = f"{price} (ML)" if price_levels_manager.is_price_level_ml_derived(right) else price
        state['call_margin_reduction'] = opportunity_explorer.call_margin_reduction
        state['put_margin_reduction'] = opportunity_explorer.put_margin_reduction
        # Two lists, calls first and puts second, monitoring the progress of the candidate options for selling.
        state['candidate_progress'] = [list(opportunity_explorer.candidate_progress[right]) for right in ('C', 'P')]
        
        is_reg_hours = is_regular_hours()
        if is_reg_hours:
            index_price = self.market_data_fetcher.get_spx_price()
            state['index_label'] = 'S&P 500'
        else:
            index_price = self.market_data_fetcher.get_es_price() + premium
            state['index_label'] = 'Adjusted ES'

        state['spx_price'] = round(index_price, 2) if not math.isnan(index_price) else None


        # 6. Finalize
        self.store_state_locally(state)
        return

    async def extract_date_string(self, option) -> str:
        position_date = datetime.strptime(option.lastTradeDateOrContractMonth, "%Y%m%d").strftime("%d/%m/%y")
        return position_date


async def post_current_state(state):
    """Standalone async helper for simple state reporting."""
    updater = StateUpdater()
    updater.store_state_locally(state)

async def update_supervisor_state_async(supervisor_state):
    """Standalone async function for the supervisor."""
    supervisor_state['time'] = int(time.time())
    updater = StateUpdater()
    updater.store_supervisor_state_locally(supervisor_state)
    try:
        await updater._post_data(UPDATE_SUPERVISOR_STATE_URL, supervisor_state)
    except Exception as e:
        logger.error(f"Failed to post supervisor state to Render: {e}")
