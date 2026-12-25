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
"""What every analyzer gives the code stations: its rules, a recompute check and an outcome measure.

An analyzer covers one kind of bottleneck. The findings themselves come from a station outside the
backend: a skill run by an agent, or a family's rules as code, reads the evidence file and reports
findings in the shape ``contract.py`` describes. What lives here is the part that must not be left
to an agent: how to recompute a finding's numbers and group from the evidence, and how to measure
what a fix saved.
"""

from __future__ import annotations

from typing import Any, Dict, List, NamedTuple, Optional


class RuleIndex:
    """An analyzer family's rules and thresholds, read from its JSON rule index."""

    def __init__(self, data: Dict[str, Any]):
        self.family: str = data["family"]
        self.version: str = data["version"]
        self.groups: Dict[str, str] = data["groups"]
        self.rules: Dict[str, Dict[str, Any]] = data["rules"]
        # Thresholds of the family as a whole, such as how many traces a surface needs.
        self.thresholds: Dict[str, float] = data.get("thresholds", {})
        # What CPU is spent on, whatever the service: the names a finding may put in ``category``.
        self.cost_categories: Dict[str, str] = data.get("cost_categories", {})
        # What else has to hold before a rule applies: by name, with a title and the evidence that answers it.
        self.factors: Dict[str, Dict[str, Any]] = data.get("factors", {})
        self.cost_category_factors: Dict[str, List[str]] = data.get("cost_category_factors", {})
        self.usd_tolerance: float = data.get("recompute", {}).get("usd_tolerance", 1)
        self.ms_tolerance: float = data.get("recompute", {}).get("ms_tolerance", 0.05)

    def threshold(self, rule_id: str, name: str) -> float:
        return self.rules[rule_id]["thresholds"][name]

    def group_of(self, rule_id: str) -> str:
        return rule_id.split(".", 1)[0]

    def factors_of(self, rule_ids: List[str], category: Optional[str] = None) -> List[str]:
        """The factors a finding has to answer: those of every rule it cites, and those of its cost category."""
        wanted: List[str] = []
        for rule_id in rule_ids:
            wanted += (self.rules.get(rule_id) or {}).get("factors") or []
        if category is not None:
            wanted += self.cost_category_factors.get(category) or []
        return list(dict.fromkeys(wanted))


class Check(NamedTuple):
    """The recompute check's result for one finding."""

    problems: List[str]  # empty when the finding matches the evidence
    recomputed: Dict[str, Any]  # what code computed from the evidence, kept on the ledger row


class Analyzer:
    group = ""

    def __init__(self, index: RuleIndex):
        self.index = index
        self.family = index.family
        self.name = f"{index.family}/{self.group}"
        self.title = index.groups[self.group]

    def check(self, finding: Dict[str, Any], bundle: Dict[str, Any]) -> Check:
        """Recompute the finding's group and numbers from the evidence file."""
        raise NotImplementedError

    def measure(
        self, finding: Dict[str, Any], before: Dict[str, Any], after: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """What the fix saved, from the evidence before it and after it. None when that cannot be told."""
        return None
