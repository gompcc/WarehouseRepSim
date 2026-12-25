"""Adapters between the decision engine and the robot control system (RCS).

The engine only ever asks for two things, both irrevocable once sent:

    move(agv, slot)          drive empty to a slot, wait under the cart there
    carry(agv, cart, slot)   lift the cart, take it to a slot, lower it

and needs three things back: robot arrived, robot has left a slot, cart
lowered. Anything that can speak that protocol can drive the floor.
"""
from __future__ import annotations

import json
import urllib.request
import uuid


class AlreadySent(Exception):
    """The RCS says it already holds this mission: a resend after a lost reply."""


class Refused(Exception):
    """The RCS answered and said no to this one mission. Others may still go."""


class RcsAdapter:
    """Interface. ``mission`` is unique, so a resend can never double-move.

    Raise ``AlreadySent`` when the RCS already has the mission, ``Refused`` when it
    rejects this one, and anything else when it cannot be reached at all.
    """

    def move(self, mission: str, agv: str, slot: str) -> None:
        raise NotImplementedError

    def carry(self, mission: str, agv: str, cart: str, slot: str) -> None:
        raise NotImplementedError


class RecordingRcs(RcsAdapter):
    """Sends nothing: keeps commands for tests, shadow mode and dry runs."""

    def __init__(self) -> None:
        self.sent: list[tuple] = []

    def move(self, mission, agv, slot):
        self.sent.append(("move", mission, agv, slot))

    def carry(self, mission, agv, cart, slot):
        self.sent.append(("carry", mission, agv, cart, slot))


class HikRcs(RcsAdapter):
    """TEMPLATE for a HIK RCS-2000 style task endpoint.

    UNVERIFIED: endpoint and field names follow publicly described community
    examples, not Hikrobot's own interface document. Check every name, the
    task type codes and the callback format against the specification for
    your RCS version, and against your middleware, before connecting it.
    ``slot_codes`` maps our slot ids to the RCS map's position codes.
    """

    def __init__(self, base_url: str, slot_codes: dict[str, str],
                 move_type: str, carry_type: str, client: str = "wbrain",
                 timeout: float = 3.0, duplicate_codes: tuple = ()) -> None:
        # duplicate_codes: reply codes that mean "I already have this taskCode"
        self.duplicate_codes = {str(c) for c in duplicate_codes}
        self.url = base_url.rstrip("/") + "/genAgvSchedulingTask"
        self.codes, self.client, self.timeout = slot_codes, client, timeout
        self.move_type, self.carry_type = move_type, carry_type

    def _send(self, mission, agv, slot, task_type, cart=None):
        body = {
            "reqCode": uuid.uuid4().hex, "clientCode": self.client,
            "taskCode": mission, "taskTyp": task_type, "agvCode": agv,
            "positionCodePath": [{"positionCode": self.codes[slot], "type": "00"}],
        }
        if cart is not None:
            body["podCode"] = cart
        req = urllib.request.Request(
            self.url, json.dumps(body).encode(), {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            reply = json.loads(r.read() or b"{}")
        code = str(reply.get("code", "0"))
        if code in self.duplicate_codes:
            raise AlreadySent(mission)
        if code != "0":
            raise Refused(f"RCS refused mission {mission}: {reply}")

    def move(self, mission, agv, slot):
        self._send(mission, agv, slot, self.move_type)

    def carry(self, mission, agv, cart, slot):
        self._send(mission, agv, slot, self.carry_type, cart)
