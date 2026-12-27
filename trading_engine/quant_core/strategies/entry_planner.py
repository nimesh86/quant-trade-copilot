"""
Unified Entry Planner (Template Method + Symbol Inheritance).
─────────────────────────────────────────────────────────────────────────────
Single Source of Truth for contract selection, option pricing, real-data
gating, position sizing, and target/SL construction across Backtest, Paper,
and Live execution engines.
"""
from abc import ABC
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from typing import Any, Dict, List, Optional, Tuple, Union

logger = logging.getLogger(__name__)


@dataclass
class EntryPlanContext:
    """Normalized inputs passed into any symbol EntryPlanner."""
    spot_price: float
    direction: str
    now: datetime
    capital: float
    available_capital: float
    risk_pct: Optional[float] = None
    sizing_mode: str = "compounding_7pct"
    broker_adapter: Optional[Any] = None
    use_live_bus: bool = False
    require_real_data: bool = False
    enable_smart_strike: bool = False
    allow_basket: bool = False
    bars: Optional[Union[List[Dict[str, Any]], Any]] = None
    expected_spot_move_pts: Optional[float] = None
    expected_sl_spot_pts: Optional[float] = None
    pos_overrides: Optional[Dict[str, Any]] = None


class BaseEntryPlanner(ABC):
    """
    Template Method base class for option contract selection & entry planning.
    Subclasses declare symbol parameters and override only genuine hooks.
    """

    symbol: str = "NIFTY"
    exchange: str = "NSE"
    otm_steps: int = 0
    use_smart_strike_primary: bool = False
    allow_smart_strike_fallback: bool = False
    sizing_style: str = "risk_margin"  # "risk_margin" | "risk_lots"
    min_premium_floor: float = 0.0
    default_fallback_prem: float = 0.0
    default_lot_size: int = 65
    default_max_lots: int = 300
    default_risk_pct: float = 0.07

    def get_strategy_config(self) -> Optional[Dict[str, Any]]:
        """Return symbol strategy config dictionary, if applicable."""
        return None

    def resolve_target_underlying(self, ctx: EntryPlanContext) -> str:
        """Hook to resolve variant underlying (e.g. GOLD vs GOLDM)."""
        return self.symbol

    def resolve_market_structure(
        self, ctx: EntryPlanContext, is_call: bool
    ) -> Tuple[Optional[Dict[str, Any]], Optional[float], Optional[float]]:
        """Hook to compute structural expected target/SL spot moves."""
        return None, ctx.expected_spot_move_pts, ctx.expected_sl_spot_pts

    def resolve_primary_contract(
        self, ctx: EntryPlanContext, target_und: str, is_call: bool
    ) -> Tuple[Dict[str, Any], float, str]:
        """
        Hook to resolve ATM/OTM contract metadata and any chain-level quote.
        Returns (contract_info_dict, chain_est_prem, chain_pricing_source).
        """
        from trading_engine.quant_core.option_pricing import get_canonical_contract_info

        ov = ctx.pos_overrides or {}
        cfg = self.get_strategy_config() or {}
        steps = int(ov.get("otm_steps", cfg.get("otm_steps", self.otm_steps)))
        c_info = get_canonical_contract_info(target_und, ctx.spot_price, ctx.direction, ctx.now, otm_steps=steps)
        return c_info, 0.0, "UNAVAILABLE"

    def resolve_primary_premium(
        self,
        ctx: EntryPlanContext,
        target_und: str,
        contract_info: Dict[str, Any],
        chain_prem: float,
        chain_source: str,
    ) -> Tuple[float, str]:
        """Resolve option premium from chain/live-bus/broker/Black-Scholes."""
        from trading_engine.quant_core.option_pricing import estimate_option_premium

        if chain_prem > 0 and chain_source != "UNAVAILABLE":
            return float(chain_prem), chain_source

        exp_val = contract_info.get("expiry_date")
        exp_arg = exp_val
        if isinstance(exp_val, str):
            try:
                exp_arg = datetime.strptime(exp_val[:10], "%Y-%m-%d")
            except Exception:
                exp_arg = ctx.now

        exact_sym = contract_info.get("canonical_symbol") or contract_info.get("display_symbol")
        return estimate_option_premium(
            underlying=target_und,
            underlying_price=ctx.spot_price,
            strike=int(contract_info["strike"]),
            option_type=contract_info["option_type"],
            current_dt=ctx.now,
            broker_adapter=ctx.broker_adapter,
            exact_symbol=exact_sym,
            exact_expiry=exp_arg,
            use_live_bus=ctx.use_live_bus,
            require_real_data=ctx.require_real_data,
        )

    def build_entry_plan(self, ctx: EntryPlanContext) -> Dict[str, Any]:
        """
        Final Template Method: unified contract selection, gating, sizing,
        and SL/Target construction for all symbols and all 3 engines.
        """
        is_call = ctx.direction.upper() in ("CALL", "CE", "BUY_CE", "BULLISH", "LONG")
        opt_type = "CE" if is_call else "PE"
        target_und = self.resolve_target_underlying(ctx)
        struct, exp_tgt_pts, exp_sl_pts = self.resolve_market_structure(ctx, is_call)

        if self.use_smart_strike_primary and ctx.enable_smart_strike:
            return self._build_smart_strike_primary_plan(
                ctx, target_und, is_call, opt_type, struct, exp_tgt_pts, exp_sl_pts
            )
        return self._build_atm_primary_plan(ctx, target_und, is_call, opt_type)

    def _build_smart_strike_primary_plan(
        self,
        ctx: EntryPlanContext,
        target_und: str,
        is_call: bool,
        opt_type: str,
        struct: Optional[Dict[str, Any]],
        exp_tgt_pts: Optional[float],
        exp_sl_pts: Optional[float],
    ) -> Dict[str, Any]:
        from trading_engine.quant_core.smart_strike_optimizer import SmartStrikeOptimizer
        from trading_engine.quant_core.option_pricing import estimate_option_premium
        from trading_engine.quant_core.strategies.unified_ai_trader import REAL_DATA_PRICING_SOURCES

        lot_size = self.default_lot_size
        opt_res = SmartStrikeOptimizer.optimize_strike_selection(
            underlying=target_und,
            spot_price=ctx.spot_price,
            direction=ctx.direction,
            current_dt=ctx.now,
            available_capital=ctx.available_capital,
            total_capital=ctx.capital,
            sizing_mode=ctx.sizing_mode,
            expected_spot_move_pts=exp_tgt_pts,
            expected_sl_spot_pts=exp_sl_pts,
            broker_adapter=ctx.broker_adapter,
            use_live_bus=ctx.use_live_bus,
            allow_basket=ctx.allow_basket,
        )

        if not opt_res.get("success") or not opt_res.get("selected"):
            return {
                "allowed": False,
                "reason": opt_res.get("reason", f"No affordable option strike found for capital ₹{ctx.available_capital:,.2f}."),
                "required_margin": 0.0,
                "lots": 0,
                "units": 0,
                "est_prem": 0.0,
                "strike": 0,
                "option_type": opt_type,
            }

        winner = opt_res["selected"]
        if bool(opt_res.get("is_basket", False)):
            tgt_px = round(round(((winner["capital_required"] + winner["expected_gross_profit"]) / winner["total_units"]) / 0.05) * 0.05, 2)
            sl_px = round(round(max(0.05, (winner["capital_required"] - (winner["expected_gross_profit"] * 0.5)) / winner["total_units"]) / 0.05) * 0.05, 2)
            return {
                "allowed": True,
                "reason": "OK (Split Basket)",
                "contract_symbol": f"{winner['contract_1']} + {winner['contract_2']}",
                "canonical_symbol": f"{winner['contract_1']} + {winner['contract_2']}",
                "strike": winner["strike_1"],
                "option_type": opt_type,
                "expiry_date": None,
                "lot_size": lot_size,
                "est_prem": round(winner["capital_required"] / winner["total_units"], 2),
                "pricing_source": "SMART_BASKET_MODEL",
                "lots": winner["total_lots"],
                "units": winner["total_units"],
                "required_margin": winner["capital_required"],
                "target_px": tgt_px,
                "sl_px": sl_px,
                "target_opt": tgt_px,
                "sl_opt": sl_px,
                "tier": "SPLIT_BASKET",
                "delta": 0.50,
                "theta": 0.0,
                "is_basket": True,
                "opt_res": opt_res,
                "market_structure": struct,
            }

        all_cands = opt_res.get("candidates", []) or []
        winner_offset = int(winner.get("offset", 0))
        further_otm = sorted(
            [c for c in all_cands if c.get("contract_symbol") != winner.get("contract_symbol") and int(c.get("offset", 0)) > winner_offset],
            key=lambda c: int(c.get("offset", 0)),
        )
        other_cands = sorted(
            [c for c in all_cands if c.get("contract_symbol") != winner.get("contract_symbol") and int(c.get("offset", 0)) < winner_offset],
            key=lambda c: -float(c.get("utility_score", -999.0)),
        )
        ordered_candidates = [winner] + further_otm + other_cands

        chosen = None
        est_prem = 0.0
        pricing_source = "BLACK_SCHOLES_GREEKS"
        last_reject = None

        for idx, cand in enumerate(ordered_candidates):
            if idx > 0 and last_reject and last_reject.get("reason_type") == "capital" and int(cand.get("offset", 0)) < winner_offset:
                continue

            c_strike = cand["strike"]
            c_sym = cand["contract_symbol"]
            c_prem = float(cand["premium"])
            c_src = str(cand.get("pricing_source") or "BLACK_SCHOLES_GREEKS")

            if ctx.broker_adapter and getattr(ctx.broker_adapter, "is_connected", False):
                live_prem, p_source = estimate_option_premium(
                    underlying=target_und,
                    underlying_price=ctx.spot_price,
                    strike=c_strike,
                    option_type=opt_type,
                    current_dt=ctx.now,
                    broker_adapter=ctx.broker_adapter,
                    exact_symbol=c_sym,
                    use_live_bus=ctx.use_live_bus,
                    require_real_data=ctx.require_real_data,
                )
                if live_prem > 0 and p_source != "REAL_DATA_UNAVAILABLE":
                    c_prem = live_prem
                    c_src = p_source

            if ctx.require_real_data and c_src not in REAL_DATA_PRICING_SOURCES:
                last_reject = {
                    "reason_type": "real_data",
                    "reason": f"Real live market quote unavailable from broker feed ({c_src}). Synthetic fallback prohibited in Live Trading.",
                    "est_prem": c_prem,
                    "strike": c_strike,
                    "pricing_source": c_src,
                }
                continue

            c_cost_1_lot = round(c_prem * lot_size, 2)
            if c_cost_1_lot > ctx.available_capital:
                if idx == 0:
                    logger.info(
                        f"🔄 [SMART STRIKE FALLBACK] {c_sym} live quote ₹{c_prem:.2f} "
                        f"(₹{c_cost_1_lot:,.2f}/lot) exceeds ₹{ctx.available_capital:,.2f}. Scanning next OTM strike..."
                    )
                last_reject = {
                    "reason_type": "capital",
                    "reason": f"Real market price ₹{c_prem:.2f} requires ₹{c_cost_1_lot:,.2f} per lot, exceeding available capital ₹{ctx.available_capital:,.2f}.",
                    "est_prem": c_prem,
                    "strike": c_strike,
                    "pricing_source": c_src,
                }
                continue

            chosen = cand
            est_prem = c_prem
            pricing_source = c_src
            if idx > 0:
                logger.info(
                    f"✅ [SMART STRIKE SELECTED] Fallback strike {c_sym} ({cand['tier']}) @ ₹{est_prem:.2f} "
                    f"(₹{c_cost_1_lot:,.2f}/lot <= ₹{ctx.available_capital:,.2f})"
                )
            break

        if chosen is None:
            rej = last_reject or {}
            return {
                "allowed": False,
                "reason": rej.get("reason", f"No affordable option strike found for capital ₹{ctx.available_capital:,.2f}."),
                "required_margin": 0.0,
                "lots": 0,
                "units": 0,
                "est_prem": rej.get("est_prem", 0.0),
                "strike": rej.get("strike", winner["strike"]),
                "option_type": opt_type,
                "pricing_source": rej.get("pricing_source", "UNAVAILABLE"),
            }

        winner = chosen
        contract_sym = winner["contract_symbol"]
        cost_1_lot = round(est_prem * lot_size, 2)
        max_lots = int(ctx.available_capital // cost_1_lot) if cost_1_lot > 0 else 0
        desired_lots = max(1, int(winner.get("lots") or 1))
        lots = max(1, min(desired_lots, max_lots))
        units = lots * lot_size
        required_margin = round(lots * cost_1_lot, 2)

        target_px = round(round((est_prem + winner["target_pts"]) / 0.05) * 0.05, 2)
        sl_px = round(round(max(0.05, est_prem - winner["sl_pts"]) / 0.05) * 0.05, 2)
        spot_tgt_val = round(ctx.spot_price + (exp_tgt_pts or 35.0) if is_call else ctx.spot_price - (exp_tgt_pts or 35.0), 2)
        spot_sl_val = round(ctx.spot_price - (exp_sl_pts or 18.0) if is_call else ctx.spot_price + (exp_sl_pts or 18.0), 2)

        return {
            "allowed": True,
            "reason": f"Smart Strike: {winner['tier']} ({contract_sym}) @ ₹{est_prem:.2f}",
            "symbol": self.symbol,
            "exchange": self.exchange,
            "contract_symbol": contract_sym,
            "canonical_symbol": contract_sym,
            "display_symbol": contract_sym,
            "strike": winner["strike"],
            "option_type": opt_type,
            "expiry_date": None,
            "lot_size": lot_size,
            "est_prem": est_prem,
            "pricing_source": pricing_source,
            "lots": lots,
            "units": units,
            "required_margin": required_margin,
            "target_px": target_px,
            "sl_px": sl_px,
            "target_opt": target_px,
            "sl_opt": sl_px,
            "spot_tgt": spot_tgt_val,
            "spot_sl": spot_sl_val,
            "tier": winner["tier"],
            "delta": winner["delta"],
            "theta": winner["theta"],
            "is_basket": False,
            "opt_res": opt_res,
            "market_structure": struct,
        }

    def _build_atm_primary_plan(
        self, ctx: EntryPlanContext, target_und: str, is_call: bool, opt_type: str
    ) -> Dict[str, Any]:
        from trading_engine.quant_core.option_pricing import calculate_realistic_lots_and_margin
        from trading_engine.quant_core.strategies.unified_ai_trader import (
            REAL_DATA_PRICING_SOURCES,
            UnifiedAITraderStrategy,
        )

        cfg = self.get_strategy_config() or {}
        ov = ctx.pos_overrides or {}
        eff_risk_pct = float(ctx.risk_pct) if ctx.risk_pct is not None else float(ov.get("risk_pct", cfg.get("risk_pct", self.default_risk_pct)))
        max_lots = int(ov.get("max_lots", cfg.get("max_lots", self.default_max_lots)))

        contract_info, chain_prem, chain_src = self.resolve_primary_contract(ctx, target_und, is_call)
        atm_strike = int(contract_info["strike"])
        lot_size = int(ov.get("lot_size", contract_info.get("lot_size") or cfg.get("lot_size", self.default_lot_size)))

        est_prem, pricing_source = self.resolve_primary_premium(ctx, target_und, contract_info, chain_prem, chain_src)

        if ctx.require_real_data and pricing_source not in REAL_DATA_PRICING_SOURCES:
            return {
                "allowed": False,
                "reason": f"Real live market quote unavailable from broker feed for {target_und} {contract_info.get('display_symbol', '')} ({pricing_source}). Synthetic fallback prohibited in Live Trading.",
                "required_margin": 0.0,
                "lots": 0,
                "units": 0,
                "est_prem": 0.0,
                "symbol": self.symbol,
                "contract_symbol": contract_info.get("display_symbol", ""),
                "canonical_symbol": contract_info.get("canonical_symbol") or contract_info.get("exchange_symbol") or contract_info.get("display_symbol", ""),
                "expiry_date": contract_info.get("expiry_date"),
                "strike": atm_strike,
                "option_type": opt_type,
                "pricing_source": pricing_source,
            }

        if est_prem <= 0 or pricing_source == "REAL_DATA_UNAVAILABLE":
            if self.default_fallback_prem > 0:
                est_prem = self.default_fallback_prem
                pricing_source = "THEORETICAL"
            else:
                return {
                    "allowed": False,
                    "reason": f"Real live market option price unavailable for {contract_info.get('display_symbol', '')} ({pricing_source}); synthetic pricing prohibited in Live Trading.",
                    "required_margin": 0.0,
                    "lots": 0,
                    "units": 0,
                    "est_prem": 0.0,
                    "pricing_source": pricing_source,
                    "contract_symbol": contract_info.get("display_symbol", ""),
                    "canonical_symbol": contract_info.get("exchange_symbol", contract_info.get("display_symbol", "")),
                    "expiry_date": contract_info.get("expiry_date"),
                    "strike": atm_strike,
                    "option_type": opt_type,
                }

        if self.min_premium_floor > 0:
            est_prem = max(self.min_premium_floor, round(float(est_prem), 2))

        if ctx.sizing_mode == "fixed_1":
            cost_1_lot = round(est_prem * lot_size, 2)
            allowed = ctx.available_capital >= cost_1_lot
            lots = 1 if allowed else 0
            units = lot_size if allowed else 0
            required_margin = cost_1_lot if allowed else 0.0
            reason = "OK" if allowed else f"Insufficient available capital. 1 lot requires ₹{cost_1_lot:,.2f} margin, but available capital is only ₹{ctx.available_capital:,.2f}."
        elif str(ctx.sizing_mode or "").strip().lower().startswith("cap_") and str(ctx.sizing_mode or "").strip().lower().endswith("pct"):
            # Exact parity with OptVixSFBacktestEngine cap_XXpct sizing (50/85/95/100)
            from trading_engine.quant_core.strategies.optvix_sf_core import parse_cap_pct_sizing_mode
            cap_frac = parse_cap_pct_sizing_mode(ctx.sizing_mode) or 0.50
            cost_1_lot = round(est_prem * lot_size, 2)
            affordable_lots = int(ctx.available_capital // cost_1_lot) if ctx.available_capital > 0 and cost_1_lot > 0 else 0
            target_lots = max(1, int((ctx.capital * cap_frac) // cost_1_lot)) if cost_1_lot > 0 else 0
            lots = min(max_lots, affordable_lots, target_lots) if affordable_lots >= 1 else 0
            units = lots * lot_size
            required_margin = round(lots * cost_1_lot, 2)
            allowed = (lots >= 1) and (required_margin <= ctx.available_capital)
            reason = "OK" if allowed else f"Insufficient available capital. 1 lot requires ₹{cost_1_lot:,.2f} margin, but available capital is only ₹{ctx.available_capital:,.2f}."
        elif self.sizing_style == "risk_lots":
            cost_1_lot = est_prem * lot_size
            max_affordable = int(ctx.available_capital // cost_1_lot) if ctx.available_capital > 0 and cost_1_lot > 0 else 0
            risk_per_lot = float(cfg.get("opt_sl_pts", 20.0)) * lot_size
            desired_lots = UnifiedAITraderStrategy.calculate_lots(ctx.available_capital, eff_risk_pct, risk_per_lot, max_lots=max_lots)
            lots = max(1, min(max_affordable, desired_lots)) if max_affordable >= 1 else 0
            units = lots * lot_size
            required_margin = round(lots * cost_1_lot, 2)
            allowed = (lots >= 1) and (required_margin <= ctx.available_capital)
            reason = "OK" if allowed else f"Insufficient margin (1 lot requires ₹{cost_1_lot:,.2f}, Available: ₹{ctx.available_capital:,.2f})"
        else:
            lots, units, required_margin, allowed, reason = calculate_realistic_lots_and_margin(
                capital=ctx.capital,
                available_capital=ctx.available_capital,
                option_premium=est_prem,
                lot_size=lot_size,
                risk_pct=eff_risk_pct,
                opt_sl_pts=float(cfg.get("opt_sl_pts", 15.0)),
                brokerage_per_lot=float(cfg.get("brokerage_per_lot", 50.0)),
                max_lots=max_lots,
            )

        tier = "ATM"
        if not allowed and self.allow_smart_strike_fallback:
            try:
                from trading_engine.quant_core.smart_strike_optimizer import SmartStrikeOptimizer

                opt_res = SmartStrikeOptimizer.optimize_strike_selection(
                    underlying=target_und,
                    spot_price=ctx.spot_price,
                    direction=ctx.direction,
                    current_dt=ctx.now,
                    available_capital=ctx.available_capital,
                    total_capital=ctx.capital,
                    sizing_mode=ctx.sizing_mode,
                )
                if opt_res.get("success") and opt_res.get("selected"):
                    winner = opt_res["selected"]
                    atm_strike = winner["strike"]
                    contract_info["display_symbol"] = winner["contract_symbol"]
                    contract_info["exchange_symbol"] = winner["contract_symbol"]
                    contract_info["strike"] = winner["strike"]
                    tier = winner.get("tier", "ATM")
                    est_prem = winner["premium"]
                    lots = winner["lots"]
                    units = winner["units"]
                    required_margin = winner["capital_required"]
                    allowed = True
                    reason = f"Smart Budget Strike: {tier} ({winner['contract_symbol']}) @ ₹{est_prem:.2f}"
            except Exception:
                pass

        tgt_u = float(cfg.get("tgt_u", 0.0))
        sl_u = float(cfg.get("sl_u", 0.0))
        raw_tgt_pts = float(cfg.get("opt_tgt_pts", 24.0))
        opt_tgt_pts = min(raw_tgt_pts, max(16.0, round(est_prem * 0.30, 1))) if est_prem > 0 else raw_tgt_pts
        opt_sl_pts = float(cfg.get("opt_sl_pts", 16.0))
        target_u = round(ctx.spot_price + tgt_u, 2) if is_call else round(ctx.spot_price - tgt_u, 2)
        sl_u_val = round(ctx.spot_price - sl_u, 2) if is_call else round(ctx.spot_price + sl_u, 2)
        target_opt = round(est_prem + opt_tgt_pts, 2)
        sl_opt = round(max(1.0, est_prem - opt_sl_pts), 2) if self.min_premium_floor > 0 else round(est_prem - opt_sl_pts, 2)

        disp_sym = contract_info["display_symbol"]
        can_sym = contract_info.get("canonical_symbol") or contract_info.get("exchange_symbol") or disp_sym
        exp_str = contract_info.get("expiry_date")
        if isinstance(exp_str, datetime):
            exp_str = exp_str.strftime("%Y-%m-%d")

        return {
            "symbol": self.symbol,
            "exchange": self.exchange,
            "direction": ctx.direction,
            "spot_price": ctx.spot_price,
            "contract_info": contract_info,
            "contract_symbol": can_sym if self.symbol == "BANKNIFTY" else disp_sym,
            "canonical_symbol": can_sym,
            "display_symbol": disp_sym,
            "strike": atm_strike,
            "option_type": opt_type,
            "expiry_date": exp_str,
            "lot_size": lot_size,
            "est_prem": est_prem,
            "pricing_source": pricing_source,
            "lots": lots,
            "units": units,
            "required_margin": required_margin,
            "allowed": allowed,
            "reason": reason,
            "tier": tier,
            "tgt_u": tgt_u,
            "sl_u": sl_u,
            "opt_tgt_pts": opt_tgt_pts,
            "opt_sl_pts": opt_sl_pts,
            "target_opt_pts": opt_tgt_pts,
            "sl_opt_pts": opt_sl_pts,
            "opt_trail_pts": cfg.get("opt_trail_pts", 0.0),
            "trail_trig_u": cfg.get("trail_trig_u", 0.0),
            "trail_lock_u": cfg.get("trail_lock_u", 0.0),
            "delta": cfg.get("delta", 0.50),
            "target_underlying": target_u,
            "sl_underlying": sl_u_val,
            "target_opt": target_opt,
            "sl_opt": sl_opt,
            "target_px": target_opt,
            "sl_px": sl_opt,
            "is_basket": False,
        }


class NiftyEntryPlanner(BaseEntryPlanner):
    """NIFTY ATM planner with structural POC/S&R targets (SmartStrike disabled)."""

    symbol = "NIFTY"
    exchange = "NSE"
    otm_steps = 0
    use_smart_strike_primary = False
    default_lot_size = 65

    def get_strategy_config(self) -> Optional[Dict[str, Any]]:
        from trading_engine.quant_core.strategies.unified_ai_trader import NIFTY_STRATEGY_CONFIG
        return NIFTY_STRATEGY_CONFIG

    def resolve_market_structure(
        self, ctx: EntryPlanContext, is_call: bool
    ) -> Tuple[Optional[Dict[str, Any]], Optional[float], Optional[float]]:
        from trading_engine.quant_core.strategies.unified_ai_trader import UnifiedAITraderStrategy

        struct = None
        exp_tgt = ctx.expected_spot_move_pts
        exp_sl = ctx.expected_sl_spot_pts
        if ctx.bars is not None:
            try:
                struct = UnifiedAITraderStrategy.compute_nifty_market_structure(ctx.bars, now_dt=ctx.now)
                if exp_tgt is None:
                    exp_tgt = struct["call_spot_move"] if is_call else struct["put_spot_move"]
                if exp_sl is None:
                    exp_sl = struct["call_spot_sl_move"] if is_call else struct["put_spot_sl_move"]
            except Exception as e:
                logger.debug(f"NiftyEntryPlanner: Market structure computation fallback: {e}")
        return struct, exp_tgt, exp_sl


class SensexEntryPlanner(BaseEntryPlanner):
    """BSE SENSEX ATM planner with Breeze option-chain quote hook."""

    symbol = "SENSEX"
    exchange = "BSE"
    otm_steps = 0
    sizing_style = "risk_lots"
    default_fallback_prem = 220.0
    default_lot_size = 20
    default_max_lots = 200
    default_risk_pct = 0.07

    def get_strategy_config(self) -> Optional[Dict[str, Any]]:
        from trading_engine.quant_core.strategies.unified_ai_trader import SENSEX_STRATEGY_CONFIG
        return SENSEX_STRATEGY_CONFIG

    def resolve_primary_contract(
        self, ctx: EntryPlanContext, target_und: str, is_call: bool
    ) -> Tuple[Dict[str, Any], float, str]:
        from trading_engine.quant_core.option_pricing import get_canonical_contract_info

        cfg = self.get_strategy_config() or {}
        ov = ctx.pos_overrides or {}
        opt_type = "CE" if is_call else "PE"
        atm_strike = int(round(ctx.spot_price, -2))
        expiry_dt = None
        est_prem = 0.0
        pricing_source = "UNAVAILABLE"

        if ctx.broker_adapter:
            try:
                breeze_client = getattr(ctx.broker_adapter, "connect", lambda: None)()
                if breeze_client and hasattr(breeze_client, "get_option_chain_quotes"):
                    chain = breeze_client.get_option_chain_quotes(
                        stock_code="BSESEN",
                        exchange_code="BFO",
                        product_type="options",
                        strike_price=str(atm_strike),
                        right="Call" if is_call else "Put",
                    )
                    if chain and isinstance(chain.get("Success"), list) and chain["Success"]:
                        first_opt = chain["Success"][0]
                        ltp = float(first_opt.get("ltp") or 0.0)
                        exp_str = first_opt.get("expiry_date")
                        if exp_str:
                            for fmt in ("%d-%b-%Y", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%d"):
                                try:
                                    expiry_dt = datetime.strptime(exp_str, fmt)
                                    break
                                except Exception:
                                    pass
                        if ltp > 0:
                            est_prem = ltp
                            pricing_source = "LIVE_TICK"
            except Exception:
                pass

        if not expiry_dt:
            try:
                c_info = get_canonical_contract_info(
                    "SENSEX", ctx.spot_price, ctx.direction, ctx.now,
                    otm_steps=int(ov.get("otm_steps", cfg.get("otm_steps", 0))),
                )
                expiry_dt = datetime.strptime(str(c_info["expiry_date"])[:10], "%Y-%m-%d")
                disp_symbol = c_info["display_symbol"]
            except Exception:
                days_ahead = (3 - ctx.now.weekday()) % 7
                if days_ahead == 0 and (ctx.now.hour > 15 or (ctx.now.hour == 15 and ctx.now.minute >= 30)):
                    days_ahead = 7
                expiry_dt = ctx.now + timedelta(days=days_ahead)
                yy = str(expiry_dt.year)[2:]
                disp_symbol = f"SENSEX{yy}{expiry_dt.month:02d}{expiry_dt.day:02d}{atm_strike}{opt_type}"
        else:
            yy = str(expiry_dt.year)[2:]
            disp_symbol = f"SENSEX{yy}{expiry_dt.month:02d}{expiry_dt.day:02d}{atm_strike}{opt_type}"

        return {
            "strike": atm_strike,
            "option_type": opt_type,
            "display_symbol": disp_symbol,
            "canonical_symbol": disp_symbol,
            "expiry_date": expiry_dt.strftime("%Y-%m-%d"),
            "lot_size": int(ov.get("lot_size", cfg.get("lot_size", 20))),
        }, est_prem, pricing_source

    def resolve_primary_premium(
        self,
        ctx: EntryPlanContext,
        target_und: str,
        contract_info: Dict[str, Any],
        chain_prem: float,
        chain_source: str,
    ) -> Tuple[float, str]:
        from trading_engine.quant_core.option_pricing import estimate_option_premium
        from trading_engine.quant_core.strategies.unified_ai_trader import REAL_DATA_PRICING_SOURCES

        est_prem = float(chain_prem)
        pricing_source = chain_source
        disp_symbol = contract_info["display_symbol"]
        expiry_dt = datetime.strptime(str(contract_info["expiry_date"])[:10], "%Y-%m-%d")

        if pricing_source not in REAL_DATA_PRICING_SOURCES and ctx.use_live_bus:
            try:
                bus_prem, bus_src = estimate_option_premium(
                    underlying="SENSEX",
                    underlying_price=ctx.spot_price,
                    strike=int(contract_info["strike"]),
                    option_type=contract_info["option_type"],
                    current_dt=ctx.now,
                    broker_adapter=ctx.broker_adapter,
                    exact_symbol=disp_symbol,
                    exact_expiry=expiry_dt,
                    use_live_bus=True,
                    require_real_data=ctx.require_real_data,
                )
                if bus_prem > 0 and bus_src != "REAL_DATA_UNAVAILABLE":
                    est_prem = bus_prem
                    pricing_source = bus_src
            except Exception:
                pass

        if pricing_source not in REAL_DATA_PRICING_SOURCES and ctx.broker_adapter and hasattr(ctx.broker_adapter, "get_quote"):
            try:
                q = ctx.broker_adapter.get_quote(disp_symbol)
                if q:
                    ltp = float(q.get("ltp") or q.get("last_price") or 0.0)
                    if ltp > 0:
                        est_prem = ltp
                        pricing_source = "LIVE_TICK"
            except Exception:
                pass

        return est_prem, pricing_source


class CrudeEntryPlanner(BaseEntryPlanner):
    """MCX CRUDEOIL ATM planner (SmartStrike fallback disabled)."""

    symbol = "CRUDEOIL"
    exchange = "MCX"
    allow_smart_strike_fallback = False
    sizing_style = "risk_margin"
    default_lot_size = 100
    default_max_lots = 20

    def get_strategy_config(self) -> Optional[Dict[str, Any]]:
        from trading_engine.quant_core.strategies.unified_ai_trader import CRUDE_STRATEGY_CONFIG
        return CRUDE_STRATEGY_CONFIG


class GoldEntryPlanner(BaseEntryPlanner):
    """MCX GOLD/GOLDM ATM planner (SmartStrike fallback disabled)."""

    symbol = "GOLD"
    exchange = "MCX"
    allow_smart_strike_fallback = False
    sizing_style = "risk_margin"
    default_lot_size = 10
    default_max_lots = 10

    def get_strategy_config(self) -> Optional[Dict[str, Any]]:
        from trading_engine.quant_core.strategies.unified_ai_trader import GOLD_STRATEGY_CONFIG
        return GOLD_STRATEGY_CONFIG

    def resolve_target_underlying(self, ctx: EntryPlanContext) -> str:
        return "GOLDM" if (ctx.available_capital and ctx.available_capital < 150000.0) else "GOLD"


class BankNiftyEntryPlanner(BaseEntryPlanner):
    """NSE BANKNIFTY ATM planner (S-04 SSOT)."""

    symbol = "BANKNIFTY"
    exchange = "NSE"
    otm_steps = 0
    sizing_style = "risk_lots"
    min_premium_floor = 35.0
    default_lot_size = 30
    default_max_lots = 100

    def get_strategy_config(self) -> Optional[Dict[str, Any]]:
        from trading_engine.quant_core.strategies.unified_ai_trader import BANKNIFTY_STRATEGY_CONFIG
        return BANKNIFTY_STRATEGY_CONFIG


_PLANNER_REGISTRY: Dict[str, BaseEntryPlanner] = {
    "NIFTY": NiftyEntryPlanner(),
    "NIFTY 50": NiftyEntryPlanner(),
    "SENSEX": SensexEntryPlanner(),
    "BSESEN": SensexEntryPlanner(),
    "CRUDEOIL": CrudeEntryPlanner(),
    "CRUDE": CrudeEntryPlanner(),
    "GOLD": GoldEntryPlanner(),
    "GOLDM": GoldEntryPlanner(),
    "BANKNIFTY": BankNiftyEntryPlanner(),
}


def get_entry_planner(symbol: str) -> BaseEntryPlanner:
    """Return the singleton EntryPlanner subclass for a given symbol."""
    key = str(symbol or "NIFTY").strip().upper()
    planner = _PLANNER_REGISTRY.get(key)
    if planner is not None:
        return planner
    if "SENSEX" in key or "BSESEN" in key:
        return _PLANNER_REGISTRY["SENSEX"]
    if "CRUDE" in key:
        return _PLANNER_REGISTRY["CRUDEOIL"]
    if "GOLD" in key:
        return _PLANNER_REGISTRY["GOLD"]
    if "BANK" in key:
        return _PLANNER_REGISTRY["BANKNIFTY"]
    return _PLANNER_REGISTRY["NIFTY"]
