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
"""The analyzers the code stations know: family -> group -> analyzer.

To add an analyzer, give it a rule index and a class with ``check`` (and ``measure`` when a fix can
be measured from two evidence files), and register its family here. A finding from a family or a
group that is not registered cannot be recomputed, so it never reaches a person.
"""

from functools import lru_cache
from typing import Any, Callable, Dict, List, Optional

from backend.opportunities.analyzers import serving_headroom, serving_headroom_findings
from backend.opportunities.analyzers.base import Analyzer


@lru_cache(maxsize=1)
def registry() -> Dict[str, Dict[str, Analyzer]]:
    return {serving_headroom.FAMILY: serving_headroom.analyzers()}


def get_analyzer(family: str, group: str) -> Optional[Analyzer]:
    return registry().get(family, {}).get(group)


def by_name(name: str) -> Optional[Analyzer]:
    """Look an analyzer up by the name stored on a ledger row, for example serving-headroom/G1."""
    family, _, group = name.partition("/")
    return get_analyzer(family, group)


# How each family adds its findings up, for checking the totals an analyzer reports.
_TOTALS: Dict[str, Callable[[List[Dict[str, Any]]], Dict[str, Dict[str, int]]]] = {
    serving_headroom.FAMILY: serving_headroom.totals,
}


def family_totals(family: str, findings: List[Dict[str, Any]]) -> Optional[Dict[str, Dict[str, int]]]:
    add_up = _TOTALS.get(family)
    return add_up(findings) if add_up else None


# The families whose rules also run as code: the findings the thresholds decide from the evidence alone.
_RULES_AS_CODE: Dict[str, Callable[..., Dict[str, Any]]] = {
    serving_headroom.FAMILY: serving_headroom_findings.report,
}


def rules_as_code(family: str) -> Optional[Callable[..., Dict[str, Any]]]:
    return _RULES_AS_CODE.get(family)
