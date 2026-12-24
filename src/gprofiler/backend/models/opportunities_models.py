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
"""Request bodies of the efficiency opportunity API.

Field names are snake_case on the wire, the same as the evidence file and the findings the
analyzers write. ``actor`` is read only when no user header is configured (see
``OPPORTUNITY_USER_HEADER``).
"""

from typing import Any, Dict, List, Optional

from pydantic import BaseModel


class RunRequest(BaseModel):
    """One analysis run: the evidence file and what an analyzer family reported from it."""

    run_id: Optional[str] = None
    analyzer: Dict[str, Any]
    scope: str = "all"
    bundle: Dict[str, Any]
    result: Dict[str, Any]
    actor: Optional[str] = None


class VerificationRequest(BaseModel):
    run_id: str
    verdict: str
    confidence: float
    note: str
    conflicts_with: List[str] = []
    actor: Optional[str] = None


class PriorityRequest(BaseModel):
    priority: Optional[str] = None
    note: Optional[str] = None
    actor: Optional[str] = None


class VerdictRequest(BaseModel):
    run_id: str
    verdict: str
    reason: Optional[str] = None
    actor: Optional[str] = None


class DeclineRequest(BaseModel):
    reason: str
    actor: Optional[str] = None
