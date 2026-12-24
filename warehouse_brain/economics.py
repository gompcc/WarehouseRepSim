"""Pence per pick. Every assumption is a named field so it can be challenged."""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass
class Costs:
    salary: float = 27_000.0           # given
    ni_rate: float = 0.15              # employer NI 2026/27
    ni_threshold: float = 5_000.0
    pension_rate: float = 0.03         # auto-enrolment minimum
    pension_lower: float = 6_240.0
    paid_hours: float = 1_950.0        # 37.5 h x 52 weeks
    holiday_hours: float = 210.0       # 28 days x 7.5 h
    sickness_hours: float = 37.5       # 5 days
    agv_price: float = 10_000.0        # given
    agv_life_years: float = 5.0
    agv_maintenance: float = 0.10      # of price per year
    agv_availability: float = 0.88     # charging + downtime: buy more than you run
    cart_price: float = 300.0
    working_days: float = 253.0

    @property
    def employer_cost(self) -> float:
        return (self.salary + self.ni_rate * (self.salary - self.ni_threshold)
                + self.pension_rate * (self.salary - self.pension_lower))

    @property
    def labour_hour(self) -> float:
        """Loaded cost of one hour actually spent on the floor."""
        return self.employer_cost / (self.paid_hours - self.holiday_hours
                                     - self.sickness_hours)

    def fleet_to_buy(self, active: int) -> int:
        return math.ceil(active / self.agv_availability - 1e-9)

    def equipment_day(self, agvs: int, carts: int) -> float:
        per_year = (self.fleet_to_buy(agvs) * self.agv_price
                    * (1 / self.agv_life_years + self.agv_maintenance)
                    + carts * self.cart_price / self.agv_life_years)
        return per_year / self.working_days

    def pence_per_pick(self, lines_per_hour: float, pickers: int, agvs: int,
                       carts: int, daily_lines: float = 20_000.0) -> float:
        """All-in cost when *daily_lines* are picked at this steady rate."""
        if lines_per_hour <= 0:
            return float("inf")
        hours = daily_lines / lines_per_hour
        return 100.0 * (pickers * self.labour_hour * hours
                        + self.equipment_day(agvs, carts)) / daily_lines
