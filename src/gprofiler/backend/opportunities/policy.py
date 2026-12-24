#
# Copyright (C) 2023 Intel Corporation
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
"""The policy file: how far each rule may go, and who may vet.

Efficiency experts own this file and change it through review. No agent and no station writes it.
A rule starts at L0, where every finding waits for an expert. Setting a rule to L1 here is necessary
for its findings to get a ticket without waiting, but not enough: the rule also needs a record of
expert verdicts (see ``gate.py``).

    {
      "default_level": "L0",
      "rules": {"serving-headroom": {"G1.1": {"status": "vetted", "vetted_by": "someone", "level": "L1"}}},
      "min_confidence_for_ticket": 0.8,
      "l1": {"min_verdicts": 10, "min_accept_rate": 0.9, "expert_sample_pct": 20},
      "reraise_size_change_pct": 25,
      "weekly_ticket_cap_per_owner": 5,
      "experts": [],
      "leaders": []
    }

``experts`` and ``leaders`` name who may vet and who may prioritize. An empty list lets anyone who
can reach the page do it.
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

L0 = "L0"  # every finding waits for an efficiency expert
L1 = "L1"  # findings that clear the gate get a ticket without waiting; experts review a sample
LEVELS = (L0, L1)

DRAFT = "draft"
VETTED = "vetted"

DEFAULT_POLICY_PATH = os.path.join(os.path.dirname(__file__), "default_policy.json")


class PolicyError(ValueError):
    """The policy file cannot be used. The gate stops until it is fixed; it never guesses a level."""


class RulePolicy(NamedTuple):
    status: str = DRAFT
    level: str = L0
    vetted_by: Optional[str] = None


class Policy(NamedTuple):
    default_level: str
    rules: Dict[Tuple[str, str], RulePolicy]
    min_confidence_for_ticket: float
    l1_min_verdicts: int
    l1_min_accept_rate: float
    l1_expert_sample_pct: float
    reraise_size_change_pct: float
    weekly_ticket_cap_per_owner: int
    experts: Tuple[str, ...]
    leaders: Tuple[str, ...]

    def rule(self, family: str, rule_id: str) -> RulePolicy:
        return self.rules.get((family, rule_id), RulePolicy(level=self.default_level))

    def all_vetted(self, family: str, rule_ids: List[str]) -> bool:
        return all(self.rule(family, r).status == VETTED for r in rule_ids)


def _fraction(data: Dict[str, Any], name: str, where: str) -> float:
    value = data.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        raise PolicyError(f"{where}{name}: must be a number from 0 to 1")
    return float(value)


def _percent(data: Dict[str, Any], name: str, where: str) -> float:
    value = data.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100:
        raise PolicyError(f"{where}{name}: must be a number from 0 to 100")
    return float(value)


def _count(data: Dict[str, Any], name: str, where: str) -> int:
    value = data.get(name)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise PolicyError(f"{where}{name}: must be a whole number that is not negative")
    return value


def _names(data: Dict[str, Any], name: str) -> Tuple[str, ...]:
    value = data.get(name, [])
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise PolicyError(f"{name}: must be a list of names")
    return tuple(v.strip() for v in value)


def parse_policy(data: Any) -> Policy:
    if not isinstance(data, dict):
        raise PolicyError("the policy file must be a JSON object")
    # L1 is opted into per rule. A default of L1 would promote rules nobody has looked at.
    if data.get("default_level") != L0:
        raise PolicyError("default_level: must be L0; a rule moves to L1 by name")

    rules: Dict[Tuple[str, str], RulePolicy] = {}
    families = data.get("rules", {})
    if not isinstance(families, dict):
        raise PolicyError("rules: must map an analyzer family to its rules")
    for family, family_rules in families.items():
        if not isinstance(family_rules, dict):
            raise PolicyError(f"rules.{family}: must map rule ids to settings")
        for rule_id, entry in family_rules.items():
            where = f"rules.{family}.{rule_id}"
            if not isinstance(entry, dict):
                raise PolicyError(f"{where}: must be an object")
            status, level, vetted_by = entry.get("status", DRAFT), entry.get("level", L0), entry.get("vetted_by")
            if status not in (DRAFT, VETTED):
                raise PolicyError(f"{where}.status: must be draft or vetted")
            if level not in LEVELS:
                raise PolicyError(f"{where}.level: must be one of {', '.join(LEVELS)}; proposed fixes (L2) come later")
            if status == VETTED and not (isinstance(vetted_by, str) and vetted_by.strip()):
                raise PolicyError(f"{where}.vetted_by: a vetted rule names the expert who vetted it")
            if level == L1 and status != VETTED:
                raise PolicyError(f"{where}: only a vetted rule can be at L1")
            rules[(family, rule_id)] = RulePolicy(status=status, level=level, vetted_by=vetted_by)

    l1 = data.get("l1")
    if not isinstance(l1, dict):
        raise PolicyError("l1: required")
    return Policy(
        default_level=L0,
        rules=rules,
        min_confidence_for_ticket=_fraction(data, "min_confidence_for_ticket", ""),
        l1_min_verdicts=_count(l1, "min_verdicts", "l1."),
        l1_min_accept_rate=_fraction(l1, "min_accept_rate", "l1."),
        l1_expert_sample_pct=_percent(l1, "expert_sample_pct", "l1."),
        reraise_size_change_pct=_percent(data, "reraise_size_change_pct", ""),
        weekly_ticket_cap_per_owner=_count(data, "weekly_ticket_cap_per_owner", ""),
        experts=_names(data, "experts"),
        leaders=_names(data, "leaders"),
    )


_cache: Dict[str, Tuple[float, Policy]] = {}


def load_policy(path: Optional[str] = None) -> Policy:
    """Read the policy file, again whenever it changes on disk, so an edit needs no restart."""
    path = path or DEFAULT_POLICY_PATH
    try:
        modified = os.path.getmtime(path)
        cached = _cache.get(path)
        if cached and cached[0] == modified:
            return cached[1]
        with open(path, "r") as f:
            policy = parse_policy(json.load(f))
    except OSError as e:
        raise PolicyError(f"cannot read the policy file {path}: {e.strerror}")
    except json.JSONDecodeError as e:
        raise PolicyError(f"the policy file {path} is not valid JSON: {e}")
    _cache[path] = (modified, policy)
    return policy
