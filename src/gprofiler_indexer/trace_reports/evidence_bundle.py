#!/usr/bin/env python3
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
"""
evidence_bundle.py — station 1 of the efficiency opportunity pipeline: build the evidence file.

Every analyzer reads one evidence file (the bundle) and nothing else, so two rules never disagree
about the same cluster. This script builds that file from three kinds of source:

    traces         sampled per surface from the trace store (config "trace_store"). They give each
                   cluster its share of the request path, what it waits on, and the calls between
                   clusters.
    profiles       one CPU profile per cluster from the Studio API (config "profile_source"). They
                   give the share of CPU per cost category.
    cluster facts  utilization, host counts, cost, autoscaler settings and owners, from the sources
                   listed under config "evidence.sources": a table file, or a plugin that the
                   deployment supplies for its own metrics and inventory systems.

What a source does not have is written as null and named under "missing". Nothing is guessed. The
backend checks the file when an analyzer submits it with its findings (opportunities/contract.py).

Span names, service names and frame names are text chosen by the services themselves. They are
copied into the file as data and are never used as anything else.

The file is built in two passes. The first is the same for every cluster: traces, a profile, the
cluster facts. An analyzer reads it and picks its candidates, and its result lists under "deep_dive"
what its rules still need before they can say a rule applies (disk I/O, what a cluster's data costs
to move, whether a round of calls needs the one before), and for which clusters. The second pass,
--deep-dive, fetches that and nothing else from the sources under config
"evidence.deep_dive_sources", for those clusters only, and the analyzer runs again on the fuller file.

docs/EVIDENCE_BUNDLE.md says how to configure and run it, and docs/EVIDENCE_BUNDLE_METHOD.md what
each number means.

Usage
  python3 evidence_bundle.py --config config.json --out-dir bundles/2026-12-24
  python3 evidence_bundle.py --config config.json --out-dir out --surface home --traces 10 --no-profiles
  python3 evidence_bundle.py --config config.json --out-dir out --deep-dive out/result.json
"""

from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import os
import random
import re
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, Iterator, List, Optional, Pattern, Set, Tuple

import trace_flame as tf

VERSION = "0.2.0"
HOURS_PER_YEAR = 8760

# What the backend accepts as a cluster name and as a cost category (opportunities/contract.py).
CLUSTER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
CATEGORY_NAME = re.compile(r"^[a-z][a-z0-9_]{0,49}$")
SURFACE_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
MAX_NAME = 200  # longest caller or callee name the backend accepts

# Starter patterns for well-known open-source libraries and runtimes, matched against frame names.
# A frame belongs to the first category that matches, so the order matters where libraries nest
# (TLS inside an RPC framework is crypto). Config "evidence.cost_categories" replaces a category's
# patterns or, with null, drops it; "evidence.cost_categories_add" puts a deployment's own patterns
# on top of them. The names are the cost categories of the rule index.
DEFAULT_COST_CATEGORIES: List[Tuple[str, List[str]]] = [
    (
        "crypto",
        [
            r"(^|/)(javax/crypto|sun/security|com/sun/crypto|org/bouncycastle|org/conscrypt)/",
            r"io/netty/handler/ssl/",
            r"(^|\W)(SSL_|EVP_|AES_|aes_|aesni_|sha(1|256|512)_|ChaCha20|gcm_|ossl_)",
            r"libssl|libcrypto|boringssl",
        ],
    ),
    (
        "compression",
        [
            r"java/util/zip/",
            r"(^|[/_.:])(zstd|ZSTD|snappy|Snappy|lz4|LZ4|brotli|Brotli)",
            r"(^|\W)(deflate|inflate)(_|\W|$)",
            r"(^|/)(gzip|zlib)\.py",
        ],
    ),
    (
        "serde",
        [
            r"com/fasterxml/jackson/|org/codehaus/jackson/|com/google/protobuf/|com/google/gson/",
            r"org/apache/avro/|org/msgpack/|com/google/flatbuffers/|org/apache/(fory|fury)/|io/fury/",
            r"(Fory|Fury)\w*Codec",  # the serializers Fory generates, named after the class they are for
            r"org/apache/thrift/(protocol/|TBase|TSerializer|TDeserializer|TUnion)|com/twitter/scrooge/",
            r"apache::thrift::(protocol|py)::|google::protobuf::|simdjson|rapidjson|yyjson",
            r"(^|/)(json|simplejson|ujson|orjson|msgpack|pickle)(/|\.py)|thrift/protocol/|google/protobuf/",
            r"(^|/)_(json|pickle)\.cpython|(^|\W)encoding/json\.|google\.golang\.org/protobuf/",
        ],
    ),
    (
        "gc",
        [
            r"(^|\W)(G1[A-Z]\w*|PS[A-Z]\w*|ParallelScavenge\w*|ConcurrentMark\w*|ZMark\w*|Shenandoah\w*)::",
            r"GCTaskThread|GangWorker|ConcurrentGCThread",
            r"runtime\.(gcBgMarkWorker|gcDrain|scanobject|gcAssistAlloc|bgsweep|markroot)",
            r"_PyGC_|gc_collect|collect_generations",
        ],
    ),
    (
        "allocation",
        [
            r"^(malloc|calloc|realloc|free|cfree|_int_malloc|_int_free|malloc_consolidate)(\W|$)",
            r"operator (new|delete)|(je_|tc_|mi_)(malloc|calloc|realloc|free)|jemalloc|tcmalloc",
            r"MemAllocator::|InstanceKlass::allocate_instance|(Obj|Type)ArrayKlass::allocate|OptoRuntime::new_",
            r"runtime\.(mallocgc|newobject|makeslice|growslice)|_?PyObject_Malloc|_PyMem_",
        ],
    ),
    (
        "logging_metrics",
        [
            r"org/slf4j/|ch/qos/logback/|org/apache/log4j/|org/apache/logging/log4j/|java/util/logging/",
            r"com/twitter/ostrich/|io/micrometer/|com/codahale/metrics/|io/prometheus/|io/opentelemetry/",
            r"(^|/)logging/__init__\.py|(^|/)(statsd|opentelemetry)/",
        ],
    ),
    (
        "rpc_framework",
        [
            r"com/twitter/finagle/|com/twitter/util/|io/netty/|io/grpc/|org/eclipse/jetty/",
            r"org/apache/thrift/(transport|server|async)/|org/apache/tomcat/|org/apache/coyote/",
            r"grpc_core::|grpc::|(^|/)(gevent|grpc|tornado|gunicorn|thrift/transport|thrift/server)/",
        ],
    ),
]

# Frames that run an event loop, for well-known open-source runtimes. Everything under one is on the
# loop, where a slow piece of the service's own work holds up every request the loop serves. Config
# "evidence.event_loop_patterns" replaces the list, and an empty list turns the reading off.
DEFAULT_EVENT_LOOP_PATTERNS: List[str] = [
    r"io/netty/channel/(\w+/)?\w*EventLoop\.run",  # Netty, and what is built on it
    r"(^|\W)(uv_run|uv__io_poll)(\W|$)|node::SpinEventLoop",  # libuv, Node.js
    r"(^|\W)(run_forever|_run_once) \(.*asyncio/base_events\.py|uvloop/loop\.pyx",
    r"tornado/ioloop\.py|gevent/hub\.py|twisted/internet/\w*reactor\.py",
    r"folly::EventBase::loop|(^|\W)event_base_loop(\W|$)|boost::asio::detail::scheduler::run",
]

# The environment a profile comes from, read off the name of the profiled service. First match wins.
# A cluster's own profile that matches none is taken as prod. A stand-in that matches none is
# written as "stand_in": it is not the cluster, and nothing says what traffic it takes.
DEFAULT_ENV_PATTERNS: List[Tuple[str, str]] = [
    ("canary", r"canary"),
    ("staging", r"staging|(^|-)stg(-|$)"),
    ("dev", r"(^|-)(dev|test|sandbox|dark)(-|$)"),
    ("prod", r"(^|-)prod(-|$)"),
]

# The sections of a cluster entry that a source can fill. Everything else in an entry comes from traces.
# "tradeoffs" is what a cluster pays for elsewhere to save CPU, or the other way round: compression
# trades CPU for bytes to move. "labels" is for what a deployment knows about a cluster and no rule
# reads: platform, project, tier.
FACT_SECTIONS = ("utilization", "autoscaler", "load_test", "tradeoffs", "labels")
FACT_FIELDS = ("owner", "tier_role")
# What a source can say about the calls from one cluster to another: whether a later round needs
# what an earlier one returned. Traces show the rounds, and not why they are rounds.
CALL_FACTS = ("rounds_depend",)
# What a fresh read of a cluster's profile answers in a deep dive, without any source.
PROFILE_NEEDS = ("event_loop",)

# What a client span with no server span under it can be: a read of a store, a call to an outside
# party, a call to one of our own clusters that does not trace, or no call at all ("own": some
# tracers record steps inside a process as client spans).
UNTRACED_KINDS = ("storage", "outside", "cluster", "own")
HELD_KINDS = ("own", "call_gap", "outside", "storage", "untraced")  # what a cluster does while it holds the path
SLACK_US = 1000  # a call that returns this close after the moment in question still counts as waited for
ENTRY_KEYS = ("service", "cluster", "op", "tags")  # what names the backend request of a surface


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def clip_name(value: Any) -> str:
    return str(value or "?")[:MAX_NAME]


def clip_text(value: Any, limit: int = 600) -> str:
    """A message on one line, cut at a word and marked as cut when it is too long to list."""
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + " ..."


# --------------------------------------------------------------------------- config


class UntracedRule:
    """Says what a client span with no server span under it is, and names the other end: a store, an
    outside party, one of our own clusters that does not trace, or the caller's own work. Every
    matcher given has to match."""

    def __init__(self, raw: Dict[str, Any]):
        if raw.get("kind") not in UNTRACED_KINDS:
            raise ValueError(f"untraced_callees: kind must be one of {', '.join(UNTRACED_KINDS)}")
        self.kind: str = raw["kind"]
        self.callee: str = raw.get("callee") or "{remote}"
        self.match = {f: re.compile(raw[f]) for f in ("service", "name", "remote") if raw.get(f)}
        self.tag: Optional[str] = raw.get("tag")
        self.tag_value = re.compile(raw["tag_value"]) if raw.get("tag_value") else None
        if not self.match and not self.tag:
            raise ValueError("untraced_callees: a rule needs service, name, remote or tag")
        try:
            self.callee.format(service="", name="", remote="", tag="")
        except (KeyError, IndexError, ValueError) as e:
            raise ValueError(f"untraced_callees: callee may use {{service}}, {{name}}, {{remote}}, {{tag}} ({e})")

    def apply(self, n: tf.Node) -> Optional[str]:
        values = {"service": n.service, "name": n.name, "remote": n.remote or ""}
        if any(not rx.search(values[field]) for field, rx in self.match.items()):
            return None
        tag = ""
        if self.tag:
            tag = str(n.tags.get(self.tag) or "")
            if not tag or (self.tag_value and not self.tag_value.search(tag)):
                return None
        return self.callee.format(service=n.service, name=n.name, remote=n.remote or n.service, tag=tag)


class Evidence:
    """The "evidence" section of the config: what to sample and where cluster facts come from."""

    def __init__(self, path: str):
        with open(path) as f:
            raw = json.load(f).get("evidence") or {}
        self.dir = os.path.dirname(os.path.abspath(path))
        self.surfaces: List[Dict[str, Any]] = raw.get("surfaces") or []
        seen: Set[str] = set()
        for s in self.surfaces:
            name = s.get("name", "")
            if not SURFACE_NAME.match(str(name)) or name in seen:
                raise ValueError(f"evidence.surfaces: {name!r} must be unique and match {SURFACE_NAME.pattern}")
            seen.add(name)
            if bool(s.get("root")) == bool(s.get("service") or s.get("cluster")):
                raise ValueError(f"evidence.surfaces.{name}: give a client root, or a service or cluster, not both")
            if s.get("root") and not s.get("platform"):
                raise ValueError(f"evidence.surfaces.{name}: a client root needs its platform")
            if s.get("root") and not any((s.get("entry") or {}).get(k) for k in ENTRY_KEYS):
                # A page makes many requests. Which of them is the surface is not something to guess.
                raise ValueError(f"evidence.surfaces.{name}: a client root needs 'entry', the backend request it means")
        self.traces_per_surface = int(raw.get("traces_per_surface", 30))
        self.trace_hours = float(raw.get("trace_hours", 24))
        self.min_trace_age_minutes = float(raw.get("min_trace_age_minutes", 5))
        self.profile_hours = float(raw.get("profile_hours", 1))
        self.utilization_days = int(raw.get("utilization_days", 7))
        self.extra_clusters: List[str] = list(raw.get("clusters") or [])
        self.aliases: Dict[str, str] = dict(raw.get("aliases") or {})
        self.cluster_rewrites = [
            (re.compile(r["match"]), str(r.get("to", ""))) for r in raw.get("cluster_rewrites") or []
        ]
        self.untraced = [UntracedRule(r) for r in raw.get("untraced_callees") or []]
        self.max_calls = int(raw.get("max_calls", 300))
        self.categories = compile_categories(raw.get("cost_categories") or {}, raw.get("cost_categories_add") or {})
        loops = raw.get("event_loop_patterns", DEFAULT_EVENT_LOOP_PATTERNS) or []
        self.event_loops = re.compile("|".join(f"(?:{p})" for p in loops)) if loops else None
        self.env_patterns = [
            (env, re.compile(rx)) for env, rx in (raw.get("env_patterns") or dict(DEFAULT_ENV_PATTERNS)).items()
        ]
        self.plugins: List[str] = [self.resolve(p) for p in raw.get("plugins") or []]
        self.sources: List[Dict[str, Any]] = list(raw.get("sources") or [])
        # The sources of the second pass. Each names under "answers" what it can fetch, in the words
        # an analyzer's result uses under "deep_dive": disk_io, network, shard, compression_transfer, ...
        self.deep_dive_sources: List[Dict[str, Any]] = list(raw.get("deep_dive_sources") or [])
        self.profile_source: Dict[str, Any] = dict(raw.get("profile_source") or {"type": "studio_api"})

    def resolve(self, path: str) -> str:
        """A path in the config is relative to the folder of the config file."""
        return path if os.path.isabs(path) else os.path.join(self.dir, path)

    def alias(self, cluster: str) -> str:
        """The name a cluster has in the profiler and in capacity data, when it differs from its name in traces."""
        return self.aliases.get(cluster, cluster)

    def cluster_name(self, tag: str) -> str:
        """The cluster a trace tag means. Where the tag carries more than the cluster (a replica set,
        a pod), cluster_rewrites cut it back, so one cluster is not counted as many."""
        for rx, to in self.cluster_rewrites:
            tag = rx.sub(to, tag)
        return tag


def compile_categories(
    overrides: Dict[str, Any], added: Optional[Dict[str, List[str]]] = None
) -> List[Tuple[str, Pattern[str]]]:
    """The cost categories in matching order. A category in ``overrides`` replaces that category's
    starter patterns; null or an empty list drops the category. ``added`` puts more patterns on a
    category and replaces none: a deployment's own serialization code, next to the libraries."""
    added = added or {}
    merged: List[Tuple[str, List[str]]] = [(c, overrides.get(c, p)) for c, p in DEFAULT_COST_CATEGORIES]
    merged += [(c, p) for c, p in overrides.items() if c not in dict(DEFAULT_COST_CATEGORIES)]
    unknown = sorted(set(added) - {c for c, patterns in merged if patterns})
    if unknown:
        raise ValueError(f"evidence.cost_categories_add: there is no category {', '.join(unknown)} to add to")
    out = []
    for category, patterns in merged:
        if not patterns:
            continue
        if not CATEGORY_NAME.match(category):
            raise ValueError(f"evidence.cost_categories: {category!r} is not a usable category name")
        patterns = list(patterns) + list(added.get(category) or [])
        out.append((category, re.compile("|".join(f"(?:{p})" for p in patterns))))
    return out


# --------------------------------------------------------------------------- sources of cluster facts


class Context:
    """What a source gets to work with: the config, the time windows and the name mapping."""

    def __init__(self, cfg: tf.Config, evidence: Evidence, now: dt.datetime):
        self.config = cfg
        self.evidence = evidence
        self.now = now
        self.utilization_start = now - dt.timedelta(days=evidence.utilization_days)
        self.utilization_end = now
        self.log = log
        # In the second pass: what is being fetched, as {"needs": ..., "clusters": [...], "calls": [[caller, callee]]}.
        self.deep_dive: Optional[Dict[str, Any]] = None

    def alias(self, cluster: str) -> str:
        return self.evidence.alias(cluster)


# A source takes the cluster names of the bundle and returns what it knows:
#   {"clusters": {name: {"owner": ..., "utilization": {...}, "autoscaler": {...}, "load_test": {...},
#                        "tradeoffs": {...}, "labels": {...}}},
#    "calls": [{"caller": ..., "callee": ..., "rounds_depend": false}],
#    "rates_usd_per_hour": {instance type: dollars an hour},
#    "missing": ["what it could not get, in words"]}
# Every key is optional, and so is every field. A field it does not know is left out or null.
# In the second pass a source gets only the clusters an analyzer's open findings name.
Source = Callable[[List[str], Context], Dict[str, Any]]


class Registry:
    """Source types by name. A plugin adds its own with register(registry)."""

    def __init__(self) -> None:
        self.sources: Dict[str, Callable[[Dict[str, Any], Context], Source]] = {"table": table_source}
        self.profile_sources: Dict[str, Callable[[Dict[str, Any], Context], Any]] = {"studio_api": studio_api}

    def source(self, name: str, factory: Callable[[Dict[str, Any], Context], Source]) -> None:
        self.sources[name] = factory

    def profile_source(self, name: str, factory: Callable[[Dict[str, Any], Context], Any]) -> None:
        self.profile_sources[name] = factory

    def load_plugin(self, path: str) -> None:
        """A plugin is a Python file of the deployment, and it runs with everything this script can
        do. Name only files you deploy yourself."""
        spec = importlib.util.spec_from_file_location(f"evidence_plugin_{len(sys.modules)}", path)
        if spec is None or spec.loader is None:
            raise ValueError(f"evidence.plugins: cannot load {path}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        if not callable(getattr(module, "register", None)):
            raise ValueError(f"evidence.plugins: {path} has no register(registry)")
        module.register(self)


def table_source(options: Dict[str, Any], ctx: Context) -> Source:
    """Cluster facts somebody supplied as a JSON file, in the shape a source returns."""
    path = ctx.evidence.resolve(options["path"])

    def read(names: List[str], _: Context) -> Dict[str, Any]:
        with open(path) as f:
            table = json.load(f)
        if not isinstance(table, dict):
            raise ValueError(f"{path}: must be a JSON object")
        return table

    return read


def studio_api(options: Dict[str, Any], ctx: Context) -> Any:
    """Profiles through the Studio backend, as the trace reports read them."""
    return tf.StudioAPI(ctx.config.profile_api_url, ctx.config.profile_timeout_s)


def profiled_services(src: Any) -> List[str]:
    """The services a profile source has data for. A plugin's source may call it services()."""
    listing = getattr(src, "services_with_data", None) or src.services
    return list(listing())


# --------------------------------------------------------------------------- traces


def parents_of(root: tf.Node) -> Dict[int, tf.Node]:
    parents: Dict[int, tf.Node] = {}
    stack = [root]
    while stack:
        n = stack.pop()
        for c in n.children:
            parents[id(c)] = n
            stack.append(c)
    return parents


def subtree(n: tf.Node) -> Iterator[tf.Node]:
    stack = [n]
    while stack:
        cur = stack.pop()
        yield cur
        stack.extend(cur.children)


def is_rpc_server(n: tf.Node, parent: Optional[tf.Node]) -> bool:
    """The callee's side of a call: a server span in another service than its parent, or one that
    shares its id with the caller's client span. Some tracers also mark steps inside a process as
    server spans, and those are not it."""
    return n.kind == "SERVER" and parent is not None and (n.id == parent.id or n.service != parent.service)


def span_end(n: tf.Node) -> int:
    return int(n.eff_start + n.eff_us)


def request_path(top: tf.Node, parents: Dict[int, tf.Node], calls: Set[int]) -> List[Tuple[tf.Node, int]]:
    """The spans a request waited on, with the time each holds (us). The times add up to the request.

    Walked back from the end of the backend root span: what was the request waiting for at that
    moment? The span under it that ended last. Before that span started? The one that ended last
    before then, and so on inside each span. What no span under it covers is the span's own time.
    Tracers do not record spans the way this walk would like them, so four rules go with it. `calls`
    holds the ids of the spans that are calls to another process; every other span is work inside one.

    - A request lasts as long as the work of its own process. Some servers close their span when the
      first bytes go out and build the rest of the response after that. A span is therefore stretched
      over the work inside the process that runs on under it. A callee is still bound by its caller:
      nothing under a call counts beyond the caller's client span.
    - A call that had not returned was not what the request waited for at that moment. This leaves out
      the calls nobody waits for (fire and forget) and the ones the caller gave up on.
    - Work inside the process that was still running is cut off at that moment, not left out: it is
      what the process was doing.
    - A step inside the process with nothing recorded under it does not hide the calls made during it.
      Some tracers record a step and the call it waits for side by side, and the step would then take
      the time of the call. Such a step is not walked: its time is its parent's own time, which
      belongs to the same cluster, unless a call covers it.
    """
    order = list(subtree(top))

    def inside(n: tf.Node) -> bool:
        """Work in the process of the span above it: not a call, and not the callee's side of one."""
        return id(n) not in calls and not is_rpc_server(n, parents.get(id(n)))

    for n in reversed(order):  # the spans under a span come first
        p = parents.get(id(n))
        if n is not top and p is not None and inside(n) and span_end(n) > span_end(p):
            p.eff_us = span_end(n) - p.eff_start

    out: List[Tuple[tf.Node, int]] = []
    stack = [(top, top.eff_start, span_end(top))]
    while stack:
        n, lo, hi = stack.pop()
        # A step with nothing under it is not walked.
        under = [c for c in n.children if c.eff_start < hi and span_end(c) > lo and (c.children or not inside(c))]
        t, own = hi, 0
        while t > lo:
            best: Optional[tf.Node] = None
            best_key: Tuple[int, int, str] = (lo, 0, "")
            for c in under:
                if c.eff_start >= t:
                    continue
                end = span_end(c)
                if end > t + SLACK_US and id(c) in calls:
                    continue
                # The one that ended last. Of two that were both still running, the one that started later.
                key = (min(end, t), int(c.eff_start), str(c.id))
                if best is None or key > best_key:
                    best, best_key = c, key
            if best is None:
                own += t - lo
                break
            own += t - best_key[0]
            start = max(int(best.eff_start), lo)
            stack.append((best, start, best_key[0]))
            t = start
        out.append((n, own))
    return out


def untraced_callee(n: tf.Node, evidence: Evidence) -> Tuple[str, str]:
    """What a call with no server span of a known cluster goes to: (kind, name).

    A callee that has a server span but names no cluster is "untraced" under its own service name.
    Otherwise the rules of the config decide, and without a matching rule the call is "untraced"
    under the name the caller's client gives the other end.
    """
    server = next((k for k in n.children if is_rpc_server(k, n)), None)
    if server is not None:
        return "untraced", clip_name(server.service)
    for rule in evidence.untraced:
        name = rule.apply(n)
        if name:
            return rule.kind, clip_name(name)
    return "untraced", clip_name(n.remote or n.service)


def rounds_of(intervals: List[Tuple[int, int]]) -> List[Tuple[int, int, int]]:
    """Calls that overlap in time are one round. Returns (start, end, calls) per round, in time order."""
    rounds: List[Tuple[int, int, int]] = []
    for start, end in sorted(intervals):
        if rounds and start < rounds[-1][1]:
            first, last, count = rounds[-1]
            rounds[-1] = (first, max(last, end), count + 1)
        else:
            rounds.append((start, end, 1))
    return rounds


def pick_entry(nodes: List[tf.Node], spec: Dict[str, Any], entry_id: Optional[str] = None) -> Optional[tf.Node]:
    """The backend root span of a trace: the request the surface means.

    A surface sampled by its server spans enters at the span that was drawn (entry_id). A surface
    sampled by a client root names its backend request under "entry", by service, cluster, operation
    and tags; when the trace has several, the longest is taken.
    """
    want = (spec.get("entry") or {}) if spec.get("root") else spec
    tags = want.get("tags") or {}
    matches = [
        n
        for n in nodes
        if n.kind == "SERVER"
        and n.cluster
        and (not want.get("cluster") or n.cluster == want["cluster"])
        and (not want.get("service") or n.service == want["service"])
        and (not want.get("op") or n.name == want["op"])
        and all(str(n.tags.get(k)) == str(v) for k, v in tags.items())
    ]
    drawn = [n for n in matches if entry_id and n.id == entry_id]
    return max(drawn or matches, key=lambda m: m.dur) if matches else None


def analyze_trace(
    spans: List[Dict[str, Any]],
    cfg: tf.Config,
    evidence: Evidence,
    spec: Dict[str, Any],
    entry_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """One trace -> who holds the request path, and the calls between clusters.

    The path is the chain of work the response waits on (request_path), from the start of the backend
    root span until the work of its process ends. Each piece belongs to the cluster of the server span
    it runs in, so the time a cluster waits on a traced callee counts for the callee. Client and
    network time above the backend root span is left out.
    """
    root, nodes = tf.build_tree(spans, cfg)
    parents = parents_of(root)
    tags: Dict[str, Set[str]] = defaultdict(set)  # what the cluster is called in the spans
    for n in nodes:
        if n.cluster:
            tag = str(n.cluster)
            n.cluster = evidence.cluster_name(tag)
            tags[n.cluster].add(tag)
    top = pick_entry(nodes, spec, entry_id)
    if top is None or top.dur <= 0:
        return None
    top_cluster = str(top.cluster)

    servers: Dict[int, Optional[tf.Node]] = {}

    def server_above(n: Optional[tf.Node]) -> Optional[tf.Node]:
        """The server span a span runs in: the nearest one at or above it that names a cluster or is
        the callee's side of a call, as far up as the backend root span."""
        chain = []
        cur = n
        while cur is not None and id(cur) not in servers:
            if cur is top or (cur.kind == "SERVER" and (cur.cluster or is_rpc_server(cur, parents.get(id(cur))))):
                servers[id(cur)] = cur
                break
            chain.append(cur)
            cur = parents.get(id(cur))
        found = servers.get(id(cur)) if cur is not None else None
        for c in chain:
            servers[id(c)] = found
        return found

    def owner(n: Optional[tf.Node]) -> Optional[str]:
        """The cluster a span runs in. None when its server span does not say."""
        server = server_above(n)
        return str(server.cluster) if server is not None and server.cluster else None

    def cluster_above(n: tf.Node) -> str:
        """The nearest cluster at or above a span: the backend root span's, if none is nearer."""
        cur: Optional[tf.Node] = n
        while cur is not None:
            server = server_above(cur)
            if server is None:
                break
            if server.cluster:
                return str(server.cluster)
            cur = parents.get(id(server))
        return top_cluster

    def is_call(n: tf.Node) -> bool:
        """A call to another process, as opposed to work inside this one."""
        if n.kind != "CLIENT":
            return False
        if not n.children:
            return untraced_callee(n, evidence)[0] != "own"
        return any(is_rpc_server(k, n) for k in n.children)

    in_scope = list(subtree(top))
    call_ids = {id(n) for n in in_scope if is_call(n)}
    path_us: Dict[int, int] = defaultdict(int)
    for n, us in request_path(top, parents, call_ids):
        if us > 0:
            path_us[id(n)] += us

    held: Dict[str, Dict[str, int]] = defaultdict(lambda: dict.fromkeys(HELD_KINDS, 0))
    parties: Dict[str, Counter] = defaultdict(Counter)
    client_only: Dict[str, Dict[str, int]] = defaultdict(lambda: {"wait_us": 0, "calls": 0})
    for n in in_scope:
        us = path_us.get(id(n), 0)
        if not us:
            continue
        cluster = owner(n)
        if cluster is None:
            # Inside a callee whose server span names no cluster: time the caller's cluster waits on it.
            held[cluster_above(n)]["untraced"] += us
        elif id(n) not in call_ids:
            held[cluster]["own"] += us
        elif n.children:
            # The caller waits, and the callee's server span does not cover it: the network, a queue in
            # front of the callee, or a server span that closed before the answer went out.
            held[cluster]["call_gap"] += us
        else:
            kind, other_end = untraced_callee(n, evidence)
            if kind == "cluster":
                client_only[other_end]["wait_us"] += us  # counts for the callee, as a traced call would
                continue
            held[cluster][kind] += us
            if kind == "outside":
                parties[cluster][other_end] += us
    total = sum(sum(h.values()) for h in held.values()) + sum(c["wait_us"] for c in client_only.values())
    if total <= 0:
        return None

    def path_under(n: tf.Node) -> int:
        return sum(path_us.get(id(x), 0) for x in subtree(n))

    # Calls between clusters: a client span, or a server span of another cluster with no client span above it.
    groups: Dict[Tuple[str, str, str, str], List[Dict[str, Any]]] = defaultdict(list)
    for c in in_scope:
        p = parents.get(id(c))
        caller = owner(p)
        if c is top or p is None or caller is None:
            continue
        callee: str
        server_us: Optional[int]
        if id(c) in call_ids:
            server = next((k for k in c.children if is_rpc_server(k, c) and k.cluster), None)
            if server is not None:
                kind, callee, server_us = "traced", str(server.cluster), server.dur
            else:
                kind, callee = untraced_callee(c, evidence)
                server_us = None
                if kind == "cluster":
                    client_only[callee]["calls"] += 1
            client_us: Optional[int] = c.dur
        elif c.cluster and is_rpc_server(c, p) and id(p) not in call_ids:
            kind, callee, server_us, client_us = "traced", str(c.cluster), c.dur, None
        else:
            continue
        if kind == "traced" and callee == caller:
            continue
        groups[(caller, clip_name(callee), clip_name(c.name), kind)].append(
            {
                "start": c.start,
                "end": c.end,
                "client_us": client_us,
                "server_us": server_us,
                "path_us": path_under(c),
                "parent": id(p),
            }
        )

    # A caller that waits for several callees at once is gated by the one that answers last.
    fans_out: Set[Tuple[str, str, str, str]] = set()
    gates: Set[Tuple[str, str, str, str]] = set()
    by_parent: Dict[int, List[Tuple[int, int, Tuple[str, str, str, str]]]] = defaultdict(list)
    for key, calls in groups.items():
        for call in calls:
            by_parent[call["parent"]].append((call["start"], call["end"], key))
    for calls_of_parent in by_parent.values():
        calls_of_parent.sort(key=lambda c: (c[0], c[1]))
        i = 0
        while i < len(calls_of_parent):
            j, end = i + 1, calls_of_parent[i][1]
            while j < len(calls_of_parent) and calls_of_parent[j][0] < end:
                end = max(end, calls_of_parent[j][1])
                j += 1
            together = calls_of_parent[i:j]
            callees = {(key[0], key[1]) for _, _, key in together}
            if len(callees) > 1:
                fans_out.update(key for _, _, key in together)
                gates.add(max(together, key=lambda c: c[1])[2])
            i = j

    calls_out: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
    for key, calls in groups.items():
        rounds = rounds_of([(c["start"], c["end"]) for c in calls])
        calls_out[key] = {
            "calls": len(calls),
            "rounds": len(rounds),
            "group_us": max(c["end"] for c in calls) - min(c["start"] for c in calls),
            "longest_round_us": max(end - start for start, end, _ in rounds),
            "client_us": [c["client_us"] for c in calls if c["client_us"] is not None],
            "server_us": [c["server_us"] for c in calls if c["server_us"] is not None],
            "path_us": sum(c["path_us"] for c in calls),
            "fans_out": key in fans_out,
            "gates": key in gates,
        }

    slowest: Dict[str, int] = {}
    for n in in_scope:
        if n.cluster:
            slowest[str(n.cluster)] = max(slowest.get(str(n.cluster), 0), n.dur)
    return {
        "entry": {"cluster": top_cluster, "service": top.service, "op": clip_name(top.name)},
        "total_us": total,
        "span_us": top.dur,
        "start_us": top.start + top.skew_us,  # as recorded: a client's clock may have moved the subtree
        "held": {k: dict(v) for k, v in held.items()},
        "parties": parties,
        "client_only": {k: dict(v) for k, v in client_only.items()},
        "calls": calls_out,
        "slowest_us": slowest,
        "tags": {name: sorted(tags[name]) for name in slowest if tags[name] != {name}},
    }


def server_roots(
    es: tf.ZipkinES, cfg: tf.Config, spec: Dict[str, Any], hours: float, min_age_min: float, limit: int, seed: int
) -> List[Dict[str, Any]]:
    """A random sample of server spans of a service or a cluster: the requests of a surface that has no client root."""
    now = dt.datetime.now(dt.timezone.utc)
    flt: List[Dict[str, Any]] = [
        {"match": {"kind": "SERVER"}},
        {
            "range": {
                "timestamp_millis": {
                    "gte": int((now - dt.timedelta(hours=hours)).timestamp() * 1000),
                    "lte": int((now - dt.timedelta(minutes=min_age_min)).timestamp() * 1000),
                }
            }
        },
    ]
    if spec.get("service"):
        flt.append({"term": {"localEndpoint.serviceName": spec["service"]}})
    if spec.get("cluster"):
        flt.append({"term": {"_q": f"{cfg.cluster_tag}={spec['cluster']}"}})  # how Zipkin indexes tag values
    if spec.get("op"):
        flt.append({"term": {"name": spec["op"]}})
    flt += [{"term": {"_q": f"{k}={v}"}} for k, v in sorted((spec.get("tags") or {}).items())]
    res = es.search(
        es.window_indices(None, hours),
        {
            "size": limit,
            "sort": ["_score"],
            "query": {
                "function_score": {
                    "query": {"bool": {"filter": flt}},
                    "boost_mode": "replace",
                    "random_score": {"seed": seed, "field": "_seq_no"},
                }
            },
            "_source": ["traceId", "id", "name", "duration", "timestamp_millis"],
        },
    )
    return [h["_source"] for h in res["hits"]["hits"]]


def sample_traces(
    es: tf.ZipkinES, cfg: tf.Config, evidence: Evidence, spec: Dict[str, Any], want: int, seed: int
) -> List[Tuple[str, Optional[str]]]:
    """Typical requests of a surface, as (trace id, id of the drawn server span): a random draw, not
    the slowest ones. More than `want` come back, because not every trace turns out usable. The same
    seed draws the same requests while they are in the trace store."""
    hours = float(spec.get("hours", evidence.trace_hours))
    draw = want * int(spec.get("draw_factor", 12 if spec.get("root") else 2))
    if spec.get("root"):
        # Few client roots share a trace id with backend spans (only sampled requests carry it), and
        # not every page load makes the request the surface means, so draw wide.
        roots = es.root_candidates(
            spec["root"],
            spec["platform"],
            None,
            hours,
            int(spec.get("max_ms", 15000)),
            min(2000, draw),
            evidence.min_trace_age_minutes,
            spec.get("tags"),
            int(spec.get("min_ms", 0)),
            seed,
        )
        # The store hands the draw back slowest first, and the first `want` of that would be the slow tail.
        roots = sorted(roots, key=lambda r: str(r["traceId"]))
        random.Random(seed).shuffle(roots)
    else:
        roots = server_roots(es, cfg, spec, hours, evidence.min_trace_age_minutes, min(2000, draw), seed)
    out: List[Tuple[str, Optional[str]]] = []
    for r in roots:
        if all(r["traceId"] != tid for tid, _ in out):
            out.append((r["traceId"], None if spec.get("root") else r.get("id")))
    return out


def mean(values: List[float]) -> Optional[float]:
    return sum(values) / len(values) if values else None


def ms(us: Optional[float]) -> Optional[float]:
    return None if us is None else round(us / 1000, 1)


def pct(part: float, whole: float) -> float:
    return round(100 * part / whole, 1) if whole else 0.0


class Surface:
    """Adds up the traces of one surface."""

    def __init__(self, name: str):
        self.name = name
        self.traces = 0
        self.first_us: Optional[int] = None
        self.last_us: Optional[int] = None
        self.share: Dict[str, float] = defaultdict(float)  # sum over traces of the cluster's share of the path
        self.held: Dict[str, Counter] = defaultdict(Counter)
        self.parties: Dict[str, Counter] = defaultdict(Counter)
        self.seen: Counter = Counter()
        self.client_only_share: Dict[str, float] = defaultdict(float)
        self.client_only_calls: Counter = Counter()
        self.slowest_us: Dict[str, int] = {}
        self.calls: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
        self.totals_us: List[float] = []
        self.spans_us: List[float] = []  # the backend root spans as recorded
        self.tags: Dict[str, Set[str]] = defaultdict(set)

    def add(self, t: Dict[str, Any]) -> None:
        self.traces += 1
        self.totals_us.append(t["total_us"])
        self.spans_us.append(t["span_us"])
        for cluster, names in t["tags"].items():
            self.tags[cluster].update(names)
        self.first_us = t["start_us"] if self.first_us is None else min(self.first_us, t["start_us"])
        self.last_us = t["start_us"] if self.last_us is None else max(self.last_us, t["start_us"])
        total = t["total_us"]
        for cluster, h in t["held"].items():
            self.share[cluster] += sum(h.values()) / total
            self.held[cluster].update(h)
        for cluster, who in t["parties"].items():
            self.parties[cluster].update(who)
        for cluster, us in t["slowest_us"].items():
            self.seen[cluster] += 1
            self.slowest_us[cluster] = max(self.slowest_us.get(cluster, 0), us)
        for cluster, c in t["client_only"].items():
            self.client_only_share[cluster] += c["wait_us"] / total
            self.client_only_calls[cluster] += c["calls"]
        for key, c in t["calls"].items():
            a = self.calls.setdefault(
                key,
                {
                    "seen": 0,
                    "calls": 0,
                    "share": 0.0,
                    "rounds": [],
                    "per_round": [],
                    "group_us": [],
                    "longest_round_us": [],
                    "client_us": [],
                    "server_us": [],
                    "fans_out": 0,
                    "gates": 0,
                },
            )
            a["seen"] += 1
            a["calls"] += c["calls"]
            a["share"] += c["path_us"] / total
            a["rounds"].append(c["rounds"])
            a["per_round"].append(c["calls"] / c["rounds"])
            a["group_us"].append(c["group_us"])
            a["longest_round_us"].append(c["longest_round_us"])
            a["client_us"] += c["client_us"]
            a["server_us"] += c["server_us"]
            a["fans_out"] += c["fans_out"]
            a["gates"] += c["gates"]

    def call_entries(self) -> List[Dict[str, Any]]:
        """One entry per caller, callee and operation. Counts and path share are per request, over
        every trace of the surface. The shape of the pattern (rounds, timings) is the mean over the
        traces that have it."""
        out = []
        for (caller, callee, op, kind), a in self.calls.items():
            out.append(
                {
                    "caller": caller,
                    "callee": callee,
                    "op": op,
                    "surface": self.name,
                    "callee_traced": kind == "traced",
                    "storage_read": kind == "storage",
                    "outside_party": kind == "outside",
                    "seen_in_traces": a["seen"],
                    "calls_per_request": round(a["calls"] / self.traces, 1),
                    "rounds": round(mean(a["rounds"]) or 0, 1),
                    "parallel_per_round": round(mean(a["per_round"]) or 0, 1),
                    "path_share_pct": pct(a["share"], self.traces),
                    "client_ms": ms(mean(a["client_us"])),
                    "server_ms": ms(mean(a["server_us"])),
                    "group_ms": ms(mean(a["group_us"])),
                    "longest_round_ms": ms(mean(a["longest_round_us"])),
                    # The callee answers last in at least half of the traces where the caller fans out.
                    "gates_fan_out": bool(a["fans_out"]) and 2 * a["gates"] >= a["fans_out"],
                }
            )
        return out


def new_cluster() -> Dict[str, Any]:
    """A cluster entry with nothing known yet. null means "not available", which is not zero."""
    return {
        "owner": None,
        "traced": "absent",
        "tier_role": None,
        "path_share_pct": None,
        "path_share_is_upper_bound": None,
        "traces_seen": None,
        "caller_wait_pct": None,
        "calls_from_callers_per_request": None,
        "outside_wait_pct": None,
        "outside_party": None,
        "storage_wait_pct": None,
        "untraced_wait_pct": None,
        "call_gap_pct": None,
        "slowest_call_ms": None,
        "profile": {"status": "none", "type": None, "env": None},
        "utilization": None,
        "autoscaler": None,
        "load_test": None,
        "labels": None,
    }


def clusters_from_traces(surfaces: List[Surface], extra: List[str]) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    """Cluster entries as the traces show them. Returns them with the names the backend would not accept."""
    clusters: Dict[str, Dict[str, Any]] = {}
    refused: List[str] = []
    sampled = [s for s in surfaces if s.traces]

    def entry(name: str) -> Optional[Dict[str, Any]]:
        if not CLUSTER_NAME.match(name):
            if name not in refused:
                refused.append(name)
            return None
        return clusters.setdefault(name, new_cluster())

    held: Dict[str, Counter] = defaultdict(Counter)
    parties: Dict[str, Counter] = defaultdict(Counter)
    for s in sampled:
        for name in s.seen:
            c = entry(name)
            if c is None:
                continue
            c["traced"] = "server_spans"
            # Absent from a trace is a share of zero in that trace: the mean is over every trace of the surface.
            c["path_share_pct"] = {**(c["path_share_pct"] or {}), s.name: pct(s.share.get(name, 0.0), s.traces)}
            c["traces_seen"] = {**(c["traces_seen"] or {}), s.name: s.seen[name]}
            c["slowest_call_ms"] = max(c["slowest_call_ms"] or 0, ms(s.slowest_us[name]) or 0)
            held[name].update(s.held.get(name, {}))
            parties[name].update(s.parties.get(name, {}))
    for name, h in held.items():
        on_path = sum(h.values())
        if on_path:
            c = clusters[name]
            c["outside_wait_pct"] = pct(h["outside"], on_path)
            c["storage_wait_pct"] = pct(h["storage"], on_path)
            c["untraced_wait_pct"] = pct(h["untraced"], on_path)
            # Waiting on a traced callee outside the callee's server span: the network, a queue in front
            # of the callee, or a server span that closed before the answer went out.
            c["call_gap_pct"] = pct(h["call_gap"], on_path)
            if parties[name]:
                c["outside_party"] = parties[name].most_common(1)[0][0]
    # Clusters seen only as time their callers wait: no server spans in any trace.
    for s in sampled:
        for name, share in s.client_only_share.items():
            c = entry(name)
            if c is None or c["traced"] == "server_spans":
                continue
            c["traced"] = "client_spans_only"
            c["caller_wait_pct"] = {**(c["caller_wait_pct"] or {}), s.name: pct(share, s.traces)}
            c["calls_from_callers_per_request"] = round(
                (c["calls_from_callers_per_request"] or 0) + s.client_only_calls[name] / s.traces, 1
            )
    for name in extra:
        entry(name)
    return clusters, refused


def merged_names(surfaces: List[Surface], clusters: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Clusters whose trace tags were cut back to the cluster name: how many tags, and a few of them."""
    tags: Dict[str, Set[str]] = defaultdict(set)
    for s in surfaces:
        for cluster, names in s.tags.items():
            tags[cluster].update(names)
    return {c: {"tags": len(names), "such_as": sorted(names)[:3]} for c, names in sorted(tags.items()) if c in clusters}


# --------------------------------------------------------------------------- profiles


def cpu_by_category(
    tree: Dict[str, Any], categories: List[Tuple[str, Pattern[str]]], is_app: Optional[Callable[[str], bool]]
) -> Dict[str, float]:
    """Share of the samples per cost category, each sample counted once.

    A frame's own samples go to the nearest category frame at or above it. An application frame in
    between ends that: what runs under application code is the application's. Without application
    patterns (is_app is None) nothing is passed down, and only the category frames' own samples count,
    which is a lower bound.

    A source that could not return the whole tree marks what it left out with a child that has
    "unresolved": true. Those samples go to no category, so every share is a lower bound by at most
    unresolved_pct(tree).
    """
    total = tree.get("value") or 0
    if total <= 0:
        return {}
    samples: Counter = Counter()
    kinds: Dict[str, str] = {}

    def kind(name: str) -> str:
        k = kinds.get(name)
        if k is None:
            k = next((c for c, rx in categories if rx.search(name)), "") or ("app" if is_app and is_app(name) else "")
            kinds[name] = k
        return k

    stack: List[Tuple[Dict[str, Any], str]] = [(tree, "")]
    while stack:
        n, owner = stack.pop()
        if n.get("unresolved"):
            continue
        kids = n.get("children") or []
        k = kind(n.get("name") or "")
        if k == "app":
            owner = ""
        elif k:
            owner = k
        elif is_app is None:
            owner = ""
        own = (n.get("value") or 0) - sum(c.get("value") or 0 for c in kids)
        if owner and own > 0:
            samples[owner] += own
        stack.extend((c, owner) for c in kids)
    return {c: round(100 * v / total, 1) for c, v in samples.most_common() if round(100 * v / total, 1) > 0}


def unresolved_pct(tree: Dict[str, Any]) -> float:
    """Share of the samples a source marked as left out of the tree."""
    total = tree.get("value") or 0
    left_out = 0
    stack = [tree]
    while stack:
        n = stack.pop()
        if n.get("unresolved"):
            left_out += n.get("value") or 0
        else:
            stack.extend(n.get("children") or [])
    return round(100 * left_out / total, 1) if total > 0 else 0.0


def event_loop_shares(
    tree: Dict[str, Any], loops: Optional[Pattern[str]], is_app: Optional[Callable[[str], bool]]
) -> Dict[str, Optional[float]]:
    """How much of the CPU runs on event loops, and how much of that is the service's own work.

    Everything under the first frame that runs an event loop is on the loop. The service's own work
    there is what runs under the first application frame below it; the rest is the runtime reading,
    writing and dispatching. Without application patterns (is_app is None) that split cannot be made
    and the own-work share is null.

    What a source left out of the tree ("unresolved") is counted apart: under a loop frame it can be
    either, so its share of the loop's samples is written next to the own-work share. Where nothing
    the source returned is on an event loop and it left samples out, whether there is a loop is not
    known, and the share is null instead of zero.
    """
    total = tree.get("value") or 0
    if loops is None or total <= 0:
        return {}
    known: Dict[str, Tuple[bool, bool]] = {}
    runs_a_loop = loops.search

    def kind(name: str) -> Tuple[bool, bool]:
        found = known.get(name)
        if found is None:
            found = known[name] = (bool(runs_a_loop(name)), bool(is_app and is_app(name)))
        return found

    on_loop = own = left_out = left_out_on_loop = 0
    stack: List[Tuple[Dict[str, Any], bool]] = [(tree, False)]
    while stack:
        n, inside = stack.pop()
        value = n.get("value") or 0
        if n.get("unresolved"):
            left_out += value
            left_out_on_loop += value if inside else 0
            continue
        runs_loop, app = kind(n.get("name") or "")
        if inside and app:
            own += value  # and everything under it, whatever the source returned of it
            continue
        if not inside and runs_loop:
            inside = True
            on_loop += value
        stack.extend((c, inside) for c in n.get("children") or [])
    if on_loop <= 0:
        none: Optional[float] = None if left_out > 0 else 0.0
        return {"event_loop_cpu_pct": none, "event_loop_app_cpu_pct": None, "event_loop_unresolved_pct": None}
    return {
        "event_loop_cpu_pct": round(100 * on_loop / total, 1),
        "event_loop_app_cpu_pct": round(100 * own / on_loop, 1) if is_app else None,
        "event_loop_unresolved_pct": round(100 * left_out_on_loop / on_loop, 1),
    }


def profile_env(service: str, stands_in: bool, evidence: Evidence) -> str:
    named = next((env for env, rx in evidence.env_patterns if rx.search(service)), None)
    return named or ("stand_in" if stands_in else "prod")


def file_name(cluster: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", cluster)


def profile_of(
    cluster: str,
    src: Any,
    profiled: Set[str],
    cfg: tf.Config,
    evidence: Evidence,
    window: Tuple[dt.datetime, dt.datetime],
    out_dir: Optional[str],
) -> Dict[str, Any]:
    """The profile entry of one cluster. Only the cluster's own profile, or the stand-in the config
    names for it, is used: a profile of a cluster that merely has a similar name is not evidence."""
    none = {"status": "none", "type": None, "env": None}
    own, stand_in = evidence.alias(cluster), cfg.proxy_overrides.get(cluster)
    tried: List[str] = []
    for service in [s for s in (own, stand_in) if s]:
        if service not in profiled:
            continue
        tried.append(service)
        try:
            outcome, tree, note = tf.fetch_profile(src, service, *window)
        except Exception as e:  # noqa: BLE001 -- one cluster's profile must not stop the others
            outcome, tree, note = "error", None, f"{type(e).__name__}: {clip_text(e, 300)}"
        if outcome != "ok" or tree is None:
            none["note"] = f"{service}: {note or outcome}"
            continue
        app_configured = bool(cfg.app_prefixes) or len(cfg.app_patterns) > 1
        is_app = (lambda name: cfg.match_app(name) is not None) if app_configured else None
        summary = tf.profile_summary(tree, cfg, set(), top=10)
        entry = {
            "status": "ok",
            "type": "cpu",
            "env": profile_env(service, service != own, evidence),
            "service": service,
            "stands_in": service != own,
            "window": f"{tf.iso(window[0])}/{tf.iso(window[1])}",
            "source": "fetched",
            "samples": tree.get("value"),
            "app_cpu_pct": summary["app_pct"] if app_configured else None,
            "cpu_by_category_pct": cpu_by_category(tree, evidence.categories, is_app),
            "category_method": (
                "nearest category frame, ended by application frames" if app_configured else "category frames only"
            ),
            # Over zero, the source left part of the tree out: every share above is a lower bound by up to this much.
            "unresolved_pct": unresolved_pct(tree),
            # CPU on event loops, the share of it that is the service's own work, and the share the source left out.
            **event_loop_shares(tree, evidence.event_loops, is_app),
            "top_self": [{"frame": f["frame"][:300], "pct": f["pct"]} for f in summary["top_self"]],
            "path": None,
        }
        if out_dir:
            os.makedirs(os.path.join(out_dir, "profiles"), exist_ok=True)
            entry["path"] = f"profiles/{file_name(cluster)}.json"
            with open(os.path.join(out_dir, entry["path"]), "w") as f:
                json.dump(tf.prune_tree(tree, 0.0005), f)
        return entry
    if not tried:
        none["note"] = "not profiled"
    return none


# --------------------------------------------------------------------------- cluster facts


def merge_facts(clusters: Dict[str, Dict[str, Any]], facts: Dict[str, Any], label: str) -> None:
    """Put what a source knows into the cluster entries. A later source overrides an earlier one
    field by field, and null never overrides a value."""
    for name, known in (facts.get("clusters") or {}).items():
        c = clusters.get(name)
        if c is None or not isinstance(known, dict):
            continue  # a source answers for the clusters of the bundle, it does not add any
        for section in FACT_SECTIONS:
            values = known.get(section)
            if not isinstance(values, dict):
                continue
            merged = dict(c.get(section) or {})
            merged.update({k: v for k, v in values.items() if v is not None and k != "sources"})
            merged["sources"] = sorted(set(merged.get("sources") or []) | {label})
            c[section] = merged
        for field in FACT_FIELDS:
            if known.get(field) is not None:
                c[field] = known[field]


def merge_call_facts(
    calls: List[Dict[str, Any]], facts: Dict[str, Any], label: str, only: Optional[Set[Tuple[str, str]]] = None
) -> int:
    """Put what a source knows about the calls from one cluster to another into the call entries.

    A fact names the caller and the callee, and an op when it is about one operation only. It is
    written to the entries traces already gave; a source adds no calls. ``only`` limits it to the
    pairs that were asked about. Returns how many entries it wrote to.
    """
    written = 0
    known_facts = facts.get("calls")
    for known in known_facts if isinstance(known_facts, list) else []:
        if not isinstance(known, dict):
            continue
        pair = (known.get("caller"), known.get("callee"))
        if only is not None and pair not in only:
            continue
        stated = {field: known[field] for field in CALL_FACTS if isinstance(known.get(field), bool)}
        for call in calls if stated else []:
            if (call.get("caller"), call.get("callee")) != pair:
                continue
            if known.get("op") is not None and call.get("op") != known["op"]:
                continue
            call.update(stated)
            call["sources"] = sorted(set(call.get("sources") or []) | {label})
            written += 1
    return written


def fill_cost(clusters: Dict[str, Dict[str, Any]], rates: Dict[str, float]) -> List[str]:
    """Dollars a year for clusters that have hosts and instance types but no cost: hosts x the rate of
    the mix x the hours of a year. Returns the instance types that have no rate."""
    unpriced: Set[str] = set()
    for c in clusters.values():
        u = c.get("utilization")
        if not isinstance(u, dict) or u.get("usd_per_year") is not None or not is_number(u.get("hosts")):
            continue
        types = u.get("instance_types") or []
        mix = u.get("instance_mix") or ({types[0]: 1} if len(types) == 1 else {})
        weight = sum(mix.values()) if mix else 0
        if weight <= 0:
            continue
        missing = [t for t in mix if not is_number(rates.get(t))]
        if missing:
            unpriced.update(missing)
            continue
        per_host = sum(rates[t] * n / weight for t, n in mix.items())
        u["usd_per_year"] = int(round(u["hosts"] * per_host * HOURS_PER_YEAR))
        u["cost_basis"] = f"{u['hosts']:,} hosts x ${per_host:.4f} an hour x {HOURS_PER_YEAR:,} hours"
    return sorted(unpriced)


def read_profiles(
    names: List[str],
    clusters: Dict[str, Dict[str, Any]],
    cfg: tf.Config,
    evidence: Evidence,
    registry: Registry,
    ctx: Context,
    out_dir: Optional[str],
    keep: bool = False,
) -> Tuple[str, str, int]:
    """Read one profile for each named cluster into its entry.

    Returns the type of the profile source, the window read, and how many of the clusters have no
    profile after it. With ``keep``, a profile an entry already has stays when the fresh read finds none.
    """
    window = (ctx.now - dt.timedelta(hours=evidence.profile_hours), ctx.now)
    kind = evidence.profile_source.get("type", "studio_api")
    if kind not in registry.profile_sources:
        raise ValueError(f"evidence.profile_source: unknown type {kind}")
    src = registry.profile_sources[kind](evidence.profile_source, ctx)
    profiled = set(profiled_services(src))
    with ThreadPoolExecutor(max_workers=cfg.profile_workers) as pool:
        done = pool.map(lambda n: profile_of(n, src, profiled, cfg, evidence, window, out_dir), names)
        for name, profile in zip(names, done):
            had = (clusters[name].get("profile") or {}).get("status") == "ok"
            if profile["status"] == "ok" or not (keep and had):
                clusters[name]["profile"] = profile
    without = sum(1 for n in names if (clusters[n].get("profile") or {}).get("status") != "ok")
    return kind, f"{tf.iso(window[0])}/{tf.iso(window[1])}", without


# --------------------------------------------------------------------------- the bundle


def build(
    cfg: tf.Config,
    evidence: Evidence,
    es: Optional[tf.ZipkinES],
    registry: Registry,
    out_dir: Optional[str],
    only_surfaces: Optional[List[str]] = None,
    traces: Optional[int] = None,
    with_profiles: bool = True,
    with_sources: bool = True,
    now: Optional[dt.datetime] = None,
) -> Dict[str, Any]:
    """Sample the traces, read the profiles and the cluster facts, and return the evidence file."""
    now = now or dt.datetime.now(dt.timezone.utc)
    ctx = Context(cfg, evidence, now)
    seed = int(now.timestamp() // 3600)  # a rerun within the hour reads the same requests
    missing: List[str] = []
    windows: Dict[str, str] = {}
    sources: Dict[str, Any] = {}

    # Traces.
    surfaces: List[Surface] = []
    surface_meta: Dict[str, Dict[str, Any]] = {}
    for spec in evidence.surfaces:
        name = spec["name"]
        if only_surfaces and name not in only_surfaces:
            continue
        want = int(traces or spec.get("traces") or evidence.traces_per_surface)
        surface = Surface(name)
        surfaces.append(surface)
        used: List[str] = []
        read = 0
        try:
            if es is None:
                raise LookupError("no trace store")
            for tid, entry_id in sample_traces(es, cfg, evidence, spec, want, seed):
                if surface.traces >= want:
                    break
                read += 1
                try:
                    found = analyze_trace(es.trace(tid, None), cfg, evidence, spec, entry_id)
                except LookupError:
                    continue
                if found:
                    surface.add(found)
                    used.append(tid)
        except Exception as e:  # noqa: BLE001 -- one surface must not stop the others
            missing.append(f"traces: surface {name}: {type(e).__name__}: {clip_text(e, 300)}")
        log(f"traces: surface {name}: {surface.traces} of {want} wanted, {read} read")
        selectors = ("root", "platform", "service", "cluster", "op", "tags", "entry")
        surface_meta[name] = {
            "traces": surface.traces,
            "traces_read": read,  # the ones not used do not hold the request the surface means
            "source": "fetched",
            "selected_by": {k: spec[k] for k in selectors if k in spec},
            # The request lasts until the work of the entry's process ends, which can be after its span closed.
            "request_ms_mean": ms(mean(surface.totals_us)),
            "entry_span_ms_mean": ms(mean(surface.spans_us)),
            "traces_longer_than_entry_span": sum(
                1 for total, recorded in zip(surface.totals_us, surface.spans_us) if total > recorded + SLACK_US
            ),
            "trace_ids": used,
        }
        if surface.traces < want:
            missing.append(f"traces: surface {name}: {surface.traces} usable traces of {want} wanted")
    if not evidence.surfaces:
        missing.append("traces: no surface is configured (evidence.surfaces)")
    sampled = [s for s in surfaces if s.traces]
    if sampled:
        first = min(s.first_us for s in sampled if s.first_us is not None)
        last = max(s.last_us for s in sampled if s.last_us is not None)
        windows["traces"] = f"{tf.iso(tf.us_to_dt(first))}/{tf.iso(tf.us_to_dt(last))}"
        sources["traces"] = "trace store"

    clusters, refused = clusters_from_traces(surfaces, evidence.extra_clusters)
    if refused:
        missing.append(f"clusters: {len(refused)} names left out because the backend would not accept them")
    calls = sorted(
        (c for s in sampled for c in s.call_entries()),
        key=lambda c: (-c["path_share_pct"], -c["calls_per_request"], c["caller"], c["callee"], c["op"]),
    )
    calls_left_out = max(0, len(calls) - evidence.max_calls)
    calls = calls[: evidence.max_calls]

    # Profiles: one per cluster that serves requests.
    if with_profiles and clusters:
        try:
            wanted = [n for n, c in clusters.items() if c["traced"] != "client_spans_only"]
            kind, windows["profiles"], without = read_profiles(wanted, clusters, cfg, evidence, registry, ctx, out_dir)
            sources["profiles"] = kind
            if without:
                missing.append(f"profiles: {without} of {len(wanted)} clusters have no profile in the window")
            log(f"profiles: {len(wanted) - without} of {len(wanted)} clusters")
        except Exception as e:  # noqa: BLE001 -- the bundle is still worth having without profiles
            missing.append(f"profiles: {type(e).__name__}: {clip_text(e, 300)}")
    elif clusters:
        missing.append("profiles: not read (--no-profiles)")

    # Cluster facts: utilization, cost, autoscaler settings, owners.
    rates: Dict[str, float] = {}
    used_sources: List[str] = []
    if with_sources and clusters:
        for i, options in enumerate(evidence.sources):
            kind = options.get("type", "")
            label = options.get("label") or kind
            try:
                if kind not in registry.sources:
                    raise ValueError(f"unknown type {kind!r}")
                facts = registry.sources[kind](options, ctx)(sorted(clusters), ctx)
                merge_facts(clusters, facts, label)
                merge_call_facts(calls, facts, label)
                rates.update({t: r for t, r in (facts.get("rates_usd_per_hour") or {}).items() if is_number(r)})
                missing += [f"{label}: {clip_text(m)}" for m in facts.get("missing") or []]
                used_sources.append(label)
            except Exception as e:  # noqa: BLE001 -- one source must not stop the others
                missing.append(f"evidence.sources[{i}] ({label}): {type(e).__name__}: {clip_text(e, 300)}")
        unpriced = fill_cost(clusters, rates)
        if unpriced:
            missing.append(f"cost: no rate for {', '.join(unpriced[:10])}")
    if used_sources:
        sources["cluster_facts"] = used_sources
        windows["utilization"] = f"{tf.iso(ctx.utilization_start)}/{tf.iso(ctx.utilization_end)}"

    def have(test: Callable[[Dict[str, Any]], bool]) -> int:
        return sum(1 for c in clusters.values() if test(c))

    def util(c: Dict[str, Any], field: str) -> bool:
        return is_number((c.get("utilization") or {}).get(field))

    coverage = {
        "clusters": len(clusters),
        "with_server_spans": have(lambda c: c["traced"] == "server_spans"),
        "client_spans_only": have(lambda c: c["traced"] == "client_spans_only"),
        "with_profile": have(lambda c: c["profile"]["status"] == "ok"),
        "with_cpu_utilization": have(lambda c: util(c, "cpu_avg_pct") and util(c, "cpu_p95_pct")),
        "with_cost": have(lambda c: util(c, "usd_per_year")),
        "with_autoscaler": have(lambda c: isinstance(c.get("autoscaler"), dict)),
        "with_owner": have(lambda c: bool(c.get("owner"))),
        "calls": len(calls),
        "calls_left_out": calls_left_out,
    }
    for what, field in (
        ("utilization", "with_cpu_utilization"),
        ("cost", "with_cost"),
        ("autoscaler settings", "with_autoscaler"),
        ("owner", "with_owner"),
    ):
        if clusters and coverage[field] < len(clusters):
            missing.append(f"{what}: known for {coverage[field]} of {len(clusters)} clusters")
    if clusters and not have(lambda c: isinstance(c.get("load_test"), dict)):
        missing.append("load tests: none supplied")
    return {
        "built": {"at": tf.iso(now), "by": f"evidence_bundle {VERSION}"},
        "windows": windows,
        "sources": sources,
        "surfaces": surface_meta,
        "clusters": clusters,
        "calls": calls,
        "name_map": {n: evidence.alias(n) for n in clusters if evidence.alias(n) != n},
        "merged_names": merged_names(sampled, clusters),
        "coverage": coverage,
        "missing": missing,
    }


# --------------------------------------------------------------------------- the second pass


def deep_dive(
    bundle: Dict[str, Any],
    work: List[Any],
    cfg: tf.Config,
    evidence: Evidence,
    registry: Registry,
    out_dir: Optional[str],
    with_profiles: bool = True,
    now: Optional[dt.datetime] = None,
) -> Dict[str, Any]:
    """Fetch what an analyzer's open findings wait on, for the clusters they name and no others.

    ``work`` is the ``deep_dive`` list of an analyzer's result: what is needed ("disk_io",
    "compression_transfer", "call_dependencies", ...) and for which clusters and calls. Each need
    goes to the sources under config "evidence.deep_dive_sources" that list it in "answers", and a
    source is asked about those clusters only. What it returns is merged into the bundle like any
    other cluster fact. A need a fresh profile answers ("event_loop") is read from the profile
    source as well. The names in the list are text from an analyzer: a name the bundle does not
    already have is ignored, so the second pass adds facts and never clusters or calls.

    The bundle is changed in place and returned. What was fetched, from which source and for how
    many clusters, is kept under "deep_dives". ``now`` is the end of the windows the sources read:
    the command line passes the time the bundle was built, so both passes cover the same windows.
    """
    now = now or dt.datetime.now(dt.timezone.utc)
    ctx = Context(cfg, evidence, now)
    clusters, calls = bundle.get("clusters") or {}, bundle.get("calls") or []
    have_calls = {(c.get("caller"), c.get("callee")) for c in calls}
    fetched: List[Dict[str, Any]] = []
    missing: List[str] = []
    for entry in work:
        if not isinstance(entry, dict) or not isinstance(entry.get("needs"), str):
            continue
        needs = entry["needs"][:100]
        named, wanted_pairs = entry.get("clusters"), entry.get("calls")
        named = named if isinstance(named, list) else []
        wanted_pairs = wanted_pairs if isinstance(wanted_pairs, list) else []
        names = sorted({n for n in named if isinstance(n, str) and n in clusters})
        pairs = {
            (p[0], p[1])
            for p in wanted_pairs
            if isinstance(p, list) and len(p) == 2 and all(isinstance(x, str) for x in p) and (p[0], p[1]) in have_calls
        }
        if not names:
            continue
        record: Dict[str, Any] = {"needs": needs, "clusters": len(names), "sources": []}
        ctx.deep_dive = {"needs": needs, "clusters": names, "calls": sorted(pairs)}
        subset = {n: clusters[n] for n in names}

        if needs in PROFILE_NEEDS and with_profiles:
            try:
                servers = [n for n in names if clusters[n].get("traced") != "client_spans_only"]
                kind, _, without = read_profiles(servers, clusters, cfg, evidence, registry, ctx, out_dir, keep=True)
                record["sources"].append(f"profiles ({kind})")
                if without:
                    missing.append(f"{needs}: {without} of {len(servers)} clusters have no profile in the window")
            except Exception as e:  # noqa: BLE001 -- one need must not stop the others
                missing.append(f"{needs}: profiles: {type(e).__name__}: {clip_text(e, 300)}")

        for i, options in enumerate(evidence.deep_dive_sources):
            if needs not in (options.get("answers") or []):
                continue
            kind = options.get("type", "")
            label = options.get("label") or kind
            try:
                if kind not in registry.sources:
                    raise ValueError(f"unknown type {kind!r}")
                facts = registry.sources[kind](options, ctx)(names, ctx)
                merge_facts(subset, facts, label)
                merge_call_facts(calls, facts, label, only=pairs)
                missing += [f"{label}: {clip_text(m)}" for m in facts.get("missing") or []]
                record["sources"].append(label)
            except Exception as e:  # noqa: BLE001 -- one source must not stop the others
                missing.append(f"evidence.deep_dive_sources[{i}] ({label}): {type(e).__name__}: {clip_text(e, 300)}")
        if not record["sources"]:
            missing.append(f"{needs}: nothing is configured that answers it ({len(names)} clusters wait on it)")
        fetched.append(record)
        log(f"deep dive: {needs}: {len(names)} clusters, from {', '.join(record['sources']) or 'nothing'}")
    bundle.setdefault("deep_dives", []).append(
        {"at": tf.iso(now), "by": f"evidence_bundle {VERSION}", "fetched": fetched, "missing": missing}
    )
    return bundle


def built_at(bundle: Dict[str, Any]) -> Optional[dt.datetime]:
    """When the first pass ran. The second pass reads the same windows, so one file never mixes two weeks."""
    try:
        at = dt.datetime.strptime(str((bundle.get("built") or {}).get("at")), "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None
    return at.replace(tzinfo=dt.timezone.utc)


def second_pass(
    result_path: str, cfg: tf.Config, evidence: Evidence, registry: Registry, out_dir: str, with_profiles: bool
) -> int:
    path = os.path.join(out_dir, "bundle.json")
    with open(path) as f:
        bundle = json.load(f)
    with open(result_path) as f:
        result = json.load(f)
    work = result.get("deep_dive") if isinstance(result, dict) else None
    if not isinstance(work, list):
        log(f"{result_path}: has no 'deep_dive' list; it is the result of an analyzer run on {path}")
        return 2
    deep_dive(bundle, work, cfg, evidence, registry, out_dir, with_profiles=with_profiles, now=built_at(bundle))
    with open(path, "w") as f:
        json.dump(bundle, f, indent=1)
    for m in bundle["deep_dives"][-1]["missing"]:
        log(f"  missing  {m}")
    print(path)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True, help="the trace report config, with an 'evidence' section")
    ap.add_argument("--out-dir", required=True, help="where bundle.json and the profiles go")
    ap.add_argument("--surface", action="append", help="build only this surface (repeatable)")
    ap.add_argument("--traces", type=int, help="traces per surface, over the config")
    ap.add_argument("--no-profiles", action="store_true")
    ap.add_argument("--no-sources", action="store_true", help="skip utilization, cost, autoscaler and owner sources")
    ap.add_argument(
        "--deep-dive",
        metavar="RESULT",
        help="the second pass: read bundle.json in --out-dir, fetch what the 'deep_dive' list of this analyzer"
        " result names, for the clusters it names, and write bundle.json back",
    )
    args = ap.parse_args()

    cfg = tf.Config(args.config)
    evidence = Evidence(args.config)
    registry = Registry()
    for plugin in evidence.plugins:
        registry.load_plugin(plugin)
    os.makedirs(args.out_dir, exist_ok=True)
    if args.deep_dive:
        return second_pass(args.deep_dive, cfg, evidence, registry, args.out_dir, not args.no_profiles)
    bundle = build(
        cfg,
        evidence,
        tf.ZipkinES(cfg),
        registry,
        args.out_dir,
        only_surfaces=args.surface,
        traces=args.traces,
        with_profiles=not args.no_profiles,
        with_sources=not args.no_sources,
    )
    path = os.path.join(args.out_dir, "bundle.json")
    with open(path, "w") as f:
        json.dump(bundle, f, indent=1)
    coverage = bundle["coverage"]
    log(
        f"{coverage['clusters']} clusters: {coverage['with_server_spans']} with server spans,"
        f" {coverage['client_spans_only']} seen only through callers, {coverage['with_profile']} with a profile,"
        f" {coverage['with_cpu_utilization']} with utilization, {coverage['with_cost']} with cost;"
        f" {coverage['calls']} call patterns"
    )
    for m in bundle["missing"]:
        log(f"  missing  {m}")
    print(path)
    return 0 if bundle["clusters"] else 1


if __name__ == "__main__":
    sys.exit(main())
