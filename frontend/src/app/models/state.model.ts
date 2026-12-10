export interface Position {
    right: string;
    strike: number;
    quantity: number;
    date: string;
    market_price: string;
    spy_price?: string;
    es_price?: string;
    delta: string;
    ml_derived_count?: number;
    stop_loss: number;
    distance_to_stop?: string;
  }

  export interface PositionInitialState {
    right: string;
    strike: number;
    date: string;
    estimated_sell_price: string;
    stop_loss: string;
    target_delta: string;
    bid_delta: string;
    ask_delta: string;
    last_delta: string;
    model_delta: string;
    gamma: string;
    vega: string;
    theta: string;
    minutes_to_expiration: number | string;
    distance_to_strike_pct: string;
    distance_to_stop_pct: string;
    atm_iv: string;
    contract_iv: string;
    out_of_the_money_probability: string;
    expected_profit: string;
    max_ask: string;
  }

  export interface Trade {
    action: string;
    right: string;
    strike: number;
    quantity: number;
    date: string;
    delta: number;
    order_type: string;
    limit: number;
  }
  
  export interface Fill {
    action: string;
    right: string;
    strike: number;
    quantity: number;
    time: number;
    price: number;
    comment: string;
  }

  export interface MarginReductionDetails {
    option: string;
    margin_deficiency: number;
    margin_change: number;
    required_level: number;
  }

  export interface CandidateProgressLogEntry {
    timestamp: string;
    text: string;
  }

  export interface CandidateProgressEntry {
    title: string;
    timestamp: string;
    log: CandidateProgressLogEntry[];
  }

  export interface State {
    status: string;
    time: number;
    last_updated: string;
    index_label?: string;
    spx_price: number | null;
    excess_liquidity: string;
    cash: number;
    cushion: number;
    call_target_delta: number;
    put_target_delta: number;
    call_target_delta_increase: number;
    put_target_delta_increase: number;
    call_implied_volatility: number;
    put_implied_volatility: number;
    call_risk_fraction: number;
    put_risk_fraction: number;
    start_time: string;
    liquidation_alert_time: number;
    liquidation_time: number;
    margin_lock: string;
    last_put_option_price: number | string;  // "<price> (ML)" when the price level is ML-derived
    last_call_option_price: number | string;
    call_margin_reduction: MarginReductionDetails | null;
    put_margin_reduction: MarginReductionDetails | null;
    put_options_above_minimal_sell_price: boolean;
    call_options_above_minimal_sell_price: boolean;
    positions: Position[];
    position_initial_states: PositionInitialState[];
    random_states: PositionInitialState[];
    trades: Trade[];
    fills: Fill[];
    candidate_progress?: CandidateProgressEntry[][];  // [calls, puts], oldest entry first
    spx_premium: number;
    daily_profit?: number;
  }