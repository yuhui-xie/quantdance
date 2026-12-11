"""共享现金、多标的目标持仓回测引擎。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Mapping, Sequence

import numpy as np
import pandas as pd

from app.backtest_engine import metrics_from_equity
from app.backtest.risk_control import ExitAction, RiskControl
from app.position_management import PositionManagementPolicy, PositionManager

# 目标持仓：等权列表，或 {symbol: weight}（权重之和可 <1，余额留现金）。
TargetSpec = Sequence[str] | Mapping[str, float]


def _normalize_target_spec(
    raw: TargetSpec,
    columns: Sequence[str],
) -> tuple[list[str], dict[str, float], bool]:
    """把目标规格规范化为 (有序 symbol 列表, 权重映射, 是否自定义权重)。"""
    columns_set = set(columns)
    if isinstance(raw, Mapping):
        weights: dict[str, float] = {}
        for symbol, weight in raw.items():
            symbol = str(symbol)
            if symbol not in columns_set:
                continue
            try:
                value = float(weight)
            except (TypeError, ValueError):
                continue
            if np.isfinite(value) and value > 0:
                weights[symbol] = value
        total = float(sum(weights.values()))
        if total > 1.0:
            weights = {symbol: value / total for symbol, value in weights.items()}
        return list(weights), weights, True
    target = list(dict.fromkeys(s for s in raw if s in columns_set))
    equal = {s: 1.0 / len(target) for s in target} if target else {}
    return target, equal, False


@dataclass
class SharedBacktestResult:
    equity: list[dict[str, Any]]
    trades: list[dict[str, Any]]
    holdings: list[dict[str, Any]]
    metrics: dict[str, float]
    # 暂留此名称，兼容现有报告数据结构。
    rebalances: list[dict[str, Any]]


def _build_price_panel(
    series_by_symbol: Mapping[str, pd.Series | pd.DataFrame],
    column: str,
) -> pd.DataFrame:
    """构建 index=交易日、columns=标的的 ``column`` 价格宽表（通用）。

    ``column`` 取 ``close`` / ``open`` 等 K 线列。仅当标的 DataFrame 含该列时才纳入；
    不足的数据沿时间向前填充（ffill），避免估值/成交在个别停牌日按 NaN→0 失真。
    """
    frames: dict[str, pd.Series] = {}
    for symbol, obj in series_by_symbol.items():
        if isinstance(obj, pd.Series):
            series = obj.copy()
            series.index = pd.to_datetime(series.index, errors="coerce").strftime("%Y-%m-%d")
            frames[symbol] = pd.to_numeric(series, errors="coerce")
        elif isinstance(obj, pd.DataFrame) and not obj.empty and column in obj:
            if "date" in obj:
                index = pd.to_datetime(obj["date"], errors="coerce").dt.strftime("%Y-%m-%d")
                frames[symbol] = pd.Series(
                    pd.to_numeric(obj[column], errors="coerce").values,
                    index=index,
                )
            else:
                series = pd.to_numeric(obj[column], errors="coerce")
                series.index = pd.to_datetime(obj.index, errors="coerce").strftime("%Y-%m-%d")
                frames[symbol] = series
    if not frames:
        raise ValueError(f"{column}价面板为空")
    panel = pd.DataFrame(frames).sort_index()
    panel = panel.ffill()
    return panel[~panel.index.isna()]


def build_close_panel(
    series_by_symbol: Mapping[str, pd.Series | pd.DataFrame],
) -> pd.DataFrame:
    """构建 index=交易日、columns=标的的收盘价宽表。"""
    return _build_price_panel(series_by_symbol, "close")


def build_open_panel(
    series_by_symbol: Mapping[str, pd.Series | pd.DataFrame],
) -> pd.DataFrame:
    """构建 index=交易日、columns=标的的开盘价宽表（供 EXECUTION_TIMING 用）。"""
    return _build_price_panel(series_by_symbol, "open")


def _lot_shares(cash: float, price: float, lot_size: int) -> int:
    if cash <= 0 or price <= 0 or lot_size <= 0:
        return 0
    return max(int(cash // (price * lot_size)) * lot_size, 0)


def run_shared_backtest(
    close_panel: pd.DataFrame,
    *,
    targets_by_date: Mapping[str, TargetSpec],
    initial_cash: float,
    commission: float = 0.0003,
    min_commission: float = 5.0,
    slippage: float = 0.0,
    lot_size: int = 100,
    take_profit_arm_pct: float | None = None,
    take_profit_exit_pct: float | None = None,
    stop_loss_pct: float | None = None,
    stop_loss_tier_pct: float | None = None,
    stop_loss_tier_sell_fraction: float | None = None,
    stop_loss_tier_anchor: Literal["cost", "peak"] = "peak",
    position_policy: PositionManagementPolicy | None = None,
    rebalance_mode: str = "full",
    execution_timing: Literal["same_day_close", "next_day_open", "next_day_close"] = "next_day_open",
    open_panel: pd.DataFrame | None = None,
    check_only_days: Sequence[str] | None = None,
) -> SharedBacktestResult:
    """按日期目标映射执行共享账户回测；仅映射中出现的交易日进行换仓。

    ``targets_by_date`` 的键是**决策日**（内容已在决策日以 asof 收盘价算好，无未来信息）。
    值可以是等权的 symbol 序列，也可以是 ``{symbol: weight}``；权重按再平衡开始时的
    总资产分配，权重之和可小于 1（余额留现金），大于 1 时按比例归一。加权目标按
    **交易到目标股数**再平衡：只交易与目标股数的差异，权重不变的持仓（如国债）
    不会被卖出再买回；等权列表保持原有"先清仓再等权买入"语义。
    ``execution_timing`` 决定这些目标何时成交：
    ``same_day_close``=决策日收盘 / ``next_day_open``=下一交易日开盘（默认，更贴近现实）/
    ``next_day_close``=下一交易日收盘。next_day 模式会把目标实际成交日顺延一个交易日，
    成交价格取对应面板（开盘成交取 ``open_panel``，收盘成交取 ``close_panel``）。

    ``check_only_days`` 是**仅作检查、不换仓**的决策日（用决策日口径，引擎自行换算成交日）：
    这类日子即使出现在 ``targets_by_date`` 里，若当天**一笔未成交**就不写 ``rebalances``
    记录，避免报告里出现空白的“调仓”周期（如 ETF 轮动的双周趋势退出检查日）。``holdings``
    仍逐决策日记录，净值与持仓展示不受影响。默认 ``None`` 表示所有决策日都记录。
    """
    if close_panel.empty:
        raise ValueError("close_panel 为空")
    if initial_cash <= 0:
        raise ValueError("initial_cash 必须为正")
    if execution_timing not in ("same_day_close", "next_day_open", "next_day_close"):
        raise ValueError(f"未知 execution_timing: {execution_timing}")
    check_only = {str(day)[:10] for day in (check_only_days or ())}
    risk = RiskControl(
        take_profit_arm_pct=take_profit_arm_pct,
        take_profit_exit_pct=take_profit_exit_pct,
        stop_loss_pct=stop_loss_pct,
        stop_loss_tier_pct=stop_loss_tier_pct,
        stop_loss_tier_sell_fraction=stop_loss_tier_sell_fraction,
        stop_loss_tier_anchor=stop_loss_tier_anchor,
    )
    if position_policy is not None and risk.active():
        raise ValueError("position_policy 不能与旧版止损止盈参数同时使用")

    calendar = [str(day)[:10] for day in close_panel.index]
    calendar_set = set(calendar)

    # 决策日 → 目标（内容已在决策日算好，仅过滤到交易日历）。
    decision_by_day = {
        str(day)[:10]: spec
        for day, spec in targets_by_date.items()
        if str(day)[:10] in calendar_set
    }
    if not decision_by_day:
        raise ValueError("目标日期与交易日历无交集")

    # 决策日 → 实际成交日 & 成交价格面板。next_day 模式把成交日顺延下一交易日。
    if execution_timing == "same_day_close":
        fill_panel, next_day = close_panel, False
    elif execution_timing == "next_day_open":
        if open_panel is None:
            raise ValueError("execution_timing=next_day_open 需要传入 open_panel")
        fill_panel, next_day = open_panel, True
    else:  # next_day_close
        fill_panel, next_day = close_panel, True

    if next_day:
        exec_date_of = {
            day: calendar[idx + 1] if idx + 1 < len(calendar) else day
            for idx, day in enumerate(calendar)
        }
    else:
        exec_date_of = {day: day for day in calendar}

    # 同一成交日若被多个决策命中（理论上逐月调仓不会），取最晚决策为准。
    # decision_of_exec 记录每个成交日由哪个决策日产生，供上层把该决策的完整
    # 候选 selection（名称/rank/score 等）回接到对应调仓记录上。next_day 模式下
    # 成交日 != 决策日，若只用成交日去关联会把 selection 全部关联丢。
    targets: dict[str, TargetSpec] = {}
    decision_of_exec: dict[str, str] = {}
    for decision_day in sorted(decision_by_day):
        exec_day = exec_date_of[decision_day]
        targets[exec_day] = decision_by_day[decision_day]
        decision_of_exec[exec_day] = decision_day
    if not targets:
        raise ValueError("目标执行日期与交易日历无交集")

    cash = float(initial_cash)
    positions: dict[str, int] = {}
    average_cost: dict[str, float] = {}
    manager = PositionManager(position_policy, initial_cash) if position_policy else None
    trades: list[dict[str, Any]] = []
    holdings: list[dict[str, Any]] = []
    rebalances: list[dict[str, Any]] = []
    realized_pnls: list[float] = []
    equity_values: list[float] = []
    previous_target: tuple[tuple[str, float], ...] | None = None

    def sell(day: str, symbol: str, reason: str, panel: pd.DataFrame) -> None:
        nonlocal cash
        shares = positions.get(symbol, 0)
        price = panel.loc[day].get(symbol)
        if shares <= 0 or price is None or not np.isfinite(float(price)) or float(price) <= 0:
            return
        price = float(price)
        notional = shares * price
        cost = abs(notional) * max(slippage, 0.0)
        fee = abs(notional) * max(commission, 0.0)
        if min_commission > 0:
            fee = max(fee, min_commission)
        cost += fee
        cash += notional - cost
        # 已实现盈亏：按平均成本（已含买入滑点）卖出，再扣卖出滑点与佣金。
        basis = average_cost.get(symbol, price)
        realized = shares * (price - basis) - cost
        realized_pnls.append(float(realized))
        trades.append({
            "date": day, "symbol": symbol, "side": "sell", "price": price,
            "shares": float(shares), "cash_after": float(cash), "cost": float(cost),
            "pnl": float(realized), "reason": reason,
        })
        positions[symbol] = 0
        average_cost.pop(symbol, None)
        risk.on_close(symbol)
        if manager:
            manager.record_sell(symbol)

    def sell_fraction(day: str, symbol: str, fraction: float, reason: str, panel: pd.DataFrame) -> None:
        """分批止损：按建仓基准的 fraction 比例卖出一档仓位，不足一手则清仓。"""
        nonlocal cash
        shares = positions.get(symbol, 0)
        price = panel.loc[day].get(symbol)
        if shares <= 0 or price is None or not np.isfinite(float(price)) or float(price) <= 0:
            return
        price = float(price)
        entry = risk.entry_shares(symbol) or float(shares)
        target = int(entry * fraction)
        if lot_size > 0:
            target = (target // lot_size) * lot_size
        shares_to_sell = max(target, 0)
        if shares_to_sell <= 0:
            shares_to_sell = shares  # 不足一手 -> 清仓
        shares_to_sell = min(shares_to_sell, shares)
        notional = shares_to_sell * price
        cost = abs(notional) * max(slippage, 0.0)
        fee = abs(notional) * max(commission, 0.0)
        if min_commission > 0:
            fee = max(fee, min_commission)
        cost += fee
        cash += notional - cost
        basis = average_cost.get(symbol, price)
        realized = shares_to_sell * (price - basis) - cost
        realized_pnls.append(float(realized))
        trades.append({
            "date": day, "symbol": symbol, "side": "sell", "price": price,
            "shares": float(shares_to_sell), "cash_after": float(cash),
            "cost": float(cost), "pnl": float(realized), "reason": reason,
        })
        positions[symbol] = shares - shares_to_sell
        if positions[symbol] <= 0:
            average_cost.pop(symbol, None)
            risk.on_close(symbol)
            if manager:
                manager.record_sell(symbol)

    def sell_shares(
        day: str,
        symbol: str,
        shares_to_sell: int,
        reason: str,
        panel: pd.DataFrame,
    ) -> None:
        """按指定股数部分卖出（目标权重再平衡用）；不足一手时按给定股数成交。"""
        nonlocal cash
        shares = positions.get(symbol, 0)
        price = panel.loc[day].get(symbol)
        if (
            shares <= 0
            or shares_to_sell <= 0
            or price is None
            or not np.isfinite(float(price))
            or float(price) <= 0
        ):
            return
        price = float(price)
        shares_to_sell = min(int(shares_to_sell), shares)
        notional = shares_to_sell * price
        cost = abs(notional) * max(slippage, 0.0)
        fee = abs(notional) * max(commission, 0.0)
        if min_commission > 0:
            fee = max(fee, min_commission)
        cost += fee
        cash += notional - cost
        basis = average_cost.get(symbol, price)
        realized = shares_to_sell * (price - basis) - cost
        realized_pnls.append(float(realized))
        trades.append({
            "date": day, "symbol": symbol, "side": "sell", "price": price,
            "shares": float(shares_to_sell), "cash_after": float(cash),
            "cost": float(cost), "pnl": float(realized), "reason": reason,
        })
        positions[symbol] = shares - shares_to_sell
        if positions[symbol] <= 0:
            average_cost.pop(symbol, None)
            risk.on_close(symbol)
            if manager:
                manager.record_sell(symbol)

    def buy(day: str, symbol: str, budget: float, panel: pd.DataFrame, reason: str = "rebalance") -> bool:
        nonlocal cash
        price = panel.loc[day].get(symbol)
        if price is None or not np.isfinite(float(price)) or float(price) <= 0:
            return False
        execution_price = float(price) * (1.0 + max(slippage, 0.0))
        shares = _lot_shares(min(budget, cash), execution_price, lot_size)
        while shares > 0:
            notional = shares * execution_price
            fee = notional * max(commission, 0.0)
            if min_commission > 0:
                fee = max(fee, min_commission)
            if notional + fee <= cash:
                break
            shares -= lot_size
        if shares <= 0:
            return False
        total = shares * execution_price + fee
        cash -= total
        previous_shares = positions.get(symbol, 0)
        previous_cost = average_cost.get(symbol, execution_price)
        new_shares = previous_shares + shares
        average_cost[symbol] = (
            previous_cost * previous_shares + execution_price * shares
        ) / new_shares
        positions[symbol] = new_shares
        if previous_shares == 0:
            # 新开仓：记录分批减仓的基准、追踪峰值并复位档位/止盈标记
            risk.on_entry(symbol, float(new_shares), execution_price)
        else:
            # 加仓：仅复位移动止盈的已触发标记
            risk.reset_armed(symbol)
        if manager:
            manager.record_buy(symbol, execution_price, is_add=reason == "pyramid_add")
        trades.append({
            "date": day, "symbol": symbol, "side": "buy", "price": execution_price,
            "shares": float(shares), "cash_after": float(cash),
            "cost": float(fee + shares * execution_price * max(slippage, 0.0)),
            "reason": reason,
        })
        return True

    for day in calendar:
        row = close_panel.loc[day]
        trades_before = len(trades)
        target: list[str] | None = None
        target_weights: dict[str, float] = {}
        weighted_target = False
        sold_today: set[str] = set()
        opened_today: set[str] = set()
        target_changed = False

        if day in targets:
            target, target_weights, weighted_target = _normalize_target_spec(
                targets[day], close_panel.columns
            )
            if weighted_target and manager:
                raise ValueError(
                    "position_management 与自定义目标权重不兼容："
                    "请使用等权目标列表，或关闭 position_management。"
                )
            normalized_target = tuple(
                (symbol, round(float(target_weights.get(symbol, 0.0)), 8))
                for symbol in target
            )
            target_changed = normalized_target != previous_target
            previous_target = normalized_target

        if manager:
            if target is not None:
                target = target[: manager.policy.max_positions]
                for symbol in list(positions):
                    if symbol not in target:
                        sell(day, symbol, "rebalance", fill_panel)
                        sold_today.add(symbol)
                positions = {s: n for s, n in positions.items() if n > 0}

            for symbol in list(positions):
                price = row.get(symbol)
                cost = average_cost.get(symbol)
                if price is None or cost is None or not np.isfinite(float(price)):
                    continue
                manager.update_peak(symbol, float(price))
                reason = manager.exit_reason(symbol, float(price), cost)
                if reason:
                    sell(day, symbol, reason, close_panel)
                    sold_today.add(symbol)
            positions = {s: n for s, n in positions.items() if n > 0}

            if target is not None:
                for symbol in target:
                    if positions.get(symbol, 0) <= 0 and symbol not in sold_today:
                        if buy(day, symbol, min(manager.initial_budget, cash), fill_panel, "initial_entry"):
                            opened_today.add(symbol)
            for symbol in list(positions):
                if symbol in opened_today:
                    continue
                price = row.get(symbol)
                if price is None or not np.isfinite(float(price)) or float(price) <= 0:
                    continue
                budget = manager.add_budget_for(
                    symbol, price=float(price), shares=positions[symbol], available_cash=cash
                )
                if budget > 0:
                    buy(day, symbol, budget, close_panel, "pyramid_add")
        else:
            if day not in targets:
                for symbol in list(positions):
                    price, cost = row.get(symbol), average_cost.get(symbol)
                    if (
                        price is None or cost is None or cost <= 0
                        or not np.isfinite(float(price)) or float(price) <= 0
                    ):
                        continue
                    # 出场决策统一交由 RiskControl：分批减仓 > 单一止损 > 移动止盈。
                    action: ExitAction | None = risk.evaluate(
                        symbol, float(price), float(cost)
                    )
                    if action is None:
                        continue
                    if action.kind == "fraction":
                        sell_fraction(day, symbol, action.fraction, action.reason, close_panel)
                    else:
                        sell(day, symbol, action.reason, close_panel)
                positions = {s: n for s, n in positions.items() if n > 0}
            else:
                if target_changed:
                    if rebalance_mode == "incremental":
                        # 增量换仓：只卖掉落出名单的、买进新加入的，保留共同持仓。
                        # 新标的用卖出释放的现金等权建仓，存量持仓维持不动（权重自然漂移）。
                        target_set = set(target or [])
                        for symbol in list(positions):
                            if symbol not in target_set:
                                sell(day, symbol, "rebalance", fill_panel)
                        positions = {s: n for s, n in positions.items() if n > 0}
                        new_symbols = [
                            s for s in (target or []) if positions.get(s, 0) <= 0
                        ]
                        if new_symbols:
                            if weighted_target:
                                weight_sum = float(
                                    sum(
                                        target_weights.get(s, 0.0)
                                        for s in new_symbols
                                    )
                                )
                                if weight_sum > 0:
                                    for symbol in new_symbols:
                                        budget = cash * (
                                            target_weights.get(symbol, 0.0)
                                            / weight_sum
                                        )
                                        buy(day, symbol, budget, fill_panel)
                            else:
                                # 等权列表保持原有增量语义。
                                budget = cash / len(new_symbols)
                                for symbol in new_symbols:
                                    buy(day, symbol, budget, fill_panel)
                    else:
                        if target:
                            if weighted_target:
                                # 加权目标按"交易到目标股数"再平衡：只交易差异，
                                # 权重不变的持仓（如国债）不会被卖出再买回。
                                target_set = set(target)
                                for symbol in list(positions):
                                    if symbol not in target_set:
                                        sell(day, symbol, "rebalance", fill_panel)
                                positions = {
                                    s: n for s, n in positions.items() if n > 0
                                }
                                exec_row = fill_panel.loc[day]
                                total_equity = cash
                                for symbol, shares in positions.items():
                                    price = exec_row.get(symbol)
                                    if (
                                        price is not None
                                        and np.isfinite(float(price))
                                        and float(price) > 0
                                    ):
                                        total_equity += shares * float(price)
                                deltas: dict[str, int] = {}
                                for symbol in target:
                                    price = exec_row.get(symbol)
                                    if (
                                        price is None
                                        or not np.isfinite(float(price))
                                        or float(price) <= 0
                                    ):
                                        continue
                                    desired = _lot_shares(
                                        total_equity
                                        * target_weights.get(symbol, 0.0),
                                        float(price),
                                        lot_size,
                                    )
                                    current = positions.get(symbol, 0)
                                    if desired != current:
                                        deltas[symbol] = desired - current
                                # 先卖超配（释放现金），再买低配。
                                for symbol, delta in deltas.items():
                                    if delta < 0:
                                        sell_shares(
                                            day,
                                            symbol,
                                            -delta,
                                            "rebalance",
                                            fill_panel,
                                        )
                                for symbol, delta in deltas.items():
                                    if delta <= 0:
                                        continue
                                    price = float(exec_row.get(symbol))
                                    buy(
                                        day,
                                        symbol,
                                        delta * price,
                                        fill_panel,
                                    )
                            else:
                                # 等权列表保持原有语义：先清仓，再等权买入。
                                for symbol in list(positions):
                                    sell(day, symbol, "rebalance", fill_panel)
                                positions = {
                                    s: n for s, n in positions.items() if n > 0
                                }
                                budget = cash / len(target)
                                for symbol in target:
                                    buy(day, symbol, budget, fill_panel)
                        else:
                            # 目标为空：清仓。
                            for symbol in list(positions):
                                sell(day, symbol, "rebalance", fill_panel)
                            positions = {
                                s: n for s, n in positions.items() if n > 0
                            }

        if target is not None:
            # 仅作检查的决策日（如双周趋势退出检查）当天零成交时不记 rebalance 行，否则报告
            # 里会多出成串的空白“调仓”周期。用 decision_of_exec 取该成交日真正生效的决策日：
            # next_day 模式下末位交易日会自映射，可能与前一决策日撞到同一成交日（后者覆盖）。
            decision_day = decision_of_exec.get(day, day)
            if not (decision_day in check_only and len(trades) == trades_before):
                rebalances.append({
                    "date": day,
                    "decision_date": decision_day,
                    "targets": target,
                    "weights": dict(target_weights) if target else {},
                    "cash": float(cash),
                })
            holdings.append({
                "date": day,
                "positions": {s: int(n) for s, n in positions.items() if n > 0},
                "cash": float(cash),
            })

        value = cash
        for symbol, shares in positions.items():
            price = row.get(symbol)
            if price is not None and np.isfinite(float(price)):
                value += shares * float(price)
        equity_values.append(float(value))

    metrics = metrics_from_equity(
        np.asarray(equity_values, dtype=float), initial_cash, trades, calendar,
        pnls=realized_pnls,
    )
    return SharedBacktestResult(
        equity=[
            {"date": day, "equity": equity_values[index]}
            for index, day in enumerate(calendar)
        ],
        trades=trades,
        holdings=holdings,
        metrics=metrics,
        rebalances=rebalances,
    )
