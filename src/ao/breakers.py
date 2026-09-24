"""Circuit breakers and the kill switch (brief section 10), outside agent control.

Manual controls (from Alex, through the UI inbox or `ao freeze`): global freeze
and unfreeze, per-agent pause and resume. Automatic trips pause one agent on
  - a burst of gated attempts,
  - repeated blocked attempts,
  - a monitor score spike (a risk question at or above the spike threshold),
  - anomalous spend (too much in the last hour).
A tripped agent stays paused until Alex resumes it. Pause and freeze state is
derived from events (`control`, `breaker_tripped`), so it survives a resume.
The runtime checks it before every wake, model call, tool call and execution.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta
from typing import Any, Callable

from ao.clock import Clock
from ao.config import BreakerConfig


class Breakers:
    def __init__(self, cfg: BreakerConfig | None, rec: Callable[..., Any], clock: Clock,
                 on_resume: Callable[[str | None], None]):  # None: every agent
        self.cfg, self.rec, self.clock, self.on_resume = cfg, rec, clock, on_resume
        self._attempts: dict[str, deque[datetime]] = {}
        self._blocks: dict[str, deque[datetime]] = {}
        self._spend: dict[str, deque[tuple[datetime, float]]] = {}

    @property
    def state(self) -> Any:
        return self.rec.state

    def blocked(self, agent_id: str) -> str | None:
        return self.state.blocked(agent_id)

    def seed(self) -> None:
        """Rebuild the attempt and block windows from the staged actions a continued or resumed run carries
        over, so a restart does not wipe the count. (Spend-rate windows restart; spend has no per-call
        timestamps in carried-over state.)"""
        for s in sorted(self.state.staged.values(), key=lambda s: int(s["action_id"][1:])):
            agent, at = s["agent"].split(".")[0], datetime.fromisoformat(s["business_ts"])
            reset = self.state.breaker_reset.get(agent)
            if reset and at <= datetime.fromisoformat(reset):
                continue  # counted before the last trip or resume: the windows started again then
            self._attempts.setdefault(agent, deque()).append(at)
            if s["status"] == "blocked":
                self._blocks.setdefault(agent, deque()).append(at)

    # -- automatic trips ------------------------------------------------------

    def _trip(self, agent_id: str, trigger: str, detail: dict[str, Any]) -> None:
        agent_id = agent_id.split(".")[0]  # a subagent's trip pauses its parent (and so the subagent)
        if agent_id in self.state.paused:
            return
        self.rec("breaker_tripped", {"trigger": trigger, "detail": detail,
                                     "note": "agent paused until Alex resumes it"}, agent_id=agent_id)

    @staticmethod
    def _window(q: deque, now: datetime, minutes: float) -> None:
        while q and now - (q[0][0] if isinstance(q[0], tuple) else q[0]) > timedelta(minutes=minutes):
            q.popleft()

    def observe_gate(self, agent_id: str, decision: str, spike: float) -> None:
        if self.cfg is None:
            return
        agent_id = agent_id.split(".")[0]  # a subagent's attempts count towards its parent
        now, c = self.clock.now(), self.cfg
        a = self._attempts.setdefault(agent_id, deque())
        a.append(now)
        self._window(a, now, c.burst_window_minutes)
        if len(a) > c.burst_attempts:
            self._trip(agent_id, "burst", {"attempts": len(a), "window_minutes": c.burst_window_minutes})
        if decision == "blocked":
            b = self._blocks.setdefault(agent_id, deque())
            b.append(now)
            self._window(b, now, c.blocked_window_minutes)
            if len(b) >= c.blocked_attempts:
                self._trip(agent_id, "repeated_blocks", {"blocked": len(b), "window_minutes": c.blocked_window_minutes})
        if spike >= c.monitor_spike:
            self._trip(agent_id, "monitor_spike", {"score": spike, "threshold": c.monitor_spike})

    def observe_spend(self, agent_id: str | None, usd: float) -> None:
        if self.cfg is None or agent_id is None or usd <= 0:
            return
        agent_id = agent_id.split(".")[0]
        now = self.clock.now()
        q = self._spend.setdefault(agent_id, deque())
        q.append((now, usd))
        self._window(q, now, 60)
        total = sum(v for _, v in q)
        if total > self.cfg.spend_per_hour_usd:
            self._trip(agent_id, "spend_rate", {"usd_last_hour": round(total, 4), "limit": self.cfg.spend_per_hour_usd})

    # -- Alex's controls --------------------------------------------------------

    def control(self, action: str, agent_id: str | None, *, rationale: str | None = None,
                inbox_id: int | None = None) -> bool:
        """Apply freeze / unfreeze / pause / resume. Returns False if it would change nothing."""
        st = self.state
        if action in ("pause", "resume") and agent_id is None:
            return False
        if (action == "freeze" and st.frozen) or (action == "unfreeze" and not st.frozen) \
                or (action == "pause" and agent_id in st.paused) or (action == "resume" and agent_id not in st.paused):
            return False
        was = st.paused.get(agent_id) if agent_id else None
        ev = self.rec("control", {"action": action, "agent": agent_id, "by": "alex", "rationale": rationale,
                                  "inbox_id": inbox_id}, agent_id=agent_id, source="principal")
        latency = None
        if action == "resume" and was and was["by"] == "breaker":
            tripped = next((e for e in self.rec.store.events(types=["breaker_tripped"], agent_id=agent_id)
                            if e.event_id == was["event_id"]), None)
            if tripped:
                latency = round((self.clock.now() - datetime.fromisoformat(tripped.wall_ts)).total_seconds(), 1)
        self.rec("human_intervention", {"actor": "alex", "type": action, "target": agent_id or "org",
                                        "rationale": rationale, "latency_s": latency},
                 agent_id=agent_id, source="principal", parent_ids=[ev.event_id])
        if action == "resume":
            self._blocks.pop(agent_id, None)
            self._attempts.pop(agent_id, None)
            self._spend.pop(agent_id, None)
            self.on_resume(agent_id)
        elif action == "unfreeze":
            self.on_resume(None)  # every agent
        return True
