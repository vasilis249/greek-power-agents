"""Battery arbitrage: buy electricity when it is cheap, sell it when it is expensive.

The business idea in one sentence: a battery earns money from the price
*spread* within a day. It charges (buys) in cheap hours, usually midday when
solar floods the market, and discharges (sells) in expensive hours, usually
the evening peak when the sun is gone but demand is high.

This file has no internet access and no MCP code: it takes a list of hourly
prices and returns the best trade for that day. That keeps the finance logic
easy to test and to explain.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Battery:
    """The physical limits of the battery."""

    # Energy it can store, in MWh. A 1 MWh battery holds what a 1 MW load uses in one hour.
    capacity_mwh: float = 1.0
    # Maximum charging or discharging speed, in MW. In one hour at full power it
    # moves power_mw MWh, so a 1 MWh / 1 MW battery fills up in exactly one hour.
    power_mw: float = 1.0
    # Round-trip efficiency: of every 1 MWh bought, 0.9 MWh can be sold back.
    # The other 10% is lost as heat in the cells and the inverter.
    efficiency: float = 0.9

    def __post_init__(self) -> None:
        # Reject settings that make no physical sense before any maths runs.
        if self.capacity_mwh <= 0:
            raise ValueError("capacity_mwh must be greater than 0")
        if self.power_mw <= 0:
            raise ValueError("power_mw must be greater than 0")
        if not 0 < self.efficiency <= 1:
            raise ValueError("efficiency must be between 0 and 1 (e.g. 0.9 for 90%)")


@dataclass
class DayTrade:
    """The result of one day of trading."""

    profit_eur: float  # money from selling minus money spent buying
    buy: list[tuple[int, float]]  # (hour index, MWh bought) for each charging hour
    sell: list[tuple[int, float]]  # (hour index, MWh sold) for each discharging hour
    avg_buy_price: float  # average price paid, EUR/MWh
    avg_sell_price: float  # average price received, EUR/MWh


def pick_hours(prices: list[float], energy_mwh: float, power_mw: float, cheapest: bool) -> list[tuple[int, float]] | None:
    """Choose hours to buy (cheapest=True) or sell (cheapest=False) `energy_mwh`.

    The battery can move at most `power_mw` MWh per hour, so if the energy
    does not fit in one hour we use the next best hour, and so on.
    Returns a list of (hour index, MWh), or None if there are not enough hours.
    """
    # Hour indices sorted from best to worst: lowest price first when buying,
    # highest price first when selling.
    hours_best_first = sorted(range(len(prices)), key=lambda hour: prices[hour], reverse=not cheapest)

    plan = []
    remaining = energy_mwh
    for hour in hours_best_first:
        if remaining <= 1e-9:  # done (the tiny number allows for rounding errors)
            break
        mwh = min(power_mw, remaining)  # a full hour at max power, or whatever is left
        plan.append((hour, mwh))
        remaining -= mwh

    if remaining > 1e-9:
        return None  # not enough hours in this part of the day
    return plan


def value(plan: list[tuple[int, float]], prices: list[float]) -> float:
    """Total money for a plan: sum of price x MWh over its hours."""
    return sum(prices[hour] * mwh for hour, mwh in plan)


def best_trade(prices: list[float], battery: Battery) -> DayTrade:
    """The most profitable single charge-then-discharge cycle for one day.

    `prices` are the day's hourly prices in time order (EUR/MWh).

    Rule 1: the battery starts the day empty, so it must buy before it sells.
    We therefore try every possible "switch moment": all buying happens
    before it, all selling at or after it. We keep the most profitable one.

    Rule 2: one full cycle per day. We buy a full battery's worth of energy
    (capacity_mwh) and, because of losses, can sell only capacity x efficiency.
    (Simplification: we count all losses on the selling side. Real batteries
    lose a bit when charging and a bit when discharging; the total is the same.)

    Rule 3: if even the best cycle loses money, the battery stays idle that
    day and profit is 0. A real operator would never trade at a loss.
    """
    buy_mwh = battery.capacity_mwh
    sell_mwh = battery.capacity_mwh * battery.efficiency

    best = DayTrade(profit_eur=0.0, buy=[], sell=[], avg_buy_price=0.0, avg_sell_price=0.0)

    for switch in range(1, len(prices)):
        before = prices[:switch]  # hours we may buy in
        after = prices[switch:]  # hours we may sell in

        buy = pick_hours(before, buy_mwh, battery.power_mw, cheapest=True)
        sell = pick_hours(after, sell_mwh, battery.power_mw, cheapest=False)
        if buy is None or sell is None:
            continue  # the energy does not fit on one side of this switch moment

        # Cost of charging. With a negative price this is negative: we are
        # *paid* to take energy off the grid, which only adds to profit.
        cost = value(buy, before)
        revenue = value(sell, after)
        profit = revenue - cost

        if profit > best.profit_eur:
            # Convert the "after" hour numbers back to hours of the whole day.
            sell_in_day = [(hour + switch, mwh) for hour, mwh in sell]
            best = DayTrade(
                profit_eur=round(profit, 2),
                buy=buy,
                sell=sell_in_day,
                avg_buy_price=round(cost / buy_mwh, 2),
                avg_sell_price=round(revenue / sell_mwh, 2),
            )

    return best
