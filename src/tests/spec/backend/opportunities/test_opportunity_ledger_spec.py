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
"""The ledger contract, against the in-memory ledger the fast tests use."""

import opportunity_ledger_contract as contract
import pytest


@pytest.mark.parametrize("case", contract.CASES, ids=lambda case: case.__name__)
def test_in_memory_ledger(case, book, clock):
    case(book, lambda seconds: clock.advance(seconds=seconds))
