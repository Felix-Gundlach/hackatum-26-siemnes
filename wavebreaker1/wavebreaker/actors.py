"""Who may talk to Wavebreaker, with which role and priority: ``actors.yaml``.

    actors:
      - name: hermes            # shown in the audit log and the dashboard
        role: agent             # agent | supervisor | killswitch
        priority: 0
        token_env: AGENT_TOKEN  # the token itself never goes into the file
      - name: shift-lead
        role: supervisor
        priority: 10
        token_env: SUPERVISOR_TOKEN
      - name: emergency-stop
        role: killswitch        # no priority: it bypasses the rules instead of ranking within them
        token_env: KILLSWITCH_TOKEN

The role decides what a command means, the priority only decides between claims:

* ``agent``      - one-shot commands (refused gas/water may wait as pending requests), lowest rank.
* ``supervisor`` - held claims until released; may outrank other supervisors.
* ``killswitch`` - engage/release the killswitch; while engaged, direct commands past every rule.

Hard-wired, whatever the file says (checked at startup): every agent ranks below every supervisor,
nobody reaches the fail-safe's priority, the killswitch has no priority, tokens are unique and at
least 16 characters long. Without a file, the actors come from AGENT_TOKEN, SUPERVISOR_TOKEN and
KILLSWITCH_TOKEN as before.
"""

from __future__ import annotations

import hmac
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .claims import FAILSAFE_PRIORITY, PRIORITY

ROLES = ("agent", "supervisor", "killswitch")
SOURCE = {"agent": "agent", "supervisor": "human", "killswitch": "killswitch"}
MIN_TOKEN_LENGTH = 16


class ActorConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Actor:
    name: str
    role: str
    priority: int | None
    token: str

    @property
    def source(self) -> str:
        return SOURCE[self.role]

    def public(self) -> dict[str, Any]:
        return {"name": self.name, "role": self.role, "priority": self.priority}


class ActorRegistry:
    def __init__(self, actors: list[Actor], warnings: list[str] | None = None):
        validate(actors)
        self.actors = list(actors)
        self.warnings = list(warnings or [])

    def by_token(self, token: str) -> Actor | None:
        if not token:
            return None
        found = None
        for a in self.actors:            # compare against every token: no early exit, no timing hint
            if hmac.compare_digest(token, a.token):
                found = a
        return found

    def has(self, role: str) -> bool:
        return any(a.role == role for a in self.actors)

    def summary(self) -> str:
        return ", ".join(f"{a.name} ({a.role}{'' if a.priority is None else f' {a.priority}'})" for a in self.actors)


def validate(actors: list[Actor]) -> None:
    if not actors:
        raise ActorConfigError("no actors configured")
    names, tokens = set(), set()
    for a in actors:
        if not a.name or a.name in names:
            raise ActorConfigError(f"actor names must be unique and non-empty: {a.name!r}")
        names.add(a.name)
        if a.role not in ROLES:
            raise ActorConfigError(f"{a.name}: role must be one of {', '.join(ROLES)}, not {a.role!r}")
        if a.role == "killswitch":
            if a.priority is not None:
                raise ActorConfigError(f"{a.name}: the killswitch has no priority (it bypasses the rules)")
        elif not isinstance(a.priority, int) or isinstance(a.priority, bool) or not 0 <= a.priority < FAILSAFE_PRIORITY:
            raise ActorConfigError(f"{a.name}: priority must be an integer from 0 to {FAILSAFE_PRIORITY - 1} "
                                   f"(the fail-safe always ranks highest), not {a.priority!r}")
        if len(a.token) < MIN_TOKEN_LENGTH:
            raise ActorConfigError(f"{a.name}: token must be at least {MIN_TOKEN_LENGTH} characters")
        if a.token in tokens:
            raise ActorConfigError(f"{a.name}: every actor needs its own token")
        tokens.add(a.token)
    agents = [a.priority for a in actors if a.role == "agent"]
    supervisors = [a.priority for a in actors if a.role == "supervisor"]
    if agents and supervisors and max(agents) >= min(supervisors):
        raise ActorConfigError(f"every agent must rank below every supervisor (agent {max(agents)} >= "
                               f"supervisor {min(supervisors)})")


def load_actors(path: str | os.PathLike[str], env: Mapping[str, str] | None = None,
                controller_token: str | None = None) -> ActorRegistry:
    import yaml  # only needed when a file is used

    env = os.environ if env is None else env
    raw = yaml.safe_load(Path(path).read_text()) or {}
    entries = raw.get("actors") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        raise ActorConfigError(f"{path}: expected a top-level 'actors:' list")
    actors = []
    for i, e in enumerate(entries):
        if not isinstance(e, dict):
            raise ActorConfigError(f"{path}: actor {i + 1} is not a mapping")
        unknown = set(e) - {"name", "role", "priority", "token_env"}
        if unknown:
            raise ActorConfigError(f"{path}: actor {e.get('name', i + 1)}: unknown keys {sorted(unknown)} "
                                   "(tokens go into environment variables, named by token_env)")
        name, role, var = str(e.get("name", "")), str(e.get("role", "")), str(e.get("token_env", ""))
        if not var:
            raise ActorConfigError(f"{path}: actor {name}: token_env is required")
        token = env.get(var, "").strip()
        if not token:
            raise ActorConfigError(f"{path}: actor {name}: environment variable {var} is not set")
        if controller_token and hmac.compare_digest(token, controller_token):
            raise ActorConfigError(f"{path}: actor {name}: must not use the controller token")
        priority = e.get("priority")
        if role != "killswitch" and priority is None:
            priority = PRIORITY["agent" if role == "agent" else "human"]
        actors.append(Actor(name, role, priority, token))
    return ActorRegistry(actors)


def actors_from_env(env: Mapping[str, str] | None = None, controller_token: str | None = None) -> ActorRegistry:
    """The pre-file setup: AGENT_TOKEN (falls back to the controller token), SUPERVISOR_TOKEN, KILLSWITCH_TOKEN."""
    env = os.environ if env is None else env
    warnings = []
    agent = env.get("AGENT_TOKEN", "").strip()
    if not agent and controller_token:
        agent = controller_token
        warnings.append("AGENT_TOKEN not set: the agent uses the controller token and could bypass the layer")
    actors = [Actor("agent", "agent", PRIORITY["agent"], agent)]
    if env.get("SUPERVISOR_TOKEN", "").strip():
        actors.append(Actor("supervisor", "supervisor", PRIORITY["human"], env["SUPERVISOR_TOKEN"].strip()))
    if env.get("KILLSWITCH_TOKEN", "").strip():
        actors.append(Actor("killswitch", "killswitch", None, env["KILLSWITCH_TOKEN"].strip()))
    return ActorRegistry(actors, warnings)
