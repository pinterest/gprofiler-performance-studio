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

import os

CONFIG_PROFILES_ROOTDIR = os.getenv("CONFIG_PROFILES_ROOTDIR", "/data/profiles")
TEMP_DIR = os.getenv("TEMP_FILES_DIR", "/data/temp")
FLAMEGRAPH_PATH = os.getenv("FLAMEGRAPH_PATH", "./FlameGraph")

GPROFILER_API_KEY = "GPROFILER-API-KEY"
GPROFILER_SERVICE_NAME = "GPROFILER-SERVICE-NAME"

APP_LOG_FILE_PATH = os.getenv("APP_LOG_FILE_PATH", "backend-logs/log.log")
APP_LOG_LEVEL = os.getenv("APP_LOG_LEVEL", "DEBUG")

SQS_INDEXER_QUEUE_URL = os.getenv("SQS_INDEXER_QUEUE_URL", "")
# boto3 uses as a default sqs url https://queue.amazonaws.com/
# it's a legacy url and doesn't work with private interface for example, this parameter can control the exact url
SQS_ENDPOINT_URL = os.getenv("SQS_ENDPOINT_URL", None)
QUERY_API_BASE_URL = os.getenv("QUERY_API_BASE_URL")

AWS_DEFAULT_REGION = os.getenv("AWS_DEFAULT_REGION", "us-east-1")
STACKS_COUNT_DEFAULT = int(os.getenv("STACKS_COUNT_DEFAULT", 10000))

REST_VERIFY_TLS = os.getenv("REST_VERIFY_TLS", "TRUE").upper() not in ["FALSE", "0"]
REST_CERTIFICATE_PATH = os.getenv("REST_CERTIFICATE_PATH", REST_VERIFY_TLS)
REST_USERNAME = os.getenv("REST_USERNAME", "")
REST_PASSWORD = os.getenv("REST_PASSWORD", "")

SLACK_BOT_TOKEN = os.getenv("SLACK_BOT_TOKEN")

# Default Slack channels - can be overridden via SLACK_CHANNELS environment variable
# Format: comma-separated list of channel names (e.g., "#general,#alerts,#notifications")
DEFAULT_SLACK_CHANNELS = ["#gprofiler-notifications"]
SLACK_CHANNELS = os.getenv("SLACK_CHANNELS", ",".join(DEFAULT_SLACK_CHANNELS)).split(",")

# Metrics Publisher Configuration
# Enable/disable metrics publishing to metrics agent (similar to gprofiler agent metrics)
# Metrics agent handles batching/queuing on its end, so we send synchronously
METRICS_ENABLED = os.getenv("METRICS_ENABLED", "false").lower() in ["true", "1", "yes"]
METRICS_AGENT_URL = os.getenv("METRICS_AGENT_URL", "tcp://localhost:18126")
METRICS_SERVICE_NAME = os.getenv("METRICS_SERVICE_NAME", "gprofiler-webapp")
METRICS_SLI_UUID = os.getenv("METRICS_SLI_UUID", None)

BACKEND_ROOT = os.path.dirname(os.path.realpath(__file__))

# Guardrail on large profiling starts: a start request -- or all the starts of one bulk call together --
# that resolves to more hosts than MAX_START_REQUEST_HOSTS is rejected, dry runs included. Stops are never
# limited. Starts above START_CONFIRMATION_HOSTS ask for an extra confirmation in the UI.
MAX_START_REQUEST_HOSTS = int(os.getenv("MAX_START_REQUEST_HOSTS", 1000))
START_CONFIRMATION_HOSTS = int(os.getenv("START_CONFIRMATION_HOSTS", 100))
PROFILING_SUPPORT_CONTACT = os.getenv("PROFILING_SUPPORT_CONTACT", "the gProfiler support team")

# S3 key prefix (after S3_PATH_PREFIX) where trace reports are published
TRACE_REPORTS_S3_PREFIX = os.getenv("TRACE_REPORTS_S3_PREFIX", "trace_reports").strip("/")

# Per-worker threadpool size for sync route handlers (Starlette/anyio default: 40).
# Caps concurrent requests per worker; requests beyond GPROFILER_POSTGRES_POOL_SIZE
# wait for a pooled DB connection. 0 keeps the framework default.
WEBAPP_THREAD_POOL_SIZE = int(os.getenv("GPROFILER_WEBAPP_THREAD_POOL_SIZE", 0))

# Efficiency opportunities (docs/EFFICIENCY_OPPORTUNITIES.md).
# The policy file experts own: how far each rule may go, and who may vet and prioritize. Unset uses the
# one shipped with the backend, which keeps every rule at expert review.
OPPORTUNITY_POLICY_PATH = os.getenv("OPPORTUNITY_POLICY_PATH", "")
# A request header that a proxy in front of the backend sets to the signed-in user. When set, people are
# named by it. When unset, the backend has no way to know who is asking and takes the name sent with
# each action as it is; the experts and leaders lists in the policy file then stop mistakes, not misuse.
OPPORTUNITY_USER_HEADER = os.getenv("OPPORTUNITY_USER_HEADER", "")
# Shared secret for the stations that write for agents and schedulers (runs, verifier verdicts, advance,
# ticket sync), sent as X-Opportunity-Station-Token. Unset leaves those calls open, like the rest of the API.
OPPORTUNITY_STATION_TOKEN = os.getenv("OPPORTUNITY_STATION_TOKEN", "")
# Where the opportunity pages are reached, for the link from a ticket back to the evidence.
OPPORTUNITY_UI_BASE_URL = os.getenv("OPPORTUNITY_UI_BASE_URL", "")
# Ticket workflow. Without a base URL and a token no tickets are filed; accepted opportunities wait.
OPPORTUNITY_JIRA_BASE_URL = os.getenv("OPPORTUNITY_JIRA_BASE_URL", "")
OPPORTUNITY_JIRA_TOKEN = os.getenv("OPPORTUNITY_JIRA_TOKEN", "")
OPPORTUNITY_JIRA_USER = os.getenv("OPPORTUNITY_JIRA_USER", "")  # set for basic auth; unset sends a bearer token
OPPORTUNITY_JIRA_ISSUE_TYPE = os.getenv("OPPORTUNITY_JIRA_ISSUE_TYPE", "Task")
# Which project gets an owner's tickets: a JSON object of owner -> project key, and a project for everyone
# else. The project never comes from a finding or an evidence file.
OPPORTUNITY_TICKET_PROJECTS = os.getenv("OPPORTUNITY_TICKET_PROJECTS", "{}")
OPPORTUNITY_TICKET_DEFAULT_PROJECT = os.getenv("OPPORTUNITY_TICKET_DEFAULT_PROJECT", "")
# Closing a ticket with one of these resolutions is the owner declining the opportunity.
OPPORTUNITY_DECLINED_RESOLUTIONS = [
    r.strip()
    for r in os.getenv("OPPORTUNITY_DECLINED_RESOLUTIONS", "Won't Do,Won't Fix,Declined").split(",")
    if r.strip()
]
