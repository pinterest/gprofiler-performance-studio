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
"""The policy file: what it may say, and what happens when it cannot be read."""

import json
import os

import pytest
from backend.opportunities import analyzers
from backend.opportunities.policy import DEFAULT_POLICY_PATH, L0, PolicyError, load_policy, parse_policy
from opportunity_support import policy_data

VETTED = {"status": "vetted", "vetted_by": "expert-a"}


@pytest.mark.parametrize(
    "change, message",
    [
        ({"default_level": "L1"}, "default_level"),  # would promote rules nobody has looked at
        ({"rules": {"serving-headroom": {"G1.1": {"level": "L1"}}}}, "only a vetted rule"),
        ({"rules": {"serving-headroom": {"G1.1": {"status": "vetted", "level": "L1"}}}}, "names the expert"),
        ({"rules": {"serving-headroom": {"G1.1": {**VETTED, "level": "L2"}}}}, "L2"),
        ({"min_confidence_for_ticket": 80}, "from 0 to 1"),
        ({"l1": None}, "l1"),
        ({"experts": "everyone"}, "experts"),
    ],
)
def test_a_policy_that_would_loosen_the_gate_by_mistake_is_refused(change, message):
    with pytest.raises(PolicyError, match=message):
        parse_policy(policy_data(**change))


def test_the_policy_that_ships_keeps_every_rule_at_expert_review():
    policy = load_policy(DEFAULT_POLICY_PATH)

    family = analyzers.registry()["serving-headroom"]
    rule_ids = {rule_id for analyzer in family.values() for rule_id in analyzer.index.rules}
    assert len(rule_ids) == 26
    assert {policy.rule("serving-headroom", rule_id).level for rule_id in rule_ids} == {L0}
    assert not policy.all_vetted("serving-headroom", sorted(rule_ids))


def test_an_edit_to_the_policy_file_is_picked_up_and_a_broken_one_stops_the_gate(tmp_path):
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(policy_data()))
    assert load_policy(str(path)).weekly_ticket_cap_per_owner == 5

    path.write_text(json.dumps(policy_data(weekly_ticket_cap_per_owner=1)))
    os.utime(path, (1, 1))  # make sure the change shows in the file's time whatever the clock's grain
    assert load_policy(str(path)).weekly_ticket_cap_per_owner == 1

    path.write_text("{ not json")
    os.utime(path, (2, 2))
    with pytest.raises(PolicyError, match="not valid JSON"):
        load_policy(str(path))
    with pytest.raises(PolicyError, match="cannot read"):
        load_policy(str(tmp_path / "missing.json"))
