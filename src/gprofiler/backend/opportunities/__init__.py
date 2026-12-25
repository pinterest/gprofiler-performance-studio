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
"""Efficiency opportunities: analyzers propose, code and a verifier check, people vet, tickets follow.

The stations share one thing, the ledger (``ledger.py``). Each station reads rows in one status and
writes its result back:

    1 bundle builder   outside this package   one evidence file per run
    2 analyzers        outside this package   findings, through ``pipeline.ingest_run``
    3 recompute check  ``recompute.py``       proposed -> checked | not_concluded | does_not_apply | check_failed
    4 verifier agent   outside this package   checked -> verified, through ``pipeline.record_verification``
    5 confidence gate  ``gate.py``            verified -> gated (waits for an expert) | accepted | refuted
    6 ticket workflow  ``tickets.py``         accepted -> ticketed
    7 fix check        ``followup.py``        ticketed -> fixed, once the ticket closes and a new run is in
    8 outcome measure  ``followup.py``        fixed -> measured

``pipeline.py`` wires the code stations to the ledger and holds the actions people take in the UI.
See docs/EFFICIENCY_OPPORTUNITIES.md.
"""
