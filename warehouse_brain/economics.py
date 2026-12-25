"""Pence per pick. Every assumption is a named field so it can be challenged."""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass
class Costs:
    salary: float = 27_000.0           # given
    employer_multiple: float = 1.5     # given: full cost of a person / salary
    paid_hours: float = 1_950.0        # 37.5 h x 52 weeks
    holiday_hours: float = 210.0       # 28 days x 7.5 h
    sickness_hours: float = 37.5       # 5 days
    agv_price: float = 10_000.0        # given
    agv_life_years: float = 5.0
    agv_maintenance: float = 0.10      # of price per year
    agv_availability: float = 0.88     # charging + downtime: buy more than you run
    cart_price: float = 300.0
    working_days: float = 253.0
    # What the all-in figure adds to the floor figure
    paid_block_h: float = 3.75         # people are paid in half shifts
    shift_h: float = 7.5
    overtime: float = 1.5              # rate for running past a block
    paid_break_min: float = 20.0       # per shift, on top of chats and water
    station_s_per_box: float = 27.0    # putting a box on (20 s), taking it off (7 s)
    human_lines_per_hour: float = 120.0    # given: trolley picking, all in

    @property
    def employer_cost(self) -> float:
        return self.salary * self.employer_multiple

    @property
    def labour_hour(self) -> float:
        """Loaded cost of one hour actually spent on the floor."""
        return self.employer_cost / (self.paid_hours - self.holiday_hours
                                     - self.sickness_hours)

    @property
    def human_pence(self) -> float:
        """The comparison: a person with a trolley, nothing added on top."""
        return 100.0 * self.labour_hour / self.human_lines_per_hour

    def fleet_to_buy(self, active: int) -> int:
        return math.ceil(active / self.agv_availability - 1e-9)

    def equipment_day(self, agvs: int, carts: int) -> float:
        per_year = (self.fleet_to_buy(agvs) * self.agv_price
                    * (1 / self.agv_life_years + self.agv_maintenance)
                    + carts * self.cart_price / self.agv_life_years)
        return per_year / self.working_days

    def spend_per_hour(self, pickers: int, agvs: int, carts: int, boxes_per_hour: float,
                       hours_a_day: float) -> float:
        """Pounds for one hour worked: pickers, box handling, robots and carts.
        Kit is spread over the hours it runs, so a second shift makes it cheaper."""
        return (pickers * self.labour_hour
                + boxes_per_hour * self.station_s_per_box / 3600 * self.labour_hour
                + self.equipment_day(agvs, carts) / hours_a_day)

    def people(self, pickers: int, boxes_per_hour: float) -> float:
        """Full-time equivalents on the floor, box handling included."""
        return pickers + boxes_per_hour * self.station_s_per_box / 3600

    def pence_per_pick(self, lines_per_hour: float, pickers: int, agvs: int,
                       carts: int, daily_lines: float = 20_000.0) -> float:
        """Floor picking only, everyone paid to the minute: use it to compare
        decisions, not to quote. ``all_in`` is the figure to quote."""
        if lines_per_hour <= 0:
            return float("inf")
        hours = daily_lines / lines_per_hour
        return 100.0 * (pickers * self.labour_hour * hours
                        + self.equipment_day(agvs, carts)) / daily_lines

    def all_in(self, hours: float, pickers: int, agvs: int, carts: int,
               lines: float, boxes_out: float) -> dict:
        """Pence per pick for a real day of *hours*: whole half shifts (or
        overtime if cheaper), paid breaks, and the people who load carts and
        take boxes off them.
        Not included: supervision, sealing and labelling, software, floor space.
        """
        gross = self.shift_h / (self.shift_h - self.paid_break_min / 60.0)
        need = hours * gross                       # breaks lengthen the day
        blocks = math.ceil(need / self.paid_block_h - 1e-9)
        over = need - (blocks - 1) * self.paid_block_h     # past the last block
        paid = self.paid_block_h * blocks
        if blocks > 1:                             # cheaper to stay on a little
            paid = min(paid, paid - self.paid_block_h + over * self.overtime)
        pick = pickers * paid * self.labour_hour
        station = boxes_out * self.station_s_per_box / 3600 * gross * self.labour_hour
        kit = self.equipment_day(agvs, carts)
        return {"all_in_pence": 100.0 * (pick + station + kit) / lines,
                "pick_labour": 100.0 * pick / lines,
                "station_labour": 100.0 * station / lines,
                "equipment": 100.0 * kit / lines,
                "clock_h": need, "paid_h": paid}
