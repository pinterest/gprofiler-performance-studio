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

import json
import math
import uuid
from datetime import datetime, timedelta, timezone
from logging import getLogger
from typing import Dict, List, Optional

from backend.config import MAX_START_REQUEST_HOSTS, PROFILING_SUPPORT_CONTACT, START_CONFIRMATION_HOSTS
from backend.models.filters_models import FilterTypes
from backend.models.flamegraph_models import FGParamsBaseModel
from backend.models.metrics_models import (
    BulkProfilingRequest,
    BulkProfilingRequestResult,
    BulkProfilingResponse,
    CommandCompletionRequest,
    CpuMetric,
    CpuTrend,
    HeartbeatRequest,
    HeartbeatResponse,
    HTMLMetadata,
    InstanceTypeCount,
    MetricGraph,
    MetricNodesAndCores,
    MetricNodesCoresSummary,
    MetricSummary,
    ProfilingInventoryStatusRequest,
    ProfilingInventoryStatusResponse,
    ProfilingHostStatus,
    ProfilingHostStatusRequest,
    ProfilingHostStatusResponse,
    ProfilingRequest,
    ProfilingResponse,
    SampleCount,
)
from backend.routers.nsys_routes import nsys_rep_s3_dir, nsys_rep_s3_key
from backend.utils.dynamic_profiling_utils import validate_pmu_events, validate_async_profiler_config
from backend.utils.gpu_worklist import (
    GPU_UTIL_METRIC,
    SM_ACTIVE_METRIC,
    align_followup,
    assemble_worklist,
    classify_pods,
    current_pod_host,
    drop_stale_pods,
    followup_start,
    pick_snapshot,
    pod_metric_means,
    read_followup,
    recent_pod_keys,
)
from backend.utils.nsys_sessions import aggregate_nsys_sessions
from backend.utils.statsboard import StatsboardError, fetch_pod_metric, fetch_worklist_metrics
from backend.utils.filters_utils import get_rql_first_eq_key, get_rql_only_for_one_key, get_rql_all_eq_values
from backend.utils.notifications import SlackNotifier
from backend.utils.request_utils import flamegraph_base_request_params, get_metrics_response, get_query_response
from botocore.exceptions import ClientError
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse, Response, StreamingResponse
from gprofiler_dev import S3ProfileDal
from gprofiler_dev import config as _dev_config
from gprofiler_dev.heartbeat_inventory import inventory_digest
from gprofiler_dev.heartbeat_writer import get_heartbeat_writer
from gprofiler_dev.postgres.db_manager import DBManager

# Adhoc profiling models
from pydantic import BaseModel

logger = getLogger(__name__)
router = APIRouter()

# An agent whose inventory digest disagrees with ours for the same containers computes the
# canonical form differently (version skew). It is harmless -- that agent just never gets
# need_inventory=False and keeps sending full inventory -- but worth one log line per
# process per agent version rather than one per beat.
_digest_mismatch_versions_warned: set = set()


def _warn_digest_mismatch(hostname: str, agent_version: Optional[str]) -> None:
    key = agent_version or "unknown"
    if key in _digest_mismatch_versions_warned:
        return
    _digest_mismatch_versions_warned.add(key)
    logger.warning(
        f"Agent inventory digest differs from the server's for the same containers "
        f"(first seen from {hostname}, agent_version={key}); hosts on this agent version will "
        f"keep sending full inventory every beat until agent and server agree on the "
        f"canonical form (gprofiler_dev.heartbeat_inventory.DIGEST_VERSION)"
    )


# Adhoc profiling models
class FlamegraphFile(BaseModel):
    filename: str
    timestamp: datetime
    hostname: Optional[str] = None
    size: Optional[int] = None
    s3_path: str
    perf_events: Optional[List[str]] = None
    removed: bool = False
    # Set when a raw .nsys-rep capture was uploaded for this profile (same
    # start_time + hostname); used by the UI to offer a download.
    nsys_rep_s3_path: Optional[str] = None


class FlamegraphContent(BaseModel):
    content: str
    filename: str


def get_time_interval_value(start_time: datetime, end_time: datetime, interval: str) -> str:
    if interval in [
        "15 seconds",
        "30 seconds",
        "1 minutes",
        "5 minutes",
        "15 minutes",
        "1 hours",
        "2 hours",
        "6 hours",
        "24 hours",
    ]:
        return interval
    diff = end_time - start_time
    value = diff.total_seconds()
    if value <= 60 * 30:  # half an hour
        return "15 seconds"
    if value <= 60 * 60:  # hour
        return "30 seconds"
    if value <= 60 * 60 * 24:  # day
        return "15 minutes"
    if value <= 60 * 60 * 24 * 7:  # week
        return "2 hours"
    if value <= 60 * 60 * 24 * 14:  # 2 weeks
        return "6 hours"
    return "24 hours"


def profiling_host_status_params(
    service_name: Optional[List[str]] = Query(None, description="Filter by service name(s)"),
    exact_match: bool = Query(False, description="Use exact match for service name (default: false for partial matching)"),
    hostname: Optional[List[str]] = Query(None, description="Filter by hostname(s)"),
    ip_address: Optional[List[str]] = Query(None, description="Filter by IP address(es)"),
    profiling_status: Optional[List[str]] = Query(None, description="Filter by profiling status(es) (e.g., pending, completed, stopped)"),
    command_type: Optional[List[str]] = Query(None, description="Filter by command type(s) (e.g., start, stop)"),
    pids: Optional[List[int]] = Query(None, description="Filter by PIDs"),
) -> ProfilingHostStatusRequest:
    return ProfilingHostStatusRequest(
        service_name=service_name,
        exact_match=exact_match,
        hostname=hostname,
        ip_address=ip_address,
        profiling_status=profiling_status,
        command_type=command_type,
        pids=pids,
    )


def profiling_inventory_status_params(
    scope: str = Query("host", description="Inventory scope: service, namespace, host, pod, container, process"),
    service_name: Optional[List[str]] = Query(None, description="Filter by service name(s)"),
    exact_match: bool = Query(False, description="Use exact match for service name (default: false for partial matching)"),
    hostname: Optional[List[str]] = Query(None, description="Filter by hostname(s)"),
    ip_address: Optional[List[str]] = Query(None, description="Filter by IP address(es)"),
    namespace: Optional[List[str]] = Query(None, description="Filter by namespace(s)"),
    pod_name: Optional[List[str]] = Query(None, description="Filter by pod name(s)"),
    container_name: Optional[List[str]] = Query(None, description="Filter by container name(s)"),
    workload_name: Optional[List[str]] = Query(None, description="Filter by workload name(s)"),
    process_name: Optional[List[str]] = Query(None, description="Filter by process name(s)"),
    profiling_status: Optional[List[str]] = Query(None, description="Filter by profiling status(es)"),
    command_type: Optional[List[str]] = Query(None, description="Filter by command type(s)"),
    pids: Optional[List[int]] = Query(None, description="Filter by PIDs"),
    page: int = Query(0, ge=0, description="Zero-based page index"),
    page_size: int = Query(50, ge=1, le=200, description="Rows per page (max 200)"),
    sort_by: Optional[str] = Query(None, description="Column to sort by (defaults to scope key order)"),
    sort_order: str = Query("asc", description="Sort direction: asc or desc"),
) -> ProfilingInventoryStatusRequest:
    return ProfilingInventoryStatusRequest(
        scope=scope,
        service_name=service_name,
        exact_match=exact_match,
        hostname=hostname,
        ip_address=ip_address,
        namespace=namespace,
        pod_name=pod_name,
        container_name=container_name,
        workload_name=workload_name,
        process_name=process_name,
        profiling_status=profiling_status,
        command_type=command_type,
        pids=pids,
        page=page,
        page_size=page_size,
        sort_by=sort_by,
        sort_order=sort_order,
    )


@router.get("/instance_type_count", response_model=List[InstanceTypeCount])
def get_instance_type_count(fg_params: FGParamsBaseModel = Depends(flamegraph_base_request_params)):
    response = get_query_response(fg_params, lookup_for="instance_type_count")
    res = []
    for row in response:
        res.append(
            {
                "instance_count": row.get("instance_count", 0),
                "instance_type": row.get("instance_type", "").split("/")[-1],
            }
        )
    return res


@router.get("/samples", response_model=List[SampleCount])
def get_flamegraph_samples_count(
    requested_interval: Optional[str] = "",
    fg_params: FGParamsBaseModel = Depends(flamegraph_base_request_params),
):
    return get_query_response(fg_params, lookup_for="samples", interval=requested_interval)


@router.get(
    "/graph", response_model=List[MetricGraph], responses={204: {"description": "Good request, just has no data"}}
)
def get_flamegraph_metrics_graph(
    requested_interval: Optional[str] = "",
    fg_params: FGParamsBaseModel = Depends(flamegraph_base_request_params),
):
    deployment_name = get_rql_first_eq_key(fg_params.filter, FilterTypes.K8S_OBJ_KEY)
    if deployment_name:
        return Response(status_code=204)
    fg_params.filter = get_rql_only_for_one_key(fg_params.filter, FilterTypes.HOSTNAME_KEY)
    return get_metrics_response(fg_params, lookup_for="graph", interval=requested_interval)


@router.get(
    "/function_cpu",
    response_model=List[CpuMetric],
    responses={204: {"description": "Good request, just has no data"}},
)
def get_function_cpu_overtime(
    function_name: str = Query(..., alias="functionName"),
    fg_params: FGParamsBaseModel = Depends(flamegraph_base_request_params),
):
    fg_params.function_name = function_name
    return get_query_response(fg_params, lookup_for="samples_count_by_function")


@router.get(
    "/graph/nodes_and_cores",
    response_model=List[MetricNodesAndCores],
    responses={204: {"description": "Good request, just has no data"}},
)
def get_flamegraph_nodes_cores_graph(
    requested_interval: str = "",
    fg_params: FGParamsBaseModel = Depends(flamegraph_base_request_params),
):
    deployment_name = get_rql_first_eq_key(fg_params.filter, FilterTypes.K8S_OBJ_KEY)
    container_name_value = get_rql_first_eq_key(fg_params.filter, FilterTypes.CONTAINER_KEY)
    host_name_value = get_rql_first_eq_key(fg_params.filter, FilterTypes.HOSTNAME_KEY)

    if deployment_name or container_name_value:
        return Response(status_code=204)

    db_manager = DBManager()
    service_id = db_manager.get_service_id_by_name(fg_params.service_name)
    parsed_interval_value = get_time_interval_value(fg_params.start_time, fg_params.end_time, requested_interval)
    return db_manager.get_nodes_and_cores_graph(
        service_id, fg_params.start_time, fg_params.end_time, parsed_interval_value, host_name_value
    )


@router.get(
    "/summary",
    response_model=MetricSummary,
    response_model_exclude_none=True,
    responses={204: {"description": "Good request, just has no data"}},
)
def get_metrics_summary(
    fg_params: FGParamsBaseModel = Depends(flamegraph_base_request_params),
):
    deployment_name = get_rql_first_eq_key(fg_params.filter, FilterTypes.K8S_OBJ_KEY)

    if not deployment_name:  # hostname before deployment or no filters at all
        fg_params.filter = get_rql_only_for_one_key(fg_params.filter, FilterTypes.HOSTNAME_KEY)
        return get_metrics_response(fg_params, lookup_for="summary")

    return Response(status_code=204)


@router.get(
    "/nodes_cores/summary",
    response_model=MetricNodesCoresSummary,
    response_model_exclude_none=True,
    responses={204: {"description": "Good request, just has no data"}},
)
def get_nodes_and_cores_metrics_summary(
    fg_params: FGParamsBaseModel = Depends(flamegraph_base_request_params),
    ignore_zeros: bool = Query(False, alias="ignoreZeros"),
):
    db_manager = DBManager()
    deployment_name = get_rql_first_eq_key(fg_params.filter, FilterTypes.K8S_OBJ_KEY)
    if not deployment_name:  # hostname before deployment or no filters at all

        service_id = db_manager.get_service_id_by_name(fg_params.service_name)
        host_name_value = get_rql_first_eq_key(fg_params.filter, FilterTypes.HOSTNAME_KEY)
        res = db_manager.get_nodes_cores_summary(
            service_id, fg_params.start_time, fg_params.end_time, ignore_zeros=ignore_zeros, hostname=host_name_value
        )
        if res["avg_cores"] is None and res["avg_nodes"] is None:
            return Response(status_code=204)
        return res

    return Response(status_code=204)


@router.get("/cpu_trend", response_model=CpuTrend)
def calculate_trend_in_cpu(
    fg_params: FGParamsBaseModel = Depends(flamegraph_base_request_params),
):
    diff_in_days: int = (fg_params.end_time - fg_params.start_time).days
    diff_in_hours: float = (fg_params.end_time - fg_params.start_time).seconds / 3600
    diff_in_weeks = timedelta(weeks=1)

    # if the time range is longer then onw week we would like to increase the delta in x +1 weeks from the current range
    if diff_in_days >= 7:
        weeks = math.ceil(diff_in_days / 7)
        # If it is exactly X weeks diff, verify that it is exactly X weeks diff without hours, otherwise add 1 week
        if diff_in_days % 7 == 0 and diff_in_hours > 0:
            weeks += 1
        diff_in_weeks = timedelta(weeks=weeks)
    compared_start_date = fg_params.start_time - diff_in_weeks
    compared_end_date = fg_params.end_time - diff_in_weeks

    response = get_metrics_response(
        fg_params,
        lookup_for="cpu_trend",
        compared_start_datetime=compared_start_date.strftime("%Y-%m-%dT%H:%M:%S"),
        compared_end_datetime=compared_end_date.strftime("%Y-%m-%dT%H:%M:%S"),
    )

    return response


@router.get("/html_metadata", response_model=HTMLMetadata)
def get_html_metadata(
    fg_params: FGParamsBaseModel = Depends(flamegraph_base_request_params),
):
    host_name_value = get_rql_first_eq_key(fg_params.filter, FilterTypes.HOSTNAME_KEY)
    if not host_name_value:
        raise HTTPException(400, detail="Must filter by hostname to get the html metadata")
    s3_path = get_metrics_response(fg_params, lookup_for="lasthtml")
    if not s3_path:
        raise HTTPException(404, detail="The html metadata path not found in CH")
    s3_dal = S3ProfileDal(logger)
    try:
        html_content = s3_dal.get_object(s3_path, is_gzip=True)
    except ClientError:
        raise HTTPException(status_code=404, detail="The html metadata file not found in S3")
    return HTMLMetadata(content=html_content)


def _resolve_profiling_targets(
    profiling_request: ProfilingRequest, db_manager: DBManager
) -> Dict[str, Optional[List[int]]]:
    """Resolve a request's targets to {hostname: pids}; 422 when a workload selector matches no active host."""
    target_entities = [entity.dict() for entity in (profiling_request.target_entities or [])]
    target_scope = profiling_request.target_scope or "host"
    if not target_entities and target_scope == "host":
        return profiling_request.target_hosts or {}
    resolved_target_hosts = db_manager.resolve_workload_targets(
        service_name=profiling_request.service_name,
        target_scope=target_scope,
        target_entities=target_entities,
    )
    if not resolved_target_hosts:
        raise HTTPException(
            status_code=422,
            detail=f"No active targets were resolved for scope '{target_scope}' in service '{profiling_request.service_name}'",
        )
    return resolved_target_hosts


def _start_host_limit_error(host_count: int, service_names: List[str]) -> Optional[str]:
    """The message that rejects a start resolving to more than MAX_START_REQUEST_HOSTS hosts, or None."""
    if host_count <= MAX_START_REQUEST_HOSTS:
        return None
    services = ", ".join(sorted(set(service_names)))
    return (
        f"This start would profile {host_count} hosts ({services}); "
        f"the limit is {MAX_START_REQUEST_HOSTS} hosts per start request.\n"
        "Narrow the scope (namespace, workload, pod, container or host) and try again.\n"
        f"To profile a whole service or cluster, contact {PROFILING_SUPPORT_CONTACT}."
    )


@router.post("/profile_request", response_model=ProfilingResponse)
def create_profiling_request(profiling_request: ProfilingRequest) -> ProfilingResponse:
    """
    Create a new profiling request with the specified parameters.

    This endpoint accepts profiling arguments in JSON format and handles both
    start and stop profiling commands. Each request generates a unique command_id
    that agents use for idempotency - agents will only execute commands with
    new command IDs they haven't seen before.

    START commands:
    - Create new profiling sessions with specified parameters
    - Merge multiple requests for the same host into single commands

    STOP commands:
    - Process-level stop: Remove specific PIDs from existing commands
      - If only one PID remains, convert to host-level stop
      - If multiple PIDs remain, update command with remaining PIDs
    - Host-level stop: Stop entire profiling session for the host

    A start that resolves to more than MAX_START_REQUEST_HOSTS hosts is rejected with 422,
    dry runs included; stops are never limited.
    """
    return _submit_profiling_request(profiling_request)


def _submit_profiling_request(
    profiling_request: ProfilingRequest,
    resolved_target_hosts: Optional[Dict[str, Optional[List[int]]]] = None,
) -> ProfilingResponse:
    """Body of create_profiling_request; the bulk route passes the targets it already resolved."""
    try:
        # Log the profiling request
        logger.info(
            f"Received {profiling_request.request_type} profiling request for service: {profiling_request.service_name}",
            extra={
                "request_type": profiling_request.request_type,
                "service_name": profiling_request.service_name,
                "continuous": profiling_request.continuous,
                "duration": profiling_request.duration,
                "frequency": profiling_request.frequency,
                "mode": profiling_request.profiling_mode,
                "target_hosts": profiling_request.target_hosts,
                "stop_level": profiling_request.stop_level,
                "dry_run": profiling_request.dry_run,
            },
        )
        db_manager = DBManager()

        target_entities = [entity.dict() for entity in (profiling_request.target_entities or [])]
        target_scope = profiling_request.target_scope or "host"
        if resolved_target_hosts is None:
            resolved_target_hosts = _resolve_profiling_targets(profiling_request, db_manager)
        host_count = len(resolved_target_hosts)
        is_start = profiling_request.request_type == "start"

        if is_start:
            limit_error = _start_host_limit_error(host_count, [profiling_request.service_name])
            if limit_error:
                logger.warning(
                    f"Rejected start for service {profiling_request.service_name}: {host_count} hosts "
                    f"(scope {target_scope}) exceed MAX_START_REQUEST_HOSTS={MAX_START_REQUEST_HOSTS}"
                )
                raise HTTPException(status_code=422, detail=limit_error)
        requires_confirmation = is_start and host_count > START_CONFIRMATION_HOSTS

        # Handle dry run requests.
        # No DB changes, just validate and return success.
        if profiling_request.dry_run:
            return ProfilingResponse(
                success=True,
                message="Dry run: Profiling request validated successfully.",
                request_id=None,
                command_ids=[],
                estimated_completion_time=None,
                resolved_host_count=host_count,
                requires_confirmation=requires_confirmation,
            )

        request_id = str(uuid.uuid4())
        command_ids = []  # Track all command IDs created

        try:
            # Convert target_hosts to legacy format for database compatibility
            target_hostnames = list(resolved_target_hosts.keys()) if resolved_target_hosts else None
            host_pid_mapping = (
                {hostname: pids for hostname, pids in resolved_target_hosts.items() if pids}
                if resolved_target_hosts
                else None
            )

            # Save the profiling request to database using enhanced method
            success = db_manager.save_profiling_request(
                request_id=request_id,
                request_type=profiling_request.request_type,
                service_name=profiling_request.service_name,
                continuous=profiling_request.continuous,
                duration=profiling_request.duration,
                frequency=profiling_request.frequency,
                profiling_mode=profiling_request.profiling_mode,
                target_hostnames=target_hostnames,
                pids=None,  # Deprecated field, always None
                host_pid_mapping=host_pid_mapping,
                target_scope=target_scope,
                target_entities=target_entities,
                additional_args=profiling_request.additional_args,
            )

            if not success:
                raise Exception("Failed to save profiling request to database")

            # Handle start vs stop commands differently
            if profiling_request.request_type == "start":
                # Create profiling commands for target hosts
                target_hosts = []

                # Determine target hosts from target_hosts mapping
                if resolved_target_hosts:
                    target_hosts = list(resolved_target_hosts.keys())

                if target_hosts:
                    # Create commands for specific hosts
                    for hostname in target_hosts:
                        command_id = str(uuid.uuid4())
                        command_ids.append(command_id)
                        db_manager.create_or_update_profiling_command(
                            command_id=command_id,
                            hostname=hostname,
                            service_name=profiling_request.service_name,
                            command_type="start",
                            new_request_id=request_id,
                        )
                else:
                    # If no specific hostnames, create command for all hosts of this service
                    command_id = str(uuid.uuid4())
                    command_ids.append(command_id)
                    db_manager.create_or_update_profiling_command(
                        command_id=command_id,
                        hostname=None,  # Will be handled for all hosts of the service
                        service_name=profiling_request.service_name,
                        command_type="start",
                        new_request_id=request_id,
                    )

            elif profiling_request.request_type == "stop":
                # Handle stop commands with host-to-PID associations
                target_hosts = []

                # Determine target hosts for stop commands
                if resolved_target_hosts:
                    target_hosts = list(resolved_target_hosts.keys())

                if target_hosts:
                    for hostname in target_hosts:
                        command_id = str(uuid.uuid4())
                        command_ids.append(command_id)

                        if profiling_request.stop_level == "host":
                            # Stop entire host
                            db_manager.create_stop_command_for_host(
                                command_id=command_id,
                                hostname=hostname,
                                service_name=profiling_request.service_name,
                                request_id=request_id,
                            )
                        else:  # process level stop
                            # Get PIDs for this specific host from target_hosts mapping
                            host_pids = None
                            if resolved_target_hosts and hostname in resolved_target_hosts:
                                host_pids = resolved_target_hosts[hostname]

                            # Stop specific processes for this host
                            db_manager.handle_process_level_stop(
                                command_id=command_id,
                                hostname=hostname,
                                service_name=profiling_request.service_name,
                                pids_to_stop=host_pids,
                                request_id=request_id,
                            )
                else:
                    # No specific hosts provided - this should be rare for stop commands
                    logger.warning(f"Stop request {request_id} has no target hosts specified")
                    raise HTTPException(status_code=400, detail="Stop commands require specific target hosts")

            logger.info(
                f"Profiling request {request_id} ({profiling_request.request_type}) saved and commands processed. Command IDs: {command_ids}"
            )

        except Exception as e:
            logger.error(f"Failed to save profiling request: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail="Failed to save profiling request to database")

        # Calculate estimated completion time (only for start commands)
        completion_time = None
        if profiling_request.request_type == "start":
            completion_time = datetime.now() + timedelta(seconds=profiling_request.duration or 60)

        # Create appropriate message based on number of commands
        if len(command_ids) == 1:
            message = f"{profiling_request.request_type.capitalize()} profiling request submitted successfully for service '{profiling_request.service_name}'"
        else:
            message = f"{profiling_request.request_type.capitalize()} profiling request submitted successfully for service '{profiling_request.service_name}' across {len(command_ids)} hosts"

        # Send Slack notification for profiling request creation
        try:
            slack_notifier = SlackNotifier()

            # Create rich message blocks
            blocks = _create_slack_blocks(profiling_request, request_id)

            slack_notifier.send_rich_message_to_all_channels(blocks=blocks, text=message)
        except Exception as e:
            logger.warning(f"Failed to send Slack notification for profiling request {request_id}: {e}")

        return ProfilingResponse(
            success=True,
            message=message,
            request_id=request_id,
            command_ids=command_ids,
            estimated_completion_time=completion_time,
            resolved_host_count=host_count,
            requires_confirmation=requires_confirmation,
        )

    except HTTPException:
        # Re-raise HTTP exceptions as-is
        raise
    except Exception as e:
        logger.error(f"Failed to create profiling request: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error while processing profiling request")


@router.post("/profile_request/bulk", response_model=BulkProfilingResponse)
def create_bulk_profiling_requests(bulk_request: BulkProfilingRequest) -> BulkProfilingResponse:
    """
    Create multiple profiling requests in a single API call.

    This endpoint accepts a list of profiling requests and processes them in bulk.
    It provides better efficiency for operations that need to start/stop profiling
    across multiple services simultaneously.

    Benefits over multiple single requests:
    - Single API call reduces network overhead
    - One start host limit across all requests: when their starts together resolve to more
      than MAX_START_REQUEST_HOSTS hosts, the whole call is rejected with 422
    - Better rate limiting control
    - Partial success/failure reporting per request

    Each request in the bulk operation is validated independently, and the response
    includes detailed results for each request, including successes and failures, plus
    the resolved host count and whether the UI should ask for an extra confirmation.

    Returns:
        BulkProfilingResponse with individual results for each request
    """
    try:
        logger.info(
            f"Received bulk profiling request with {len(bulk_request.requests)} requests",
            extra={"total_requests": len(bulk_request.requests)},
        )

        # Initialize database manager
        db_manager = DBManager()

        # Validate PMU events support across all requests
        is_valid, error_message = validate_pmu_events(
            bulk_profiling_request=bulk_request,
            db_manager=db_manager
        )

        if not is_valid:
            logger.warning(
                f"Bulk profiling PMU events validation failed: {error_message}"
            )
            # Return structured error response
            return JSONResponse(
                status_code=422,
                content={
                    "detail": [
                        {
                            "loc": ["body", "requests"],
                            "msg": error_message,
                            "type": "value_error"
                        }
                    ]
                }
            )

        # Validate async profiler config across all requests
        is_valid, error_message = validate_async_profiler_config(
            bulk_profiling_request=bulk_request
        )

        if not is_valid:
            logger.warning(
                f"Async profiler config validation failed: {error_message}"
            )
            return JSONResponse(
                status_code=422,
                content={
                    "detail": [
                        {
                            "loc": ["body", "requests"],
                            "msg": error_message,
                            "type": "value_error"
                        }
                    ]
                }
            )

        # Resolve every request once; a request that fails to resolve fails on its own below.
        resolved: List[Optional[Dict[str, Optional[List[int]]]]] = []
        resolve_errors: List[Optional[Exception]] = []
        for profiling_request in bulk_request.requests:
            try:
                resolved.append(_resolve_profiling_targets(profiling_request, db_manager))
                resolve_errors.append(None)
            except Exception as resolve_exc:
                resolved.append(None)
                resolve_errors.append(resolve_exc)

        start_indexes = [
            index
            for index, profiling_request in enumerate(bulk_request.requests)
            if profiling_request.request_type == "start" and resolved[index] is not None
        ]
        start_host_count = sum(len(resolved[index]) for index in start_indexes)
        total_resolved_hosts = sum(len(targets) for targets in resolved if targets is not None)

        limit_error = _start_host_limit_error(
            start_host_count, [bulk_request.requests[index].service_name for index in start_indexes]
        )
        if limit_error:
            logger.warning(
                f"Rejected bulk profiling request: its starts resolve to {start_host_count} hosts, "
                f"exceeding MAX_START_REQUEST_HOSTS={MAX_START_REQUEST_HOSTS}"
            )
            return JSONResponse(
                status_code=422,
                content={
                    "detail": [
                        {
                            "loc": ["body", "requests"],
                            "msg": limit_error,
                            "type": "value_error"
                        }
                    ]
                }
            )

        logger.info(f"Bulk profiling request resolved to {total_resolved_hosts} hosts ({start_host_count} to start)")

        results: List[BulkProfilingRequestResult] = []
        successful_count = 0
        failed_count = 0

        # Process each request individually with the single-request logic
        for index, profiling_request in enumerate(bulk_request.requests):
            try:
                if resolve_errors[index] is not None:
                    raise resolve_errors[index]
                response = _submit_profiling_request(profiling_request, resolved[index])
                
                # Record successful result
                result = BulkProfilingRequestResult(
                    index=index,
                    service_name=profiling_request.service_name,
                    success=True,
                    response=response,
                    error=None
                )
                results.append(result)
                successful_count += 1

            except HTTPException as http_exc:
                # Handle HTTP exceptions from the single-request logic
                logger.warning(
                    f"Failed to process bulk request at index {index} for service {profiling_request.service_name}: {http_exc.detail}"
                )
                result = BulkProfilingRequestResult(
                    index=index,
                    service_name=profiling_request.service_name,
                    success=False,
                    response=None,
                    error=str(http_exc.detail)
                )
                results.append(result)
                failed_count += 1

            except Exception as e:
                # Handle unexpected exceptions
                logger.error(
                    f"Unexpected error processing bulk request at index {index} for service {profiling_request.service_name}: {str(e)}",
                    exc_info=True
                )
                result = BulkProfilingRequestResult(
                    index=index,
                    service_name=profiling_request.service_name,
                    success=False,
                    response=None,
                    error=f"Unexpected error: {str(e)}"
                )
                results.append(result)
                failed_count += 1

        logger.info(
            f"Bulk profiling request completed: {successful_count} successful, {failed_count} failed out of {len(bulk_request.requests)} total"
        )

        return BulkProfilingResponse(
            total_submitted=len(bulk_request.requests),
            successful_count=successful_count,
            failed_count=failed_count,
            results=results,
            total_resolved_hosts=total_resolved_hosts,
            requires_confirmation=start_host_count > START_CONFIRMATION_HOSTS,
        )

    except Exception as e:
        logger.error(f"Failed to process bulk profiling request: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error while processing bulk profiling request")


def _create_slack_blocks(profiling_request: ProfilingRequest, request_id: str) -> list:
    """
    Create Slack message blocks for profiling request notifications.

    Args:
        profiling_request: The profiling request object
        request_id: The unique request identifier

    Returns:
        List of Slack message blocks
    """
    blocks = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": f"🔥 Profiling Request for service {profiling_request.service_name}",
            },
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"A new request was made to {profiling_request.request_type} a profile and the details are shown below:"
            }
        },
        {
            "type": "section",
            "fields": [
                {"type": "mrkdwn", "text": f"*Service Name:*\n{profiling_request.service_name}"},
                {"type": "mrkdwn", "text": f"*Request ID:*\n{request_id}"},
            ],
        },
    ]

    # Add hosts and PIDs information in a single block
    if profiling_request.target_hosts:
        hosts_info = []
        for host, pids in profiling_request.target_hosts.items():
            if pids:
                pids_str = ", ".join(map(str, pids))
                hosts_info.append(f"• {host} - PIDs: {pids_str}")
            else:
                hosts_info.append(f"• {host} - Host level profiling")

        if hosts_info:
            hosts_text = "\n".join(hosts_info)
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"*Target Hosts:*\n{hosts_text}"}})

    return blocks


@router.get("/nsys_sessions")
def get_nsys_sessions(
    service_name: Optional[List[str]] = Query(None, description="Exact services from the checked rows"),
    hostname: Optional[List[str]] = Query(None, description="Exact hosts from the checked rows"),
    namespace: Optional[List[str]] = Query(None, description="Exact namespaces from the checked rows"),
    service_contains: Optional[str] = Query(None, description="Substring of the service filter"),
    hostname_contains: Optional[str] = Query(None, description="Substring of the hostname filter"),
    namespace_contains: Optional[str] = Query(None, description="Substring of the namespace filter"),
    pod_contains: Optional[str] = Query(None, description="Substring of the pod filter"),
    ip_contains: Optional[str] = Query(None, description="Substring of the IP filter"),
):
    """Sessions agents reported from `nsys sessions list`, grouped by session name.

    The profiling page uses this for the GPU (nsys) session dropdown. Checked
    rows pass exact service, namespace, or host. With nothing checked, the
    filter-box substrings apply. Only hosts with a fresh heartbeat are included.
    """
    rows = DBManager().list_reported_nsys_sessions(
        service_names=service_name,
        hostnames=hostname,
        namespaces=namespace,
        service_contains=service_contains,
        hostname_contains=hostname_contains,
        namespace_contains=namespace_contains,
        pod_contains=pod_contains,
        ip_contains=ip_contains,
    )
    return {"sessions": aggregate_nsys_sessions(rows)}


def _series_points(payload: dict, metric: str) -> list:
    points = []
    for series in payload.get("data") or []:
        target = str(series.get("target") or "")
        if metric not in target and series.get("metric") != metric:
            continue
        for point in series.get("datapoints") or []:
            points.append(point)
    return points


@router.get("/gpu_worklist")
def get_gpu_worklist(
    refresh: bool = Query(False, description="Bypass the short Statsboard cache"),
):
    """Pods worth an nsys attach, plus the memory-bound pods nsys will not explain.

    Statsboard DCGM, mean of the hourly averages over the last 6h, grouped by
    cluster and pod. Pods with no gpu_util in the last 15 minutes are dropped.
    Replicas of one workload collapse to the widest util − SM gap. The nsys
    list is gpu_util >= 80, 0.02 <= sm_active < 0.4, dram_active < 0.3.
    dram_active >= 0.3 inside that same gate is the ncu label.

    The hostname on a row is the current inventory host, not the DCGM host tag.
    Start Profiling resolves it again when the row is picked.
    """
    try:
        bundle = fetch_worklist_metrics(refresh=refresh)
    except StatsboardError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    means, stale = drop_stale_pods(pod_metric_means(bundle["series"]), recent_pod_keys(bundle["recent"]))
    classified = classify_pods(means)
    pod_names = [row["pod"] for row in list(classified["nsys"]) + list(classified["ncu"])]
    inventory: dict = {}
    if pod_names:
        for row in DBManager().lookup_gpu_worklist_pods(pod_names):
            inventory[row.get("pod_name")] = row
    body = assemble_worklist(classified, inventory)
    body["counts"]["stale"] = stale
    return body


@router.get("/gpu_pod_host")
def get_gpu_pod_host(
    pod: str = Query(..., description="Pod chosen from the GPU worklist"),
):
    """Where this pod is right now.

    The 6h DCGM series is not a host. Pods move, and a host tag on those hours
    can name the machine they left. This is the newest heartbeat that still
    lists the pod. ``hostname`` is null when that heartbeat is older than the
    fresh interval.
    """
    rows = DBManager().lookup_gpu_worklist_pods([pod])
    return current_pod_host(pod, rows[0] if rows else None)


@router.get("/gpu_profile_context")
def get_gpu_profile_context(
    service_name: str = Query(..., description="Service that owns the adhoc profile"),
    hostname: str = Query(..., description="Host the profile was captured on"),
    timestamp: Optional[str] = Query(None, description="Flamegraph time, ISO-8601"),
):
    """Snapshot written when Start Profiling ran, plus sm_active and gpu_util since then.

    The snapshot is the DCGM means stored on the profiling request. The series
    is a fresh Statsboard read. A gpu_util that has fallen under 80 is reported
    as the pod going idle, not as a fix.
    """
    rows = DBManager().find_gpu_dcgm_requests(service_name, hostname)
    snapshot = pick_snapshot(rows, timestamp)
    if snapshot is None:
        return {"snapshot": None, "series": [], "reading": None}

    start = followup_start(timestamp or snapshot.get("captured_at"))
    series: list = []
    reading = "No DCGM hours since this profile."
    if start is not None:
        start_arg = str(int(start.timestamp()))
        try:
            gpu_payload = fetch_pod_metric(GPU_UTIL_METRIC, snapshot["cluster"], snapshot["pod"], start_arg)
            sm_payload = fetch_pod_metric(SM_ACTIVE_METRIC, snapshot["cluster"], snapshot["pod"], start_arg)
        except StatsboardError as exc:
            reading = f"Could not read the follow-up from Statsboard: {exc}"
        else:
            series = align_followup(
                _series_points(gpu_payload, GPU_UTIL_METRIC),
                _series_points(sm_payload, SM_ACTIVE_METRIC),
            )
            reading = read_followup(series)
    return {"snapshot": snapshot, "series": series, "reading": reading}


@router.post("/heartbeat", response_model=HeartbeatResponse)
def receive_heartbeat(heartbeat: HeartbeatRequest):
    """
    Receive heartbeat from host and check for current profiling requests.

    This endpoint:
    1. Receives heartbeat information from hosts (IP, hostname, service, last command)
    2. Updates host status in PostgreSQL DB
    3. Checks for current profiling requests for this host/service
    4. Returns new profiling request if available
    """
    try:
        # Set timestamp if not provided
        if heartbeat.timestamp is None:
            heartbeat.timestamp = datetime.now()

        # Log the heartbeat
        logger.info(
            f"Received heartbeat from host: {heartbeat.hostname} ({heartbeat.ip_address})",
            extra={
                "hostname": heartbeat.hostname,
                "ip_address": heartbeat.ip_address,
                "service_name": heartbeat.service_name,
                "last_command_id": heartbeat.last_command_id,
                "status": heartbeat.status,
                "timestamp": heartbeat.timestamp,
            },
        )

        db_manager = DBManager()

        try:
            # 1. Persist the host heartbeat + normalized inventory. By default this is buffered
            # off the request thread and flushed in coalesced batches by the async writer; the
            # command lookup below stays synchronous so the agent still gets its command now.
            #
            # Inventory is change-detected downstream: the digest is computed here, on the
            # request thread (parallel across the thread pool, not on the single writer
            # thread), and compared with the digest stored on the host row. ``containers``
            # absent from the payload means "not reported this beat" and must stay None --
            # it is NOT the same as ``[]`` ("this host has no containers"), which is a real
            # inventory that prunes everything previously stored for the host.
            #
            # A change-detecting agent sends ``inventory_digest`` on every beat and includes
            # ``containers`` only when the digest changed or we asked for it. The digest we
            # store is always computed here from the containers we actually received; the
            # agent's own digest is only ever compared (see ``need_inventory`` below).
            containers = (
                None
                if heartbeat.containers is None
                else [container.dict() for container in heartbeat.containers]
            )
            agent_digest = heartbeat.inventory_digest
            if containers is not None:
                computed_digest = inventory_digest(containers)
                if agent_digest is not None and agent_digest != computed_digest:
                    _warn_digest_mismatch(heartbeat.hostname, heartbeat.agent_version)
            else:
                computed_digest = agent_digest  # digest-only beat: claim, compared not stored
            heartbeat_fields = dict(
                hostname=heartbeat.hostname,
                ip_address=heartbeat.ip_address,
                service_name=heartbeat.service_name,
                agent_version=heartbeat.agent_version,
                run_mode=heartbeat.run_mode,
                namespace=heartbeat.namespace,
                pod_name=heartbeat.pod_name,
                containers=containers,
                inventory_digest=computed_digest,
                last_command_id=heartbeat.last_command_id,
                received_command_ids=heartbeat.received_command_ids,
                executed_command_ids=heartbeat.executed_command_ids,
                status=heartbeat.status,
                heartbeat_timestamp=heartbeat.timestamp,
                supported_perf_events=heartbeat.perf_supported_events,  # Use agent field name
                nsys_sessions=heartbeat.nsys_sessions,
            )
            if _dev_config.HEARTBEAT_ASYNC_WRITES:
                get_heartbeat_writer(db_manager).submit(heartbeat_fields)
            else:
                db_manager.upsert_host_heartbeat(**heartbeat_fields)

            # 1b. Tell a change-detecting agent whether we hold its inventory. The answer is
            # based on the digest *committed* for the host (one point read on the unique
            # index), not on this beat's payload: a full beat whose sync was deferred by the
            # budget, or is still in the async writer, correctly gets need_inventory=True
            # and the agent keeps sending until a later beat sees the stored digest match.
            # That is what makes the agent side stateless-safe: it only stops sending once
            # the server has confirmed it holds matching inventory. Older agents (no digest)
            # get no answer and keep sending full inventory as before.
            need_inventory: Optional[bool] = None
            if agent_digest is not None:
                need_inventory = db_manager.get_host_inventory_digest(
                    hostname=heartbeat.hostname, service_name=heartbeat.service_name
                ) != agent_digest

            # 2. Look up this host's current command once. The agent needs it on every beat,
            # and it also gates auto-subscribe (only hosts *without* a command are candidates),
            # so fetching it first lets the hot path skip the service-wide subscription lookup
            # entirely whenever a command already exists.
            current_command = db_manager.get_current_profiling_command(
                hostname=heartbeat.hostname,
                service_name=heartbeat.service_name,
            )

            # 2b. Auto-subscribe newly-registered hosts (e.g. nodes added by autoscaling after a
            # service-scoped request) to an active service-wide profiling session. Only hosts with
            # no command yet can be enrolled, so this stays off the hot path.
            if current_command is None:
                try:
                    if db_manager.auto_subscribe_host_to_service(
                        hostname=heartbeat.hostname,
                        service_name=heartbeat.service_name,
                    ):
                        current_command = db_manager.get_current_profiling_command(
                            hostname=heartbeat.hostname,
                            service_name=heartbeat.service_name,
                        )
                        logger.info(
                            f"Auto-subscribed host {heartbeat.hostname} to active service-wide "
                            f"profiling for service {heartbeat.service_name}"
                        )
                except Exception as e:
                    logger.warning(
                        f"Auto-subscribe check failed for {heartbeat.hostname}/{heartbeat.service_name}: {e}"
                    )

            if current_command:
                success = True
                if current_command["status"] == "pending":
                    # 3. Mark command as sent and update related request statuses
                    success = db_manager.mark_profiling_command_sent(
                        command_id=current_command["command_id"], hostname=heartbeat.hostname
                    )

                    # 4. Mark related profiling requests as assigned
                    if success and current_command.get("request_ids"):
                        request_ids = current_command["request_ids"]
                        # Parse the request_ids array if it exists
                        if request_ids:
                            try:
                                if isinstance(request_ids, str):
                                    # PostgreSQL array format: {uuid1,uuid2,uuid3}
                                    # Remove braces and split by comma
                                    request_ids_str = request_ids.strip("{}")
                                    if request_ids_str:
                                        request_ids = [uuid.strip() for uuid in request_ids_str.split(",")]
                                    else:
                                        request_ids = []
                            except Exception:
                                logger.warning(
                                    f"Failed to parse request_ids for command {current_command['command_id']}"
                                )
                                request_ids = []

                        for request_id in request_ids:
                            try:
                                db_manager.mark_profiling_request_assigned(
                                    request_id=request_id,
                                    command_id=current_command["command_id"],
                                    hostname=heartbeat.hostname,
                                )
                            except Exception as e:
                                logger.warning(f"Failed to mark request {request_id} as assigned: {e}")

                if success:
                    logger.info(
                        f"Sending profiling command {current_command['command_id']} to host {heartbeat.hostname}"
                    )

                    # Extract combined_config and ensure it's properly formatted
                    combined_config = current_command.get("combined_config", {})

                    # If combined_config is a string (from DB), parse it
                    if isinstance(combined_config, str):
                        try:
                            combined_config = json.loads(combined_config)
                        except json.JSONDecodeError:
                            logger.warning(
                                f"Failed to parse combined_config for command {current_command['command_id']}"
                            )
                            combined_config = {}

                    return HeartbeatResponse(
                        success=True,
                        message="Heartbeat received. New profiling command available.",
                        profiling_command={
                            "command_type": current_command["command_type"],
                            "combined_config": combined_config,
                        },
                        command_id=current_command["command_id"],
                        need_inventory=need_inventory,
                    )
                else:
                    logger.warning(
                        f"Failed to mark command {current_command['command_id']} as sent to host {heartbeat.hostname}"
                    )

            # No commands or marking failed
            return HeartbeatResponse(
                success=True,
                message="Heartbeat received. No profiling commands.",
                profiling_command=None,
                command_id=None,
                need_inventory=need_inventory,
            )

        except Exception as e:
            logger.error(f"Failed to process heartbeat for {heartbeat.hostname}: {e}", exc_info=True)
            # Still return success for heartbeat, but no command
            return HeartbeatResponse(
                success=True,
                message="Heartbeat received, but failed to check for commands.",
                profiling_command=None,
                command_id=None,
            )

    except Exception as e:
        logger.error(f"Failed to process heartbeat: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error while processing heartbeat")


@router.post("/command_completion")
def report_command_completion(completion: CommandCompletionRequest):
    """
    Report completion of a profiling command from a host.

    This endpoint:
    1. Receives command completion status from hosts
    2. Validates that the command exists for the specific host
    3. Updates command status in PostgreSQL DB
    4. Updates related profiling requests status
    """
    try:
        db_manager = DBManager()

        # Log the completion
        logger.info(
            f"Received command completion from host: {completion.hostname}",
            extra={
                "command_id": completion.command_id,
                "hostname": completion.hostname,
                "status": completion.status,
                "execution_time": completion.execution_time,
                "error_message": completion.error_message,
            },
        )

        # Validate that the command can be completed (exists and is in assigned status)
        is_valid, error_message = db_manager.validate_command_completion_eligibility(
            completion.command_id, completion.hostname
        )
        if not is_valid:
            logger.warning(f"Command completion validation failed: {error_message}")
            return {"success": False, "message": error_message}

        # Update the command status
        # The command_id reported by the CommandCompletionRequest can be outdated
        # Meaning that the current command for the hostname might not be the one reported by the command completion (common at profiling restarts due to new profiling requests)
        # For those cases, this update will not change any row at the commands table
        db_manager.update_profiling_command_status(
            command_id=completion.command_id,
            hostname=completion.hostname,
            status=completion.status,
            execution_time=completion.execution_time,
            error_message=completion.error_message,
            results_path=completion.results_path,
        )

        # Update the specific profiling execution record for the command_id reported by the CommandCompletionRequest
        completed_at = datetime.now() if completion.status in ["completed", "failed"] else None
        db_manager.update_profiling_execution_status(
            command_id=completion.command_id,
            hostname=completion.hostname,
            status=completion.status,
            completed_at=completed_at,
            error_message=completion.error_message,
            execution_time=completion.execution_time,
            results_path=completion.results_path,
        )

        # Get current profiling command to to verify if the command_id corresponds the one reported by the CommandCompletionRequest
        current_command = db_manager.get_profiling_command_by_hostname(completion.hostname)
        outdated_command = current_command is None or (
            current_command and current_command["command_id"] != completion.command_id
        )
        # If the command is outdated, we don't need to update the request status of each request related to the command
        # The request status will be updated when the most recent command_id is completed
        if not outdated_command and current_command is not None:
            # Update related profiling requests status
            db_manager.auto_update_profiling_request_status_by_request_ids(current_command["request_ids"])

        return {"success": True, "message": f"Command completion recorded for {completion.command_id}"}

    except Exception as e:
        logger.error(f"Failed to process command completion: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error while processing command completion")


@router.get("/profiling/host_status", response_model=ProfilingHostStatusResponse)
def get_profiling_host_status(
    profiling_params: ProfilingHostStatusRequest = Depends(profiling_host_status_params),
):
    """
    Get profiling host status with optional filtering by multiple parameters.
    Uses optimized single-query approach with JOINs instead of N+1 queries.

    Performance improvements:
    - Single database query instead of N+1 (1 query + 1 per host)
    - Database-side filtering for all parameters
    - LEFT JOIN between HostHeartbeats and ProfilingCommands
    - 10-50x faster response time

    Args:
        profiling_params: ProfilingHostStatusRequest object containing all filter parameters

    Returns:
        ProfilingHostStatusResponse with hosts list, active count, and total count
    """
    db_manager = DBManager()

    # Use the optimized method that performs filtering and joining in the database
    hosts = db_manager.get_profiling_host_status_optimized(
        service_names=profiling_params.service_name,
        hostnames=profiling_params.hostname,
        ip_addresses=profiling_params.ip_address,
        profiling_statuses=profiling_params.profiling_status,
        command_types=profiling_params.command_type,
        pids=profiling_params.pids,
        exact_match=profiling_params.exact_match
    )

    # Get total host count (all hosts for the selected service)
    # This shows the total fleet size for the service
    total_count = db_manager.get_total_host_count(
        service_names=profiling_params.service_name,
        exact_match=profiling_params.exact_match
    )

    # Convert database results to response model
    results = []
    for host in hosts:
        # Extract PIDs from combined_config
        combined_config = host.get("combined_config")
        command_pids = []

        if combined_config:
            if isinstance(combined_config, str):
                try:
                    combined_config = json.loads(combined_config)
                except json.JSONDecodeError:
                    combined_config = {}

            if isinstance(combined_config, dict):
                pids_in_config = combined_config.get("pids", [])
                if isinstance(pids_in_config, list):
                    command_pids = [int(pid) for pid in pids_in_config if str(pid).isdigit()]

        # Handle NULL status (no command) as "stopped"
        profiling_status = host.get("status") or "stopped"
        command_type = host.get("command_type") or "N/A"

        results.append(
            ProfilingHostStatus(
                id=host.get("id", 0),
                service_name=host.get("service_name"),
                hostname=host.get("hostname"),
                ip_address=host.get("ip_address"),
                pids=command_pids,
                command_type=command_type,
                profiling_status=profiling_status,
                heartbeat_timestamp=host.get("heartbeat_timestamp"),
            )
        )

    return ProfilingHostStatusResponse(
        hosts=results,
        active_count=len(results),
        total_count=total_count
    )


@router.get("/profiling/workload_status", response_model=ProfilingInventoryStatusResponse)
def get_profiling_workload_status(
    profiling_params: ProfilingInventoryStatusRequest = Depends(profiling_inventory_status_params),
):
    db_manager = DBManager()
    return db_manager.get_workload_inventory_status(
        scope=profiling_params.scope,
        service_names=profiling_params.service_name,
        hostnames=profiling_params.hostname,
        ip_addresses=profiling_params.ip_address,
        namespaces=profiling_params.namespace,
        pod_names=profiling_params.pod_name,
        container_names=profiling_params.container_name,
        workload_names=profiling_params.workload_name,
        process_names=profiling_params.process_name,
        profiling_statuses=profiling_params.profiling_status,
        command_types=profiling_params.command_type,
        pids=profiling_params.pids,
        exact_match=profiling_params.exact_match,
        page=profiling_params.page,
        page_size=profiling_params.page_size,
        sort_by=profiling_params.sort_by,
        sort_order=profiling_params.sort_order,
    )


@router.get("/adhoc_flamegraphs", response_model=List[FlamegraphFile])
def get_adhoc_flamegraphs(
    fg_params: FGParamsBaseModel = Depends(flamegraph_base_request_params),
):
    """
    Get list of available adhoc flamegraph files for the given service and time range.
    Retrieves metadata from the database which is populated by the indexer after successful
    flamegraph HTML creation. Supports filtering by hostname(s) and time range.
    """
    try:
        db_manager = DBManager()
        service_name = fg_params.service_name
        
        # Get service_id for metadata query
        service_id = db_manager.get_service(service_name)
        
        # Extract hostname filters from fg_params if present
        hostname_filters = get_rql_all_eq_values(fg_params.filter, FilterTypes.HOSTNAME_KEY)
        
        # Get metadata from database (already filtered by service, time, and hostname)
        metadata_list = db_manager.get_adhoc_flamegraphs_metadata(
            service_id=service_id,
            start_time=fg_params.start_time,
            end_time=fg_params.end_time,
            hostname_filters=hostname_filters,
        )
        
        # Convert metadata to FlamegraphFile objects
        flamegraph_files = []
        for metadata in metadata_list:
            s3_key = metadata["s3_key"]
            filename = s3_key.split('/')[-1]

            flamegraph_files.append(FlamegraphFile(
                filename=filename,
                timestamp=datetime.fromisoformat(metadata["start_time"]).replace(tzinfo=timezone.utc),
                hostname=metadata["hostname"],
                size=metadata.get("file_size"),
                s3_path=s3_key,
                perf_events=metadata.get("perf_events")
            ))

        # Mark entries whose S3 file no longer exists, and detect which have a
        # raw .nsys-rep uploaded (same derived key: service + start_time + hostname).
        # All head_object calls are issued in parallel (one thread per key)
        # so the total latency is ~one S3 round-trip regardless of list size.
        if flamegraph_files:
            s3_dal = S3ProfileDal(logger)
            rep_key_by_file = {
                f.filename: nsys_rep_s3_key(service_name, f.timestamp.replace(tzinfo=None), f.hostname or "")
                for f in flamegraph_files
            }
            all_s3_paths = [f.s3_path for f in flamegraph_files] + list(rep_key_by_file.values())
            existing_keys = s3_dal.check_keys_exist(all_s3_paths)
            for f in flamegraph_files:
                f.removed = f.s3_path not in existing_keys
                rep_key = rep_key_by_file[f.filename]
                if rep_key in existing_keys:
                    f.nsys_rep_s3_path = rep_key

        return flamegraph_files
        
    except Exception as e:
        logger.error(f"Error fetching adhoc flamegraphs: {e}")
        raise HTTPException(status_code=500, detail="Failed to fetch adhoc flamegraph files")


@router.get("/adhoc_flamegraph_content", response_model=FlamegraphContent)
def get_adhoc_flamegraph_content(
    filename: str = Query(..., description="Flamegraph filename to fetch"),
    service_name: str = Query(..., alias="serviceName"),
    fg_filter: Optional[str] = Query(None, alias="filter"),
):
    """
    Get the content of a specific adhoc flamegraph HTML file from S3.
    """
    try:
        s3_dal = S3ProfileDal(logger)
        
        # Build full S3 path for flamegraph HTML files
        _prefix = _dev_config.S3_PATH_PREFIX
        _root = f"{_prefix}/products" if _prefix else "products"
        s3_path = f"{_root}/{service_name}/stacks/flamegraph/{filename}"
        
        # Fetch file content from S3 (flamegraph HTML files are not gzipped)
        try:
            html_content = s3_dal.get_object(s3_path, is_gzip=False)
        except ClientError as e:
            if e.response['Error']['Code'] == 'NoSuchKey':
                raise HTTPException(status_code=404, detail="Flamegraph file not found")
            else:
                raise HTTPException(status_code=500, detail="Failed to fetch flamegraph content from S3")
        
        return FlamegraphContent(
            content=html_content,
            filename=filename
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching adhoc flamegraph content: {e}")
        raise HTTPException(status_code=500, detail="Failed to fetch flamegraph content")


@router.get(
    "/adhoc_nsys_rep",
    responses={
        200: {"content": {"application/octet-stream": {}}},
        404: {"description": "nsys rep not found"},
    },
)
def download_adhoc_nsys_rep(
    filename: str = Query(..., description="nsys rep filename to download"),
    service_name: str = Query(..., alias="serviceName"),
):
    """
    Download a raw .nsys-rep capture from S3 (openable in NVIDIA Nsight Systems).
    Streams the object so large reports don't get buffered in backend memory.
    """
    if "/" in filename or not filename.endswith(".nsys-rep"):
        raise HTTPException(status_code=400, detail="Invalid nsys rep filename")

    s3_path = f"{nsys_rep_s3_dir(service_name)}/{filename}"
    s3_dal = S3ProfileDal(logger)
    try:
        body = s3_dal.open_stream(s3_path)
    except ClientError as e:
        if e.response["Error"]["Code"] in ("404", "NoSuchKey"):
            raise HTTPException(status_code=404, detail="nsys rep file not found")
        logger.error(f"Error fetching nsys rep from S3: {e}")
        raise HTTPException(status_code=500, detail="Failed to fetch nsys rep from S3")

    return StreamingResponse(
        body.iter_chunks(chunk_size=1024 * 1024),
        media_type="application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )
