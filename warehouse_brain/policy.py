"""Every decision parameter in one place.

``Policy()`` is the recommended policy. ``BASELINE`` reproduces how the floor
would run with simple rules: fixed zones, one line per walk, first come first
served. Units: seconds and metres unless stated.
"""
from __future__ import annotations

from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Policy:
    # --- building a cart -------------------------------------------------
    boxes_per_cart: int = 6      # given (owner, 25 Dec)
    orders_per_cart: int = 99       # 1: cart loads are fixed elsewhere (the WMS)
    lines_per_box: int = 0          # >0: an order fills several boxes, all on one
                                    # cart; 0: every order is one box
    match_orders: bool = True       # put orders that share areas on one cart
    order_pool: int = 60            # how many waiting orders to choose from
    # --- where a cart stops ----------------------------------------------
    stop_cost: float = 150.0        # picker-seconds one extra stop must save
    w_travel: float = 0.3           # weight on AGV seconds to the next stop
    w_load: float = 20.0            # weight on zone workload imbalance
    reserve_slots: int = 0          # pick slots kept free for carts mid-route
    wip_per_picker: float = 2.5     # carts on the pick floor per picker
    overflow_after: float = 60.0    # seconds an emptied cart waits for a depot bay
    stored_last: bool = True        # stored empties yield the depot to the pack-off
    park_after: float = 60.0        # seconds stuck before a cart gives up its slot
    # --- what a picker does next -------------------------------------------
    lines_per_trip: int = 6         # lines carried per walk
    units_per_trip: int = 15        # what one person can hold or carry in a tote
    carry_litres: float = 40.0      # what one walk can hold, when the size of
    carry_kg: float = 15.0          # each line is known
    multi_cart: bool = True         # one walk may serve several carts
    carts_per_trip: int = 6         # most carts one walk may serve
    far_value: float = 1.0          # extra worth of a line 20 m from its cart
    seeds: int = 5                  # different parts of the zone considered
    seed_gap: float = 5.0           # metres between them
    neighbours: int = 24            # lines considered when extending a walk
    anticipate: bool = True         # pick for carts still driving to a slot
    w_finish: float = 40.0          # bonus for a walk that completes a cart
    w_age: float = 1.0              # bonus per minute a cart has been waiting
    w_neglect: float = 2.0          # extra per minute nobody has worked on it
    lookahead: int = 1              # walks evaluated ahead before choosing
    freeze: int = 1                 # walks committed ahead (1 = decide live)
    # --- what an AGV does next ---------------------------------------------
    late_bind: bool = False         # choose destination once the cart is lifted
    stay_value: float = 20.0        # seconds saved by leaving a robot under a cart
    pack_direct: float = 60.0       # finished carts further than this many seconds
                                    # from pack-off queue beside it instead
    pack_stay: float = 60.0         # the same while a cart is being packed
    w_unpack: float = 100.0         # priority for clearing packed carts away
    w_unblock: float = 120.0        # priority for carts holding a pick slot
    w_wait: float = 0.1             # priority per second a cart has waited
    wait_closer: bool = True        # wait for a nearer robot about to be free
    precall: float = 10.0           # call the AGV this long before picks finish
    # --- robot control system constraint -----------------------------------
    # 'strict'    only send a robot to a slot that is already empty
    # 'predict'   may send while the current robot is due to leave in time
    rcs_mode: str = "strict"
    predict_margin: float = 10.0
    # --- planning speeds (what the controller believes, not the truth) ------
    walk_speed: float = 1.3
    handle_pick: float = 6.0
    handle_drop: float = 4.0
    agv_tile_s: float = 1.0
    lift_s: float = 5.0

    def box_count(self, lines) -> int:
        """Boxes an order of these lines fills."""
        if lines and len(lines[0]) > 5:         # the demand says which box each line is in
            return max(l[5] for l in lines) + 1
        n = self.lines_per_box
        return max(1, -(-len(lines) // n)) if n else 1

    def but(self, **kw) -> "Policy":
        return replace(self, **kw)


BASELINE = Policy(match_orders=False, reserve_slots=3, wip_per_picker=2.0,
                  precall=0.0, stop_cost=0.0, w_load=0.0, w_travel=1.0,
                  lines_per_trip=1, multi_cart=False, anticipate=False,
                  w_finish=0.0, w_age=1000.0, late_bind=False, stay_value=0.0,
                  w_unblock=0.0, w_wait=0.0, wait_closer=False,
                  pack_direct=1e9, pack_stay=0.0, w_unpack=0.0, w_neglect=0.0)
