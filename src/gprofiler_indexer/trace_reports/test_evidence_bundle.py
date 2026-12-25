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
"""Offline tests for evidence_bundle.py: python3 -m unittest test_evidence_bundle (from this directory).

Every name and number here is made up. The fixtures are also what the backend's contract test builds
its bundle from (tests/spec/backend/opportunities/test_opportunity_bundle_builder_spec.py).
"""

import datetime as dt
import json
import os
import tempfile
import unittest
from unittest import mock

import evidence_bundle as eb
import trace_flame as tf

T0 = 1_762_500_000_000_000  # us
NOW = dt.datetime(2026, 12, 24, 12, 0, tzinfo=dt.timezone.utc)


def setUpModule():
    quiet = mock.patch.object(eb, "log", lambda message: None)  # progress lines are for the command line
    quiet.start()
    unittest.addModuleCleanup(quiet.stop)


def span(sid, parent, kind, service, name, start_ms, dur_ms, remote=None, trace="t1", **tags):
    s = {
        "traceId": trace,
        "id": sid,
        "kind": kind,
        "name": name,
        "localEndpoint": {"serviceName": service},
        "timestamp": T0 + start_ms * 1000,
        "duration": dur_ms * 1000,
        "tags": tags,
    }
    if parent:
        s["parentId"] = parent
    if remote:
        s["remoteEndpoint"] = {"serviceName": remote}
    return s


def call(sid, parent, caller, callee, cluster, op, start_ms, dur_ms, trace="t1"):
    """A traced call: the caller's client span and the callee's server span, which share an id."""
    return [
        span(sid, parent, "CLIENT", caller, op, start_ms, dur_ms, trace=trace),
        span(sid, parent, "SERVER", callee, op, start_ms + 1, dur_ms - 2, trace=trace, server_host_type=cluster),
    ]


# One request of 100 ms into feed-api-prod:
#   0-10   its own work
#   10-40  waits on ranker-prod (traced), which spends 20 of its 28 ms reading a cache
#   40-60  waits on a payment provider outside the fleet
#   60-80  waits on search-prod, one of our clusters that does not trace
#   80-100 its own work
def feed_trace(trace="t1"):
    return [
        span("a", None, "SERVER", "feed-api", "/home", 0, 100, trace=trace, server_host_type="feed-api-prod"),
        *call("b", "a", "feed-api", "ranker", "ranker-prod", "rank", 10, 30, trace=trace),
        span("c", "b", "CLIENT", "ranker", "get", 15, 20, remote="memcache", trace=trace, **{"cache.pool": "features"}),
        span("d", "a", "CLIENT", "feed-api", "charge", 40, 20, remote="payments.example.com", trace=trace),
        span("e", "a", "CLIENT", "feed-api", "query", 60, 20, remote="search", trace=trace),
    ]


# A request to another endpoint: not the surface.
def other_trace(trace="t3"):
    return [span("a", None, "SERVER", "feed-api", "/inbox", 0, 70, trace=trace, server_host_type="feed-api-prod")]


# A request of 50 ms that never leaves feed-api-prod.
def quiet_trace(trace="t2"):
    return [span("a", None, "SERVER", "feed-api", "/home", 0, 50, trace=trace, server_host_type="feed-api-prod")]


PROFILE = {
    "name": "all",
    "value": 10_000,
    "children": [
        {
            "name": "com/example/feed/FeedHandler.handle(FeedHandler.java)",
            "value": 7_000,
            "children": [
                {
                    "name": "com/fasterxml/jackson/databind/ObjectMapper.writeValue(ObjectMapper.java)",
                    "value": 3_000,
                    "children": [
                        {"name": "java/lang/String.getBytes(String.java)", "value": 1_000},
                        # Application code called back from the serializer is the application's again.
                        {"name": "com/example/feed/Item.getTitle(Item.java)", "value": 500},
                    ],
                },
                {"name": "java/util/zip/Deflater.deflate(Deflater.java)", "value": 1_500},
            ],
        },
        {"name": "io/netty/channel/nio/NioEventLoop.run(NioEventLoop.java)", "value": 2_000},
        {"name": "java/lang/Thread.sleep(Thread.java)", "value": 1_000},
    ],
}

# A service that does its own work on the event loop: 800 of 1,000 samples under the loop, 400 of them its handler's.
ON_A_LOOP = {
    "name": "all",
    "value": 1_000,
    "children": [
        {
            "name": "io/netty/channel/nio/NioEventLoop.run(NioEventLoop.java)",
            "value": 800,
            "children": [
                {"name": "io/netty/channel/AbstractChannel.read(AbstractChannel.java)", "value": 200},
                {
                    "name": "com/example/feed/FeedHandler.handle(FeedHandler.java)",
                    "value": 400,
                    "children": [
                        {
                            "name": "com/fasterxml/jackson/databind/ObjectMapper.writeValue(ObjectMapper.java)",
                            "value": 300,
                        }
                    ],
                },
            ],
        },
        {
            "name": "java/lang/Thread.run(Thread.java)",
            "value": 200,
            "children": [{"name": "com/example/feed/Refresh.run(Refresh.java)", "value": 200}],
        },
    ],
}

CONFIG = {
    "trace_store": {"url": "http://trace-store.invalid", "cluster_tag": "server_host_type"},
    "client": {"services": ["web"], "root_prefix": "timing/"},
    "profile_source": {"url": "http://profiles.invalid"},
    "studio_url": "https://studio.example.com",
    "frames": {"app_prefixes": ["com/example/"]},
    "proxy_overrides": {"ranker-prod": "ranker-canary"},
    "evidence": {
        "surfaces": [{"name": "home", "service": "feed-api", "op": "/home", "traces": 2}],
        "clusters": ["batch-prod"],
        "aliases": {"feed-api-prod": "feed-api"},
        "untraced_callees": [
            {"remote": "^memcache$", "tag": "cache.pool", "kind": "storage", "callee": "memcache:{tag}"},
            {"remote": r"\.example\.com$", "kind": "outside", "callee": "{remote}"},
            {"remote": "^search$", "kind": "cluster", "callee": "search-prod"},
        ],
    },
}


def write_config(folder, **evidence):
    config = json.loads(json.dumps(CONFIG))
    config["evidence"].update(evidence)
    path = os.path.join(folder, "config.json")
    with open(path, "w") as f:
        json.dump(config, f)
    return path


def load(folder, **evidence):
    path = write_config(folder, **evidence)
    return tf.Config(path), eb.Evidence(path)


class FakeES:
    """A trace store that holds the given traces and hands out their ids as the sample."""

    def __init__(self, traces):
        self.traces = traces

    def window_indices(self, date, hours):
        return "spans"

    def search(self, index, body):
        return {"hits": {"hits": [{"_source": {"traceId": t}} for t in self.traces]}}

    def trace(self, trace_id, date):
        if trace_id not in self.traces:
            raise LookupError(trace_id)
        return [dict(s) for s in self.traces[trace_id]]


class FakeProfiles:
    def __init__(self, trees):
        self.trees = trees
        self.asked = []

    def services_with_data(self):
        return list(self.trees)

    def flamegraph(self, service, s, e):
        self.asked.append(service)
        tree = self.trees[service]
        if isinstance(tree, Exception):
            raise tree
        return tree


def registry_with(profiles):
    registry = eb.Registry()
    registry.profile_source("studio_api", lambda options, ctx: profiles)
    return registry


TABLE = {
    "clusters": {
        "feed-api-prod": {
            "owner": "home-feed-team",
            "utilization": {
                "cpu_avg_pct": 34,
                "cpu_p95_pct": 41,
                "hosts": 100,
                "instance_mix": {"m1.large": 3, "m1.xlarge": 1},
                "instance_types": ["m1.large", "m1.xlarge"],
            },
            "autoscaler": {"cpu_band_pct": [40, 60], "min_replicas": 50},
        },
        "ranker-prod": {"utilization": {"cpu_avg_pct": 30, "cpu_p95_pct": 38, "hosts": 10, "usd_per_year": 500_000}},
        "not-in-the-bundle": {"owner": "nobody"},
    },
    "rates_usd_per_hour": {"m1.large": 0.1, "m1.xlarge": 0.2},
}


def built(folder, traces=None, profiles=None, table=TABLE, **evidence):
    """A bundle from the fixtures: two sampled traces, one profiled cluster, one table of cluster facts."""
    with open(os.path.join(folder, "facts.json"), "w") as f:
        json.dump(table, f)
    evidence.setdefault("sources", [{"type": "table", "path": "facts.json"}])
    cfg, evidence_cfg = load(folder, **evidence)
    es = FakeES(traces if traces is not None else {"t1": feed_trace("t1"), "t2": quiet_trace("t2")})
    profiles = profiles or FakeProfiles({"feed-api": PROFILE})
    return eb.build(cfg, evidence_cfg, es, registry_with(profiles), folder, now=NOW)


def held(own=0, call_gap=0, outside=0, storage=0, untraced=0):
    """What a cluster did while it held the path, in ms."""
    kinds = {"own": own, "call_gap": call_gap, "outside": outside, "storage": storage, "untraced": untraced}
    return {kind: value * 1000 for kind, value in kinds.items()}


class Traces(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg, self.evidence = load(self.tmp.name)
        self.spec = self.evidence.surfaces[0]

    def analyze(self, spans, spec=None):
        return eb.analyze_trace(spans, self.cfg, self.evidence, spec or self.spec)

    def test_each_piece_of_the_path_goes_to_the_cluster_that_holds_it(self):
        t = self.analyze(feed_trace())

        self.assertEqual(t["total_us"], 100_000)  # the backend root span
        # feed-api: 10 + 20 of its own, 20 on the outside party, and the 2 ms of the ranker call that
        # the ranker's server span does not cover.
        self.assertEqual(t["held"]["feed-api-prod"], held(own=30, call_gap=2, outside=20))
        # ranker: 28 ms in its server span, 20 of them waiting on the cache.
        self.assertEqual(t["held"]["ranker-prod"], held(own=8, storage=20))
        # search-prod has no server span: the wait counts for it, not for its caller.
        self.assertEqual(t["client_only"], {"search-prod": {"wait_us": 20_000, "calls": 1}})
        self.assertEqual(dict(t["parties"]["feed-api-prod"]), {"payments.example.com": 20_000})
        accounted = sum(sum(h.values()) for h in t["held"].values()) + t["client_only"]["search-prod"]["wait_us"]
        self.assertEqual(accounted, t["total_us"])

    def test_calls_are_named_by_what_the_other_end_is(self):
        calls = self.analyze(feed_trace())["calls"]

        self.assertEqual(
            sorted(calls),
            [
                ("feed-api-prod", "payments.example.com", "charge", "outside"),
                ("feed-api-prod", "ranker-prod", "rank", "traced"),
                ("feed-api-prod", "search-prod", "query", "cluster"),
                ("ranker-prod", "memcache:features", "get", "storage"),
            ],
        )
        rank = calls[("feed-api-prod", "ranker-prod", "rank", "traced")]
        self.assertEqual((rank["calls"], rank["rounds"], rank["path_us"]), (1, 1, 30_000))
        self.assertEqual((rank["client_us"], rank["server_us"]), ([30_000], [28_000]))

    def test_a_call_without_a_rule_is_untraced_and_stays_with_its_caller(self):
        spans = [
            span("a", None, "SERVER", "feed-api", "/home", 0, 100, server_host_type="feed-api-prod"),
            span("b", "a", "CLIENT", "feed-api", "lookup", 10, 40, remote="mystery"),
        ]

        t = self.analyze(spans)

        self.assertEqual(t["held"]["feed-api-prod"]["untraced"], 40_000)
        self.assertIn(("feed-api-prod", "mystery", "lookup", "untraced"), t["calls"])

    def test_a_step_inside_the_process_recorded_as_a_client_span_is_the_clusters_own_work(self):
        _, evidence = load(self.tmp.name, untraced_callees=[{"name": r"^com\.example\.", "kind": "own"}])
        spans = [
            span("a", None, "SERVER", "feed-api", "/home", 0, 100, server_host_type="feed-api-prod"),
            span("b", "a", "CLIENT", "feed-api", "com.example.feed.BlendNode", 10, 60),
        ]

        t = eb.analyze_trace(spans, self.cfg, evidence, self.spec)

        self.assertEqual(t["held"], {"feed-api-prod": held(own=100)})
        self.assertEqual(t["calls"], {})

    def test_a_step_recorded_beside_the_call_it_waits_for_does_not_hide_the_call(self):
        # Some tracers record a step and the call it makes side by side, both under the server span.
        _, evidence = load(self.tmp.name, untraced_callees=[{"name": r"^com\.example\.", "kind": "own"}])
        spans = [
            span("a", None, "SERVER", "feed-api", "/home", 0, 100, server_host_type="feed-api-prod"),
            span("s", "a", "CLIENT", "feed-api", "com.example.feed.AdsNode", 10, 61),  # ends after the call
        ]
        spans += call("b", "a", "feed-api", "ads", "ads-prod", "pick", 11, 59)

        t = eb.analyze_trace(spans, self.cfg, evidence, self.spec)

        self.assertEqual(t["held"]["ads-prod"], held(own=57))
        self.assertEqual(t["held"]["feed-api-prod"], held(own=41, call_gap=2))

    def test_the_window_is_in_server_time_when_a_client_clock_is_off(self):
        day = 24 * 3600 * 1000
        spans = [
            span("x", None, "CLIENT", "web", "fetch", -2 * day, 120),  # a browser whose clock is two days behind
            span("x", None, "SERVER", "feed-api", "/home", 0, 100, server_host_type="feed-api-prod"),
        ]

        self.assertEqual(self.analyze(spans)["start_us"], T0)

    def test_sequential_calls_are_rounds_and_parallel_calls_are_one_round(self):
        spans = [span("a", None, "SERVER", "feed-api", "/home", 0, 100, server_host_type="feed-api-prod")]
        for i in range(3):  # one after the other
            spans += call(f"s{i}", "a", "feed-api", "store", "store-prod", "get", 10 * i, 8)
        for i in range(4):  # all at once
            spans += call(f"p{i}", "a", "feed-api", "ranker", "ranker-prod", "rank", 40, 20 + i)

        calls = self.analyze(spans)["calls"]

        store = calls[("feed-api-prod", "store-prod", "get", "traced")]
        self.assertEqual(
            (store["calls"], store["rounds"], store["group_us"], store["longest_round_us"]), (3, 3, 28_000, 8_000)
        )
        rank = calls[("feed-api-prod", "ranker-prod", "rank", "traced")]
        self.assertEqual((rank["calls"], rank["rounds"], rank["longest_round_us"]), (4, 1, 23_000))

    def test_the_callee_that_answers_last_gates_a_fan_out(self):
        spans = [span("a", None, "SERVER", "feed-api", "/home", 0, 100, server_host_type="feed-api-prod")]
        spans += call("f", "a", "feed-api", "ads", "ads-prod", "pick", 10, 20)
        spans += call("s", "a", "feed-api", "ranker", "ranker-prod", "rank", 10, 60)
        spans += call("l", "a", "feed-api", "store", "store-prod", "get", 80, 10)  # alone: no fan-out

        calls = self.analyze(spans)["calls"]

        flags = {key[1]: (c["fans_out"], c["gates"]) for key, c in calls.items()}
        self.assertEqual(flags, {"ads-prod": (True, False), "ranker-prod": (True, True), "store-prod": (False, False)})

    def test_work_that_outlives_the_request_is_not_on_the_path(self):
        spans = [span("a", None, "SERVER", "feed-api", "/home", 0, 100, server_host_type="feed-api-prod")]
        spans += call("b", "a", "feed-api", "audit", "audit-prod", "log", 90, 200)  # fired and not awaited

        t = self.analyze(spans)

        self.assertEqual(t["held"], {"feed-api-prod": held(own=100)})
        self.assertEqual(t["slowest_us"]["audit-prod"], 198_000)  # seen, with no share of the path

    def test_a_request_lasts_as_long_as_the_work_of_its_process(self):
        # A server that closes its span when the first bytes go out and builds the rest after that.
        spans = [
            span("a", None, "SERVER", "feed-api", "/home", 0, 60, server_host_type="feed-api-prod"),
            span("h", "a", "LOCAL", "feed-api", "handler", 5, 95),
            span("e", "h", "LOCAL", "feed-api", "encode", 70, 30),
        ]
        spans += call("b", "h", "feed-api", "ranker", "ranker-prod", "rank", 10, 30)
        spans += call("c", "h", "feed-api", "audit", "audit-prod", "log", 95, 50)  # not waited for

        t = self.analyze(spans)

        self.assertEqual((t["span_us"], t["total_us"]), (60_000, 100_000))
        self.assertEqual(t["held"], {"feed-api-prod": held(own=70, call_gap=2), "ranker-prod": held(own=28)})

    def test_a_callee_counts_only_as_far_as_its_caller_waited(self):
        spans = [
            span("a", None, "SERVER", "feed-api", "/home", 0, 100, server_host_type="feed-api-prod"),
            # The caller gave up after 30 ms. The callee went on for 70. (A server span that sticks out
            # of its client span is taken for a clock that is off, and moved to the start of it.)
            span("b", "a", "CLIENT", "feed-api", "rank", 10, 30),
            span("b", "a", "SERVER", "ranker", "rank", 11, 70, server_host_type="ranker-prod"),
            # The callee's span closed after 10 ms. Its process was still at work when the caller got its answer.
            span("c", "a", "CLIENT", "feed-api", "pick", 50, 30),
            span("c", "a", "SERVER", "ads", "pick", 51, 10, server_host_type="ads-prod"),
            span("w", "c", "LOCAL", "ads", "write", 52, 60),
        ]

        t = self.analyze(spans)

        self.assertEqual(t["total_us"], 100_000)
        self.assertEqual(t["held"]["ranker-prod"], held(own=30))  # 10 to 40
        self.assertEqual(t["held"]["ads-prod"], held(own=29))  # 51 to 80
        self.assertEqual(t["held"]["feed-api-prod"], held(own=40, call_gap=1))

    def test_work_still_running_is_cut_off_and_a_call_still_out_is_left_out(self):
        spans = [
            span("a", None, "SERVER", "feed-api", "/home", 0, 100, server_host_type="feed-api-prod"),
            span("f", "a", "LOCAL", "feed-api", "fetch", 0, 50),  # still running when "build" starts
            span("g", "a", "LOCAL", "feed-api", "build", 40, 60),
            span("z", "g", "CLIENT", "feed-api", "ping", 70, 0, remote="mystery"),  # no length: holds nothing
        ]
        spans += call("b", "f", "feed-api", "ranker", "ranker-prod", "rank", 10, 20)  # back before "build" starts
        spans += call("c", "f", "feed-api", "store", "store-prod", "get", 30, 15)  # still out when "build" starts

        t = self.analyze(spans)

        self.assertEqual(t["held"], {"feed-api-prod": held(own=80, call_gap=2), "ranker-prod": held(own=18)})
        self.assertEqual(t["slowest_us"]["store-prod"], 13_000)

    def test_of_two_pieces_of_work_still_running_the_one_that_started_later_is_walked_first(self):
        # Both run to the end of the request. Walking only the first would lose the calls of the second.
        spans = [
            span("a", None, "SERVER", "feed-api", "/home", 0, 100, server_host_type="feed-api-prod"),
            span("f", "a", "LOCAL", "feed-api", "fetch", 0, 100),
            span("g", "a", "LOCAL", "feed-api", "build", 20, 80),
        ]
        spans += call("b", "f", "feed-api", "ranker", "ranker-prod", "rank", 5, 10)
        spans += call("c", "g", "feed-api", "store", "store-prod", "get", 30, 20)

        for order in (spans, spans[:1] + spans[2:3] + spans[1:2] + spans[3:]):
            t = self.analyze(order)

            self.assertEqual((t["held"]["ranker-prod"], t["held"]["store-prod"]), (held(own=8), held(own=18)))

    def test_a_callee_that_names_no_cluster_is_time_its_caller_waits(self):
        spans = [
            span("a", None, "SERVER", "feed-api", "/home", 0, 100, server_host_type="feed-api-prod"),
            span("b", "a", "CLIENT", "feed-api", "render", 10, 50),
            span("b", "a", "SERVER", "sidecar", "render", 11, 48),  # no cluster tag
            span("c", "b", "CLIENT", "sidecar", "get", 20, 10, remote="memcache", **{"cache.pool": "x"}),
        ]

        t = self.analyze(spans)

        self.assertEqual(t["held"], {"feed-api-prod": held(own=50, call_gap=2, untraced=48)})
        # What the unknown callee calls is not pinned on feed-api-prod.
        self.assertEqual(list(t["calls"]), [("feed-api-prod", "sidecar", "render", "untraced")])

    def test_a_client_root_enters_at_the_backend_request_it_names(self):
        # A page load makes several requests. Only the one the surface names is its request path.
        spans = [
            span("r", None, "CLIENT", "web", "timing/home_render", 0, 900),
            span("x", "r", "CLIENT", "web", "fetch", 10, 120),
            span("x", "r", "SERVER", "feed-api", "http", 15, 100, server_host_type="feed-api-prod", path="/home"),
            span("y", "r", "CLIENT", "web", "fetch", 10, 400),
            span("y", "r", "SERVER", "feed-api", "http", 15, 390, server_host_type="feed-api-prod", path="/inbox"),
        ]
        spans += call("z", "y", "feed-api", "users", "users-prod", "get", 20, 10)
        spec = {"name": "home", "root": "home_render", "platform": "web", "entry": {"tags": {"path": "/home"}}}

        t = self.analyze(spans, spec)

        self.assertEqual(t["entry"], {"cluster": "feed-api-prod", "service": "feed-api", "op": "http"})
        self.assertEqual(t["total_us"], 100_000)  # not the longer request, and no client or network time
        self.assertNotIn("users-prod", t["slowest_us"])  # called by another request of the page
        self.assertIsNone(self.analyze(spans, dict(spec, entry={"tags": {"path": "/search"}})))

    def test_a_surface_sampled_by_its_server_spans_enters_at_the_span_that_was_drawn(self):
        spans = [
            span("a", None, "SERVER", "feed-api", "/home", 0, 100, server_host_type="feed-api-prod"),
            span("b", None, "SERVER", "feed-api", "/home", 200, 40, server_host_type="feed-api-prod"),
        ]

        self.assertEqual(eb.analyze_trace(spans, self.cfg, self.evidence, self.spec, "b")["total_us"], 40_000)
        self.assertEqual(eb.analyze_trace(spans, self.cfg, self.evidence, self.spec)["total_us"], 100_000)

    def test_a_tag_that_carries_more_than_the_cluster_is_cut_back(self):
        _, evidence = load(self.tmp.name, cluster_rewrites=[{"match": "-[0-9a-f]{5}-[a-z0-9]{4}$", "to": ""}])
        spans = [span("a", None, "SERVER", "feed-api", "/home", 0, 100, server_host_type="feed-api-prod-7c9d4-x2kq")]
        spans += call("b", "a", "feed-api", "ranker", "ranker-prod-5f6b8-aaaa", "rank", 10, 20)
        spans += call("c", "a", "feed-api", "ranker", "ranker-prod-5f6b8-bbbb", "rank", 40, 20)

        t = eb.analyze_trace(spans, self.cfg, evidence, self.spec)

        self.assertEqual(sorted(t["held"]), ["feed-api-prod", "ranker-prod"])
        self.assertEqual(t["calls"][("feed-api-prod", "ranker-prod", "rank", "traced")]["calls"], 2)
        self.assertEqual(t["tags"]["ranker-prod"], ["ranker-prod-5f6b8-aaaa", "ranker-prod-5f6b8-bbbb"])

    def test_a_trace_without_the_surface_is_not_counted(self):
        spans = [span("a", None, "SERVER", "other", "/x", 0, 10, server_host_type="other-prod")]

        self.assertIsNone(self.analyze(spans))

    def test_rounds(self):
        self.assertEqual(eb.rounds_of([(0, 10), (5, 12), (12, 20), (30, 31)]), [(0, 12, 2), (12, 20, 1), (30, 31, 1)])
        self.assertEqual(eb.rounds_of([]), [])


class Clusters(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bundle = built(self.tmp.name)
        self.clusters = self.bundle["clusters"]

    def test_path_share_is_the_mean_over_every_trace_of_the_surface(self):
        # feed-api holds 52% of one trace and all of the other; ranker is absent from one, which counts as zero.
        self.assertEqual(self.clusters["feed-api-prod"]["path_share_pct"], {"home": 76.0})
        self.assertEqual(self.clusters["ranker-prod"]["path_share_pct"], {"home": 14.0})
        self.assertEqual(self.clusters["ranker-prod"]["traces_seen"], {"home": 1})
        self.assertEqual(self.bundle["surfaces"]["home"]["traces"], 2)

    def test_waits_are_a_share_of_the_time_the_cluster_holds(self):
        feed, ranker = self.clusters["feed-api-prod"], self.clusters["ranker-prod"]

        self.assertEqual((feed["outside_wait_pct"], feed["outside_party"]), (19.6, "payments.example.com"))  # 20 of 102
        self.assertEqual((ranker["storage_wait_pct"], ranker["outside_wait_pct"]), (71.4, 0.0))  # 20 of 28
        self.assertEqual(feed["slowest_call_ms"], 100.0)

    def test_a_cluster_seen_only_through_its_callers(self):
        search = self.clusters["search-prod"]

        self.assertEqual(search["traced"], "client_spans_only")
        self.assertEqual(search["caller_wait_pct"], {"home": 10.0})  # 20 of 100 ms in one trace of two
        self.assertEqual(search["calls_from_callers_per_request"], 0.5)
        self.assertIsNone(search["path_share_pct"])
        self.assertEqual(search["profile"]["status"], "none")

    def test_a_cluster_asked_for_that_no_trace_shows_is_absent(self):
        batch = self.clusters["batch-prod"]

        self.assertEqual((batch["traced"], batch["path_share_pct"]), ("absent", None))

    def test_calls_are_per_request_over_every_trace(self):
        calls = {(c["caller"], c["callee"]): c for c in self.bundle["calls"]}

        rank = calls[("feed-api-prod", "ranker-prod")]
        self.assertEqual((rank["surface"], rank["op"], rank["seen_in_traces"]), ("home", "rank", 1))
        self.assertEqual((rank["calls_per_request"], rank["path_share_pct"]), (0.5, 15.0))
        self.assertEqual((rank["rounds"], rank["client_ms"], rank["server_ms"]), (1.0, 30.0, 28.0))
        cache = calls[("ranker-prod", "memcache:features")]
        self.assertEqual((cache["storage_read"], cache["callee_traced"]), (True, False))
        self.assertTrue(calls[("feed-api-prod", "payments.example.com")]["outside_party"])
        self.assertEqual(self.bundle["calls"][0], rank)  # the largest share of the path first

    def test_names_the_backend_would_refuse_are_left_out_and_reported(self):
        hostile = "</script><img src=x onerror=alert(1)>"
        spans = feed_trace() + [span("h", "a", "SERVER", "x", "y", 5, 2, server_host_type=hostile)]

        with tempfile.TemporaryDirectory() as folder:
            bundle = built(folder, traces={"t1": spans})

        self.assertNotIn(hostile, bundle["clusters"])
        self.assertTrue(all(eb.CLUSTER_NAME.match(name) for name in bundle["clusters"]))
        self.assertIn("clusters: 1 names left out because the backend would not accept them", bundle["missing"])

    def test_too_few_traces_is_reported(self):
        with tempfile.TemporaryDirectory() as folder:
            bundle = built(folder, traces={"t1": feed_trace()})

        self.assertIn("traces: surface home: 1 usable traces of 2 wanted", bundle["missing"])

    def test_the_call_list_is_capped_and_says_so(self):
        with tempfile.TemporaryDirectory() as folder:
            bundle = built(folder, max_calls=2)

        self.assertEqual((len(bundle["calls"]), bundle["coverage"]["calls_left_out"]), (2, 2))


class Profiles(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg, self.evidence = load(self.tmp.name)
        self.window = (NOW - dt.timedelta(hours=1), NOW)

    def categories(self, tree, app=True):
        is_app = (lambda name: self.cfg.match_app(name) is not None) if app else None
        return eb.cpu_by_category(tree, self.evidence.categories, is_app)

    def test_samples_go_to_the_nearest_category_frame_and_application_code_ends_it(self):
        # serde: 1,500 of its own + 1,000 in String.getBytes under it; the 500 in Item.getTitle are the application's.
        self.assertEqual(self.categories(PROFILE), {"serde": 25.0, "rpc_framework": 20.0, "compression": 15.0})

    def test_without_application_patterns_only_the_category_frames_count(self):
        self.assertEqual(
            self.categories(PROFILE, app=False), {"rpc_framework": 20.0, "serde": 15.0, "compression": 15.0}
        )

    def test_a_category_inside_another_takes_over(self):
        tree = {
            "name": "all",
            "value": 1_000,
            "children": [
                {
                    "name": "io/netty/handler/codec/ByteToMessageDecoder.channelRead(ByteToMessageDecoder.java)",
                    "value": 1_000,
                    "children": [{"name": "io/netty/handler/ssl/SslHandler.unwrap(SslHandler.java)", "value": 600}],
                }
            ],
        }

        self.assertEqual(self.categories(tree), {"crypto": 60.0, "rpc_framework": 40.0})

    def test_a_very_deep_stack_is_walked(self):
        tree = leaf = {"name": "all", "value": 100, "children": []}
        for i in range(5_000):
            child = {"name": f"frame_{i}", "value": 100, "children": []}
            leaf["children"].append(child)
            leaf = child
        leaf["children"].append({"name": "malloc", "value": 40})

        self.assertEqual(self.categories(tree), {"allocation": 40.0})

    def test_what_a_source_left_out_of_the_tree_goes_to_no_category(self):
        tree = {
            "name": "all",
            "value": 1_000,
            "children": [
                {
                    "name": "io/netty/channel/nio/NioEventLoop.run(NioEventLoop.java)",
                    "value": 1_000,
                    "children": [
                        {"name": "io/netty/channel/AbstractChannel.write(AbstractChannel.java)", "value": 300},
                        {"name": "(cut off by the source)", "value": 600, "unresolved": True},
                    ],
                }
            ],
        }

        # 100 of its own and 300 under it. The 600 that were cut may be anything, so they are not the framework's.
        self.assertEqual(self.categories(tree), {"rpc_framework": 40.0})
        self.assertEqual(eb.unresolved_pct(tree), 60.0)
        self.assertEqual(eb.unresolved_pct(PROFILE), 0.0)
        entry, _ = self.profile("feed-api-prod", {"feed-api": tree})
        self.assertEqual((entry["status"], entry["unresolved_pct"]), ("ok", 60.0))

    def test_categories_can_be_replaced_dropped_and_added(self):
        categories = dict(eb.compile_categories({"serde": ["MyCodec"], "gc": None, "allocation": ["my_alloc"]}))

        self.assertTrue(categories["serde"].search("com/example/MyCodec.encode"))
        self.assertFalse(categories["serde"].search("com/fasterxml/jackson/databind/ObjectMapper.writeValue"))
        self.assertNotIn("gc", categories)
        with self.assertRaises(ValueError):
            eb.compile_categories({"Not A Slug": ["x"]})

    def test_a_deployment_adds_its_own_patterns_and_keeps_the_starter_ones(self):
        categories = dict(eb.compile_categories({}, {"serde": ["com/example/codec/"]}))

        self.assertTrue(categories["serde"].search("com/example/codec/RowCodec.encode"))
        self.assertTrue(categories["serde"].search("com/fasterxml/jackson/databind/ObjectMapper.writeValue"))
        with self.assertRaisesRegex(ValueError, "no category gc, serdes to add to"):
            eb.compile_categories({"gc": None}, {"gc": ["x"], "serdes": ["x"]})

    def test_the_starter_patterns_name_the_libraries_they_are_for(self):
        expected = {
            "javax/crypto/Cipher.doFinal(Cipher.java)": "crypto",
            "io/netty/handler/ssl/SslHandler.unwrap(SslHandler.java)": "crypto",
            "ZSTD_compressBlock_fast": "compression",
            "java/util/zip/Inflater.inflate(Inflater.java)": "compression",
            "com/google/protobuf/CodedOutputStream.writeString(CodedOutputStream.java)": "serde",
            "org/apache/thrift/protocol/TBinaryProtocol.readString(TBinaryProtocol.java)": "serde",
            "org/codehaus/jackson/impl/Utf8StreamParser.nextToken(Utf8StreamParser.java)": "serde",
            "com/google/flatbuffers/FlatBufferBuilder.prep(FlatBufferBuilder.java)": "serde",
            "com/example/cache/RowForyCodec_0.read(RowForyCodec_0.java)": "serde",
            "dumps (/usr/lib/python3.10/json/__init__.py:231)": "serde",
            "(/usr/lib/python3.12/lib-dynload/_json.cpython-312-x86_64-linux-gnu.so)": "serde",
            "apache::thrift::py::ProtocolBase<apache::thrift::py::BinaryProtocol>::readStruct(_object*)": "serde",
            "encoding/json.(*decodeState).object": "serde",
            "google.golang.org/protobuf/internal/impl.(*MessageInfo).unmarshal": "serde",
            "G1ParScanThreadState::trim_queue": "gc",
            "runtime.gcBgMarkWorker": "gc",
            "_int_malloc": "allocation",
            "runtime.mallocgc": "allocation",
            "ch/qos/logback/classic/Logger.info(Logger.java)": "logging_metrics",
            "com/twitter/finagle/Service.apply(Service.scala)": "rpc_framework",
            "io/grpc/internal/ServerImpl.run(ServerImpl.java)": "rpc_framework",
            "com/example/feed/FeedHandler.handle(FeedHandler.java)": None,
            "java/util/HashMap.get(HashMap.java)": None,
        }

        found = {frame: next((c for c, rx in self.evidence.categories if rx.search(frame)), None) for frame in expected}

        self.assertEqual(found, expected)

    def loops(self, tree, app=True):
        is_app = (lambda name: self.cfg.match_app(name) is not None) if app else None
        return eb.event_loop_shares(tree, self.evidence.event_loops, is_app)

    def test_cpu_on_an_event_loop_and_the_share_of_it_that_is_the_services_own_work(self):
        # 800 of 1,000 samples run under the loop, and 400 of those under the service's handler, whatever it calls.
        self.assertEqual(
            self.loops(ON_A_LOOP),
            {"event_loop_cpu_pct": 80.0, "event_loop_app_cpu_pct": 50.0, "event_loop_unresolved_pct": 0.0},
        )
        # The fixture profile spends 2,000 of 10,000 samples in the loop itself, and runs its handler elsewhere.
        self.assertEqual(
            self.loops(PROFILE),
            {"event_loop_cpu_pct": 20.0, "event_loop_app_cpu_pct": 0.0, "event_loop_unresolved_pct": 0.0},
        )

    def test_without_application_patterns_the_own_work_share_is_not_known(self):
        shares = self.loops(ON_A_LOOP, app=False)

        self.assertEqual((shares["event_loop_cpu_pct"], shares["event_loop_app_cpu_pct"]), (80.0, None))

    def test_a_profile_with_no_event_loop_says_zero_unless_the_source_left_samples_out(self):
        threads = {"name": "java/lang/Thread.run(Thread.java)", "value": 70}
        whole = {"name": "all", "value": 70, "children": [threads]}
        cut = {"name": "all", "value": 100, "children": [threads, {"name": "(cut)", "value": 30, "unresolved": True}]}

        self.assertEqual(self.loops(whole)["event_loop_cpu_pct"], 0.0)
        # The 30 samples that were cut could run on a loop, so nothing is said.
        self.assertIsNone(self.loops(cut)["event_loop_cpu_pct"])

    def test_what_the_source_left_out_under_a_loop_is_counted_apart(self):
        tree = {
            "name": "all",
            "value": 1_000,
            "children": [
                {
                    "name": "io/netty/channel/epoll/EpollEventLoop.run(EpollEventLoop.java)",
                    "value": 1_000,
                    "children": [
                        {"name": "com/example/feed/FeedHandler.handle(FeedHandler.java)", "value": 200},
                        {"name": "(cut off by the source)", "value": 300, "unresolved": True},
                    ],
                }
            ],
        }

        # Its own work is 20% of the loop for sure, and up to 50% if all that was cut is its own too.
        self.assertEqual(
            self.loops(tree),
            {"event_loop_cpu_pct": 100.0, "event_loop_app_cpu_pct": 20.0, "event_loop_unresolved_pct": 30.0},
        )

    def test_the_starter_event_loop_patterns_name_the_runtimes_they_are_for(self):
        expected = {
            "io/netty/channel/nio/NioEventLoop.run(NioEventLoop.java)": True,
            "io/netty/channel/epoll/EpollEventLoop.run_[j]": True,
            "uv_run": True,
            "_run_once (/usr/lib/python3.10/asyncio/base_events.py:1909)": True,
            "start (/srv/app/venv/lib/python3.10/site-packages/tornado/ioloop.py:199)": True,
            "folly::EventBase::loopBody(int, bool)": True,
            "io/netty/channel/AbstractChannel.write(AbstractChannel.java)": False,
            "java/util/concurrent/ThreadPoolExecutor.runWorker(ThreadPoolExecutor.java)": False,
            "com/example/feed/FeedHandler.handle(FeedHandler.java)": False,
        }

        self.assertEqual({frame: bool(self.evidence.event_loops.search(frame)) for frame in expected}, expected)

    def test_a_deployment_names_its_own_event_loops_or_turns_the_reading_off(self):
        _, own = load(self.tmp.name, event_loop_patterns=["com/example/reactor/Reactor\\.spin"])
        _, off = load(self.tmp.name, event_loop_patterns=[])

        self.assertTrue(own.event_loops.search("com/example/reactor/Reactor.spin(Reactor.java)"))
        self.assertFalse(own.event_loops.search("io/netty/channel/nio/NioEventLoop.run(NioEventLoop.java)"))
        self.assertIsNone(off.event_loops)
        self.assertEqual(eb.event_loop_shares(ON_A_LOOP, off.event_loops, None), {})

    def profile(self, cluster, trees, out_dir=None):
        src = FakeProfiles(trees)
        entry = eb.profile_of(cluster, src, set(trees), self.cfg, self.evidence, self.window, out_dir)
        return entry, src

    def test_a_cluster_is_profiled_under_the_name_the_profiler_has_for_it(self):
        entry, src = self.profile("feed-api-prod", {"feed-api": PROFILE}, self.tmp.name)

        self.assertEqual(src.asked, ["feed-api"])
        self.assertEqual((entry["status"], entry["type"], entry["env"]), ("ok", "cpu", "prod"))
        self.assertEqual((entry["service"], entry["stands_in"], entry["samples"]), ("feed-api", False, 10_000))
        self.assertEqual(entry["window"], "2026-12-24T11:00:00Z/2026-12-24T12:00:00Z")
        self.assertEqual(entry["app_cpu_pct"], 70.0)
        self.assertEqual(entry["cpu_by_category_pct"]["serde"], 25.0)
        self.assertEqual((entry["event_loop_cpu_pct"], entry["event_loop_app_cpu_pct"]), (20.0, 0.0))
        self.assertEqual(entry["path"], "profiles/feed-api-prod.json")
        with open(os.path.join(self.tmp.name, entry["path"])) as f:
            self.assertEqual(json.load(f)["value"], 10_000)

    def test_a_stand_in_named_in_the_config_is_used_and_marked(self):
        entry, _ = self.profile("ranker-prod", {"ranker-canary": PROFILE})

        self.assertEqual((entry["service"], entry["stands_in"], entry["env"]), ("ranker-canary", True, "canary"))

    def test_a_stand_in_whose_name_says_nothing_is_not_taken_for_prod(self):
        self.cfg.proxy_overrides["ranker-prod"] = "ranker-profiling"

        entry, _ = self.profile("ranker-prod", {"ranker-profiling": PROFILE})

        self.assertEqual(entry["env"], "stand_in")

    def test_a_cluster_with_a_similar_name_is_not_a_profile_of_this_one(self):
        entry, src = self.profile("store-prod", {"store-prod-eu": PROFILE, "store": PROFILE})

        self.assertEqual((entry["status"], entry["note"], src.asked), ("none", "not profiled", []))

    def test_a_profile_that_fails_or_is_too_small_is_none_with_the_reason(self):
        failed, _ = self.profile("feed-api-prod", {"feed-api": OSError("connection refused")})
        small, _ = self.profile("feed-api-prod", {"feed-api": {"name": "all", "value": 12}})

        self.assertEqual((failed["status"], failed["note"]), ("none", "feed-api: OSError: connection refused"))
        self.assertEqual((small["status"], small["note"]), ("none", "feed-api: only 12 samples in window"))


class Facts(unittest.TestCase):
    def clusters(self):
        return {"a-prod": eb.new_cluster(), "b-prod": eb.new_cluster()}

    def test_a_later_source_overrides_field_by_field_and_null_never_does(self):
        clusters = self.clusters()

        eb.merge_facts(clusters, {"clusters": {"a-prod": {"utilization": {"cpu_avg_pct": 30, "hosts": 10}}}}, "metrics")
        eb.merge_facts(
            clusters,
            {"clusters": {"a-prod": {"owner": "a-team", "utilization": {"cpu_avg_pct": None, "hosts": 12}}}},
            "inventory",
        )

        self.assertEqual(
            clusters["a-prod"]["utilization"], {"cpu_avg_pct": 30, "hosts": 12, "sources": ["inventory", "metrics"]}
        )
        self.assertEqual(clusters["a-prod"]["owner"], "a-team")
        self.assertIsNone(clusters["b-prod"]["utilization"])

    def test_labels_are_kept_for_what_no_rule_reads(self):
        clusters = self.clusters()

        eb.merge_facts(clusters, {"clusters": {"a-prod": {"labels": {"platform": "vm", "tier": 1}}}}, "inventory")

        self.assertEqual(clusters["a-prod"]["labels"], {"platform": "vm", "tier": 1, "sources": ["inventory"]})

    def test_what_a_cluster_trades_its_cpu_for_is_a_fact_like_any_other(self):
        clusters = self.clusters()
        moved = {"compressed_gb_per_day": 900, "ratio": 4, "usd_per_gb": 0.01}

        eb.merge_facts(clusters, {"clusters": {"a-prod": {"tradeoffs": {"compression": moved}}}}, "network bill")

        self.assertEqual(clusters["a-prod"]["tradeoffs"], {"compression": moved, "sources": ["network bill"]})

    def test_a_source_says_whether_rounds_need_each_other_for_the_calls_traces_gave(self):
        calls = [
            {"caller": "a-prod", "callee": "b-prod", "op": "get", "rounds": 3},
            {"caller": "a-prod", "callee": "b-prod", "op": "put", "rounds": 2},
            {"caller": "a-prod", "callee": "c-prod", "op": "get", "rounds": 2},
        ]
        facts = {
            "calls": [
                {"caller": "a-prod", "callee": "b-prod", "op": "get", "rounds_depend": False},
                {"caller": "a-prod", "callee": "z-prod", "rounds_depend": True},  # no such call in the traces
                {"caller": "a-prod", "callee": "c-prod", "rounds_depend": "no"},  # not a yes or a no
                "not an object",
            ]
        }

        written = eb.merge_call_facts(calls, facts, "owners")

        self.assertEqual(written, 1)
        self.assertEqual((calls[0]["rounds_depend"], calls[0]["sources"]), (False, ["owners"]))
        self.assertNotIn("rounds_depend", calls[1])
        self.assertNotIn("rounds_depend", calls[2])
        self.assertEqual(len(calls), 3)

    def test_a_source_cannot_add_clusters(self):
        clusters = self.clusters()

        eb.merge_facts(clusters, {"clusters": {"c-prod": {"owner": "x"}, "a-prod": "not an object"}}, "table")

        self.assertEqual(sorted(clusters), ["a-prod", "b-prod"])

    def test_cost_is_hosts_times_the_rate_of_the_mix(self):
        clusters = self.clusters()
        clusters["a-prod"]["utilization"] = {"hosts": 100, "instance_mix": {"m1.large": 3, "m1.xlarge": 1}}
        clusters["b-prod"]["utilization"] = {"hosts": 4, "instance_types": ["m1.large"], "usd_per_year": 9}

        unpriced = eb.fill_cost(clusters, {"m1.large": 0.1, "m1.xlarge": 0.2})

        self.assertEqual(unpriced, [])
        # 100 hosts x (0.75 x 0.10 + 0.25 x 0.20) x 8,760 hours
        self.assertEqual(clusters["a-prod"]["utilization"]["usd_per_year"], 109_500)
        self.assertEqual(clusters["a-prod"]["utilization"]["cost_basis"], "100 hosts x $0.1250 an hour x 8,760 hours")
        self.assertEqual(clusters["b-prod"]["utilization"]["usd_per_year"], 9)  # a supplied cost stands

    def test_no_cost_without_a_rate_for_every_type_or_without_a_mix(self):
        clusters = self.clusters()
        clusters["a-prod"]["utilization"] = {"hosts": 100, "instance_mix": {"m1.large": 3, "z9.huge": 1}}
        clusters["b-prod"]["utilization"] = {"hosts": 4, "instance_types": ["m1.large", "m1.xlarge"]}

        unpriced = eb.fill_cost(clusters, {"m1.large": 0.1, "m1.xlarge": 0.2})

        self.assertEqual(unpriced, ["z9.huge"])
        self.assertNotIn("usd_per_year", clusters["a-prod"]["utilization"])
        self.assertNotIn("usd_per_year", clusters["b-prod"]["utilization"])  # two types and no counts: no guess


class DeepDive(unittest.TestCase):
    """The second pass: fetch what an analyzer's open findings wait on, for the clusters they name."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def dive(self, work, sources, facts, bundle=None, profiles=None):
        """Run the second pass over a built bundle. Returns the bundle and what each source was asked."""
        bundle = bundle or built(self.tmp.name)
        with open(os.path.join(self.tmp.name, "deep.json"), "w") as f:
            json.dump(facts, f)
        cfg, evidence = load(self.tmp.name, deep_dive_sources=sources)
        registry = registry_with(profiles or FakeProfiles({"feed-api": PROFILE}))
        asked = []

        def recording(options, ctx):
            read = eb.table_source(options, ctx)

            def source(names, ctx):
                asked.append((options["label"], ctx.deep_dive["needs"], names))
                return read(names, ctx)

            return source

        registry.source("table", recording)
        eb.deep_dive(bundle, work, cfg, evidence, registry, self.tmp.name, now=NOW)
        return bundle, asked

    SOURCES = [
        {"type": "table", "label": "host metrics", "answers": ["disk_io", "network"], "path": "deep.json"},
        {"type": "table", "label": "storage owners", "answers": ["shard"], "path": "deep.json"},
    ]

    def test_a_source_is_asked_only_what_it_answers_and_only_about_the_clusters_named(self):
        work = [{"needs": "disk_io", "findings": 2, "clusters": ["feed-api-prod", "made-up-by-the-analyzer"]}]
        facts = {
            "clusters": {
                "feed-api-prod": {"utilization": {"disk_busy_p95_pct": 12}},
                "ranker-prod": {"utilization": {"disk_busy_p95_pct": 40}},
            }
        }

        bundle, asked = self.dive(work, self.SOURCES, facts)

        self.assertEqual(asked, [("host metrics", "disk_io", ["feed-api-prod"])])
        feed, ranker = bundle["clusters"]["feed-api-prod"], bundle["clusters"]["ranker-prod"]
        self.assertEqual(feed["utilization"]["disk_busy_p95_pct"], 12)
        self.assertEqual(feed["utilization"]["sources"], ["host metrics", "table"])
        self.assertEqual(feed["utilization"]["cpu_avg_pct"], 34)  # what the first pass read stays
        # The source knew about ranker-prod too. No finding waits on it, so it is not written.
        self.assertNotIn("disk_busy_p95_pct", ranker["utilization"])
        self.assertNotIn("made-up-by-the-analyzer", bundle["clusters"])
        self.assertEqual(
            bundle["deep_dives"],
            [
                {
                    "at": "2026-12-24T12:00:00Z",
                    "by": f"evidence_bundle {eb.VERSION}",
                    "fetched": [{"needs": "disk_io", "clusters": 1, "sources": ["host metrics"]}],
                    "missing": [],
                }
            ],
        )

    def test_from_the_command_line_the_second_pass_reads_the_windows_of_the_first(self):
        bundle = built(self.tmp.name)  # built at NOW, which is long ago for the clock of this test
        paths = {name: os.path.join(self.tmp.name, name) for name in ("bundle.json", "result.json", "deep.json")}
        for name, content in (
            ("bundle.json", bundle),
            ("result.json", {"deep_dive": [{"needs": "disk_io", "clusters": ["feed-api-prod"]}]}),
            ("deep.json", {"clusters": {"feed-api-prod": {"utilization": {"disk_busy_p95_pct": 12}}}}),
        ):
            with open(paths[name], "w") as f:
                json.dump(content, f)
        cfg, evidence = load(self.tmp.name, deep_dive_sources=self.SOURCES)
        registry = registry_with(FakeProfiles({"feed-api": PROFILE}))
        windows = []

        def recording(options, ctx):
            windows.append((ctx.utilization_start, ctx.utilization_end))
            return eb.table_source(options, ctx)

        registry.source("table", recording)

        with mock.patch("builtins.print"):  # it prints the path of the file it wrote
            status = eb.second_pass(paths["result.json"], cfg, evidence, registry, self.tmp.name, with_profiles=False)

        self.assertEqual(status, 0)
        self.assertEqual(windows, [(NOW - dt.timedelta(days=evidence.utilization_days), NOW)])
        with open(paths["bundle.json"]) as f:
            after = json.load(f)
        self.assertEqual(after["clusters"]["feed-api-prod"]["utilization"]["disk_busy_p95_pct"], 12)
        self.assertEqual(after["deep_dives"][0]["at"], after["built"]["at"])

    def test_a_bundle_that_does_not_say_when_it_was_built_is_read_as_of_now(self):
        self.assertIsNone(eb.built_at({}))
        self.assertIsNone(eb.built_at({"built": {"at": "yesterday"}}))
        self.assertEqual(eb.built_at({"built": {"at": "2026-12-24T12:00:00Z"}}), NOW)

    def test_what_nothing_is_configured_to_answer_is_named_as_missing(self):
        work = [{"needs": "compression_transfer", "clusters": ["feed-api-prod"]}]

        bundle, asked = self.dive(work, self.SOURCES, {})

        self.assertEqual(asked, [])
        self.assertEqual(
            bundle["deep_dives"][0]["missing"],
            ["compression_transfer: nothing is configured that answers it (1 clusters wait on it)"],
        )

    def test_whether_rounds_need_each_other_is_written_to_the_calls_that_were_asked_about(self):
        sources = [{"type": "table", "label": "owners", "answers": ["call_dependencies"], "path": "deep.json"}]
        work = [
            {
                "needs": "call_dependencies",
                "clusters": ["feed-api-prod"],
                "calls": [["feed-api-prod", "ranker-prod"], ["feed-api-prod", "no-such-callee"]],
            }
        ]
        facts = {
            "calls": [
                {"caller": "feed-api-prod", "callee": "ranker-prod", "rounds_depend": False},
                {"caller": "feed-api-prod", "callee": "search-prod", "rounds_depend": True},  # not asked about
            ]
        }

        bundle, _ = self.dive(work, sources, facts)

        by_callee = {c["callee"]: c for c in bundle["calls"] if c["caller"] == "feed-api-prod"}
        self.assertIs(by_callee["ranker-prod"]["rounds_depend"], False)
        self.assertNotIn("rounds_depend", by_callee["search-prod"])

    def test_a_question_about_event_loops_reads_the_profile_of_those_clusters_again(self):
        first = built(self.tmp.name, profiles=FakeProfiles({}))  # no profile in the window of the first pass
        self.assertEqual(first["clusters"]["feed-api-prod"]["profile"]["status"], "none")
        profiles = FakeProfiles({"feed-api": ON_A_LOOP, "ranker": ON_A_LOOP})

        bundle, _ = self.dive([{"needs": "event_loop", "clusters": ["feed-api-prod"]}], [], {}, first, profiles)

        profile = bundle["clusters"]["feed-api-prod"]["profile"]
        self.assertEqual((profile["status"], profile["event_loop_app_cpu_pct"]), ("ok", 50.0))
        self.assertEqual(profiles.asked, ["feed-api"])  # and no other cluster's
        self.assertEqual(
            bundle["deep_dives"][0]["fetched"],
            [{"needs": "event_loop", "clusters": 1, "sources": ["profiles (studio_api)"]}],
        )

    def test_a_profile_the_first_pass_read_stays_when_the_second_finds_none(self):
        bundle, _ = self.dive([{"needs": "event_loop", "clusters": ["feed-api-prod"]}], [], {}, None, FakeProfiles({}))

        self.assertEqual(bundle["clusters"]["feed-api-prod"]["profile"]["status"], "ok")
        self.assertEqual(bundle["deep_dives"][0]["missing"], [])

    def test_a_work_list_that_is_not_one_fetches_nothing(self):
        work = [
            "fetch everything",
            {"needs": 5, "clusters": ["feed-api-prod"]},
            {"needs": "disk_io", "clusters": "all"},
        ]

        bundle, asked = self.dive(work, self.SOURCES, {"clusters": {"feed-api-prod": {"owner": "someone-else"}}})

        self.assertEqual(asked, [])
        self.assertEqual(bundle["deep_dives"][0]["fetched"], [])
        self.assertEqual(bundle["clusters"]["feed-api-prod"]["owner"], "home-feed-team")


class Bundle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_the_bundle_says_what_it_is_built_from(self):
        bundle = built(self.tmp.name)

        self.assertEqual(bundle["built"], {"at": "2026-12-24T12:00:00Z", "by": f"evidence_bundle {eb.VERSION}"})
        self.assertEqual(
            bundle["windows"],
            {
                "traces": "2025-11-07T07:20:00Z/2025-11-07T07:20:00Z",
                "profiles": "2026-12-24T11:00:00Z/2026-12-24T12:00:00Z",
                "utilization": "2026-12-17T12:00:00Z/2026-12-24T12:00:00Z",
            },
        )
        self.assertEqual(
            bundle["sources"], {"traces": "trace store", "profiles": "studio_api", "cluster_facts": ["table"]}
        )
        self.assertEqual(bundle["surfaces"]["home"]["trace_ids"], ["t1", "t2"])
        self.assertEqual(bundle["name_map"], {"feed-api-prod": "feed-api"})

    def test_cluster_facts_come_from_the_sources(self):
        clusters = built(self.tmp.name)["clusters"]

        feed = clusters["feed-api-prod"]
        self.assertEqual(feed["owner"], "home-feed-team")
        self.assertEqual((feed["utilization"]["cpu_avg_pct"], feed["utilization"]["usd_per_year"]), (34, 109_500))
        self.assertEqual(feed["autoscaler"], {"cpu_band_pct": [40, 60], "min_replicas": 50, "sources": ["table"]})
        self.assertEqual(clusters["ranker-prod"]["utilization"]["usd_per_year"], 500_000)
        self.assertIsNone(clusters["search-prod"]["utilization"])
        self.assertNotIn("not-in-the-bundle", clusters)

    def test_what_is_not_known_is_null_and_named(self):
        bundle = built(self.tmp.name)

        self.assertEqual(
            bundle["coverage"],
            {
                "clusters": 4,
                "with_server_spans": 2,
                "client_spans_only": 1,
                "with_profile": 1,
                "with_cpu_utilization": 2,
                "with_cost": 2,
                "with_autoscaler": 1,
                "with_owner": 1,
                "calls": 4,
                "calls_left_out": 0,
            },
        )
        self.assertEqual(
            bundle["missing"],
            [
                "profiles: 2 of 3 clusters have no profile in the window",
                "utilization: known for 2 of 4 clusters",
                "cost: known for 2 of 4 clusters",
                "autoscaler settings: known for 1 of 4 clusters",
                "owner: known for 1 of 4 clusters",
                "load tests: none supplied",
            ],
        )

    def test_a_plugin_adds_a_source_and_a_failing_source_does_not_stop_the_build(self):
        plugin = os.path.join(self.tmp.name, "site_sources.py")
        with open(plugin, "w") as f:
            f.write(
                "def register(registry):\n"
                "    registry.source('site_metrics', lambda options, ctx: read)\n"
                "    registry.source('broken', lambda options, ctx: fail)\n"
                "def read(names, ctx):\n"
                "    hosts = {n: {'utilization': {'hosts': 7}, 'owner': ctx.alias(n)} for n in names}\n"
                "    return {'clusters': hosts, 'missing': ['disk: not collected']}\n"
                "def fail(names, ctx):\n"
                "    raise RuntimeError('metrics are down')\n"
            )
        sources = [
            {"type": "table", "path": "facts.json"},
            {"type": "broken"},
            {"type": "site_metrics", "label": "site metrics"},
            {"type": "never_registered"},
        ]
        with open(os.path.join(self.tmp.name, "facts.json"), "w") as f:
            json.dump(TABLE, f)
        cfg, evidence = load(self.tmp.name, sources=sources, plugins=["site_sources.py"])
        registry = registry_with(FakeProfiles({}))
        for path in evidence.plugins:
            registry.load_plugin(path)

        bundle = eb.build(cfg, evidence, FakeES({"t1": feed_trace()}), registry, None, now=NOW)

        feed = bundle["clusters"]["feed-api-prod"]
        self.assertEqual((feed["utilization"]["hosts"], feed["utilization"]["cpu_avg_pct"]), (7, 34))
        self.assertEqual(feed["utilization"]["sources"], ["site metrics", "table"])
        self.assertEqual(feed["owner"], "feed-api")  # the plugin saw the profiler's name for the cluster
        self.assertEqual(bundle["sources"]["cluster_facts"], ["table", "site metrics"])
        self.assertIn("site metrics: disk: not collected", bundle["missing"])
        self.assertIn("evidence.sources[1] (broken): RuntimeError: metrics are down", bundle["missing"])
        self.assertIn(
            "evidence.sources[3] (never_registered): ValueError: unknown type 'never_registered'", bundle["missing"]
        )

    def test_a_long_message_is_cut_at_a_word_and_says_so(self):
        long = "disk:  not\ncollected for " + "very-long-name " * 60

        self.assertEqual(eb.clip_text(long, 60), "disk: not collected for very-long-name very-long-name ...")
        self.assertEqual(eb.clip_text("disk: not collected", 60), "disk: not collected")

    def test_a_trace_store_that_is_down_leaves_an_empty_bundle_that_says_why(self):
        class Down(FakeES):
            def search(self, index, body):
                raise OSError("connection refused")

        cfg, evidence = load(self.tmp.name, clusters=[])

        bundle = eb.build(cfg, evidence, Down({}), registry_with(FakeProfiles({})), None, now=NOW)

        self.assertEqual((bundle["clusters"], bundle["calls"], bundle["windows"]), ({}, [], {}))
        self.assertEqual(
            bundle["missing"],
            ["traces: surface home: OSError: connection refused", "traces: surface home: 0 usable traces of 2 wanted"],
        )

    def test_the_sample_is_a_random_draw_of_the_surface_and_not_the_slowest(self):
        bodies = []

        class Recording(FakeES):
            def search(self, index, body):
                bodies.append(body)
                return super().search(index, body)

        cfg, evidence = load(self.tmp.name)

        eb.build(cfg, evidence, Recording({"t1": feed_trace()}), registry_with(FakeProfiles({})), None, now=NOW)

        query = bodies[0]["query"]["function_score"]
        self.assertIn("random_score", query)
        self.assertIn({"term": {"localEndpoint.serviceName": "feed-api"}}, query["query"]["bool"]["filter"])
        self.assertIn({"term": {"name": "/home"}}, query["query"]["bool"]["filter"])

    def test_a_surface_can_be_narrowed_by_tags(self):
        bodies = []

        class Recording(FakeES):
            def search(self, index, body):
                bodies.append(body)
                return super().search(index, body)

        surfaces = [{"name": "home", "cluster": "feed-api-prod", "tags": {"http.path": "/home", "http.method": "GET"}}]
        cfg, evidence = load(self.tmp.name, surfaces=surfaces)

        eb.build(cfg, evidence, Recording({}), registry_with(FakeProfiles({})), None, now=NOW)

        terms = bodies[0]["query"]["function_score"]["query"]["bool"]["filter"]
        for term in ("server_host_type=feed-api-prod", "http.method=GET", "http.path=/home"):
            self.assertIn({"term": {"_q": term}}, terms)

    def test_a_client_root_sample_is_not_the_slow_tail_of_the_draw(self):
        class Roots(FakeES):
            def root_candidates(self, root, platform, date, hours, max_ms, limit, min_age, tags, min_ms, seed):
                self.asked = (root, platform, limit, seed)
                return [{"traceId": f"t{i:02d}", "duration": 10_000 - i} for i in range(40)]  # slowest first

        surfaces = [{"name": "home", "root": "home_render", "platform": "web", "entry": {"service": "feed-api"}}]
        cfg, evidence = load(self.tmp.name, surfaces=surfaces)
        es = Roots({})

        first = [t for t, _ in eb.sample_traces(es, cfg, evidence, surfaces[0], 5, seed=1)]
        again = [t for t, _ in eb.sample_traces(es, cfg, evidence, surfaces[0], 5, seed=1)]
        other = [t for t, _ in eb.sample_traces(es, cfg, evidence, surfaces[0], 5, seed=2)]

        self.assertEqual(es.asked, ("home_render", "web", 60, 2))  # draws wide: few roots join backend spans
        self.assertEqual((len(first), first), (40, again))
        self.assertNotEqual(first, other)
        self.assertNotEqual(sorted(first[:5]), ["t00", "t01", "t02", "t03", "t04"])

    def test_traces_are_read_until_enough_hold_the_request(self):
        traces = {f"t{i}": (feed_trace if i % 2 else other_trace)(f"t{i}") for i in range(8)}
        cfg, evidence = load(self.tmp.name)

        bundle = eb.build(cfg, evidence, FakeES(traces), registry_with(FakeProfiles({})), None, now=NOW)

        home = bundle["surfaces"]["home"]
        self.assertEqual((home["traces"], home["traces_read"], home["trace_ids"]), (2, 4, ["t1", "t3"]))
        self.assertEqual((home["request_ms_mean"], home["entry_span_ms_mean"]), (100.0, 100.0))
        self.assertEqual(home["traces_longer_than_entry_span"], 0)
        self.assertNotIn("traces: surface home: 2 usable traces of 2 wanted", bundle["missing"])

    def test_merged_tags_are_listed(self):
        rewrites = [{"match": "-[0-9a-f]{5}-[a-z0-9]{4}$", "to": ""}]
        spans = [span("a", None, "SERVER", "feed-api", "/home", 0, 100, server_host_type="feed-api-prod")]
        for i in range(5):
            spans += call(f"c{i}", "a", "feed-api", "ranker", f"ranker-prod-5f6b8-aaa{i}", "rank", 10 * i, 8)
        cfg, evidence = load(self.tmp.name, cluster_rewrites=rewrites)

        bundle = eb.build(cfg, evidence, FakeES({"t1": spans}), registry_with(FakeProfiles({})), None, now=NOW)

        self.assertEqual(sorted(bundle["clusters"]), ["batch-prod", "feed-api-prod", "ranker-prod"])
        self.assertEqual(
            bundle["merged_names"],
            {
                "ranker-prod": {
                    "tags": 5,
                    "such_as": ["ranker-prod-5f6b8-aaa0", "ranker-prod-5f6b8-aaa1", "ranker-prod-5f6b8-aaa2"],
                }
            },
        )


class Config(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_surfaces_are_checked(self):
        bad = [
            [{"name": "Home Feed", "service": "x"}],  # not a usable name
            [{"name": "home", "service": "x"}, {"name": "home", "service": "y"}],  # twice
            [{"name": "home"}],  # neither a client root nor a service
            [{"name": "home", "root": "render", "service": "x", "platform": "web"}],  # both
            [{"name": "home", "root": "render", "entry": {"service": "x"}}],  # a client root without its platform
            [{"name": "home", "root": "render", "platform": "web"}],  # a client root that names no backend request
        ]
        for surfaces in bad:
            with self.assertRaises(ValueError, msg=surfaces):
                load(self.tmp.name, surfaces=surfaces)

    def test_untraced_rules_are_checked(self):
        bad = [
            {"remote": "x", "kind": "database"},  # not a kind
            {"kind": "storage"},  # matches everything
            {"remote": "x", "kind": "storage", "callee": "{host}"},  # not a field a rule can use
        ]
        for rule in bad:
            with self.assertRaises(ValueError, msg=rule):
                load(self.tmp.name, untraced_callees=[rule])

    def test_a_rule_matches_on_every_field_it_names(self):
        rule = eb.UntracedRule({"service": "^ranker$", "tag": "cache.pool", "tag_value": "^feat", "kind": "storage"})
        hit = tf.Node(
            span("c", "b", "CLIENT", "ranker", "get", 0, 1, remote="memcache", **{"cache.pool": "features"}), []
        )
        other_pool = tf.Node(
            span("c", "b", "CLIENT", "ranker", "get", 0, 1, remote="memcache", **{"cache.pool": "x"}), []
        )
        other_service = tf.Node(span("c", "b", "CLIENT", "feed", "get", 0, 1, **{"cache.pool": "features"}), [])

        self.assertEqual(rule.apply(hit), "memcache")
        self.assertIsNone(rule.apply(other_pool))
        self.assertIsNone(rule.apply(other_service))

    def test_the_example_config_loads(self):
        example = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.example.json")

        evidence = eb.Evidence(example)

        self.assertTrue(evidence.surfaces)
        self.assertTrue(evidence.untraced)
        self.assertEqual([c for c, _ in evidence.categories], [c for c, _ in eb.DEFAULT_COST_CATEGORIES])


if __name__ == "__main__":
    unittest.main()
