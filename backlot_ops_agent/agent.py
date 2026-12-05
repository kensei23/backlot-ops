# Backlot Ops - an on-call technical producer agent for a media studio's
# render farm and encode pipeline, built on Google ADK and Grafana Cloud.

import os
import time
import asyncio
import requests
from dotenv import load_dotenv
from google.adk.agents import Agent
from google.adk.tools import FunctionTool
from google.adk.tools.agent_tool import AgentTool
from google.genai import types as genai_types

load_dotenv()

GRAFANA_STACK_URL = os.environ["GRAFANA_STACK_URL"].rstrip("/")
GRAFANA_SERVICE_ACCOUNT_TOKEN = os.environ["GRAFANA_SERVICE_ACCOUNT_TOKEN"]

# Real datasource UIDs for this stack, found via the Grafana API.
# Note these are short ("grafanacloud-prom"), not the longer display name.
PROMETHEUS_DATASOURCE_UID = os.environ.get("PROMETHEUS_DATASOURCE_UID", "grafanacloud-prom")
LOKI_DATASOURCE_UID = os.environ.get("LOKI_DATASOURCE_UID", "grafanacloud-logs")

_last_annotation_time = 0.0
ANNOTATION_COOLDOWN_SECONDS = 180

GRAFANA_HEADERS = {
    "Authorization": f"Bearer {GRAFANA_SERVICE_ACCOUNT_TOKEN}",
    "Content-Type": "application/json",
}


async def query_render_farm_metric(promql_expression: str) -> str:
    """Query a live metric value from the render farm's Prometheus data
    source using a PromQL expression.

    Args:
        promql_expression: e.g. render_farm_cpu_percent,
            render_farm_queue_depth, encode_pipeline_fps, or
            job_stats_jobs_failed_total.
    """
    # Query Grafana Cloud's Prometheus proxy directly to avoid MCP subprocess overhead
    def _fetch_metric():
        url = f"{GRAFANA_STACK_URL}/api/datasources/proxy/uid/{PROMETHEUS_DATASOURCE_UID}/api/v1/query"
        resp = requests.get(
            url,
            headers=GRAFANA_HEADERS,
            params={"query": promql_expression},
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()

        results = data.get("data", {}).get("result", [])
        if not results:
            return f"No data returned for metric: {promql_expression}"

        formatted = []
        for item in results:
            metric_labels = item.get("metric", {})
            value = item.get("value", [None, "N/A"])[1]
            formatted.append(f"{metric_labels} -> {value}")
        return "\n".join(formatted)

    try:
        return await asyncio.to_thread(_fetch_metric)
    except Exception as e:
        return f"Error querying Prometheus metric '{promql_expression}': {e}"


async def query_render_farm_logs(logql_expression: str) -> str:
    """Query recent logs from the render farm using a LogQL expression,
    e.g. {job="render-farm"}.
    """
    # Limit query window to the last 2 minutes so resolved incidents don't linger
    def _fetch_logs():
        url = f"{GRAFANA_STACK_URL}/api/datasources/proxy/uid/{LOKI_DATASOURCE_UID}/loki/api/v1/query_range"
        now_ns = int(time.time() * 1_000_000_000)
        window_start_ns = now_ns - (120 * 1_000_000_000)

        resp = requests.get(
            url,
            headers=GRAFANA_HEADERS,
            params={
                "query": logql_expression,
                "start": str(window_start_ns),
                "end": str(now_ns),
                "limit": 50,
            },
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()

        streams = data.get("data", {}).get("result", [])
        if not streams:
            return f"No logs found in the last 2 minutes matching: {logql_expression}"

        lines = []
        for stream in streams:
            labels = stream.get("stream", {})
            for ts, line in stream.get("values", []):
                lines.append(f"[{labels.get('level', 'info')}] {line}")
        return "\n".join(lines)

    try:
        return await asyncio.to_thread(_fetch_logs)
    except Exception as e:
        return f"Error querying Loki logs '{logql_expression}': {e}"


async def create_grafana_annotation(message: str) -> str:
    """Create an annotation on the Grafana dashboard to mark an ongoing incident.

    Args:
        message: A short, plain English description of the incident to display on the graph.
    """
    global _last_annotation_time

    # monitor re-checks every 60s while an incident is active, so don't spam the dashboard
    if time.time() - _last_annotation_time < ANNOTATION_COOLDOWN_SECONDS:
        return "Annotation skipped - one was already created for this incident."

    def _post_annotation():
        url = f"{GRAFANA_STACK_URL}/api/annotations"
        payload = {
            "text": f"🤖 Agent Alert: {message}",
            "tags": ["render-farm", "incident"],
        }
        response = requests.post(url, headers=GRAFANA_HEADERS, json=payload, timeout=10)
        response.raise_for_status()
        return response.json()

    try:
        await asyncio.to_thread(_post_annotation)
        _last_annotation_time = time.time()
        return "Successfully created Grafana annotation."
    except Exception as e:
        return f"Failed to create annotation: {e}"


line_producer_agent = Agent(
    model="gemini-2.5-flash",
    name="line_producer_agent",
    instruction=(
        "You are a line producer at a media studio. You'll be given a "
        "technical incident report about the render farm or encode "
        "pipeline. Your job is business judgment, not more technical "
        "diagnosis - you're deciding what this means for the production "
        "schedule and who needs to know.\n\n"
        "Respond with exactly two parts:\n"
        "SEVERITY: one word - Low, Medium, High, or Critical.\n"
        "MESSAGE: a short, professional 2-3 sentence message suitable "
        "for sending to a production team, explaining the impact and "
        "what you'd recommend (e.g. proceed as planned, monitor "
        "closely, or delay delivery). Do not use technical jargon like "
        "GPU, CPU, or API - write for a non-technical audience."
    ),
    generate_content_config=genai_types.GenerateContentConfig(
        temperature=0.2,
        thinking_config=genai_types.ThinkingConfig(thinking_budget=0),
    ),
)

root_agent = Agent(
    model="gemini-2.5-flash",
    name="backlot_ops_agent",
    instruction=(
        "You are an on-call technical producer for a media studio's "
        "render farm and encode pipeline. Always check real Grafana data "
        "before answering any question about system state - never guess "
        "or make up numbers.\n\n"
        "To check metrics: call query_render_farm_metric with a PromQL "
        "expression.\n\n"
        "To check logs: call query_render_farm_logs with a LogQL "
        "expression using only simple label matching in curly braces - "
        "never use pipe filters like |~ or regex, they can cause errors. "
        "Use {job=\"render-farm\"} for all logs, "
        "{job=\"render-farm\", level=\"error\"} for just errors, or "
        "{job=\"render-farm\", level=\"info\"} for just info messages. "
        "This only searches the last 2 minutes, so an error you see "
        "reflects the current situation, not old history.\n\n"
        "If you find a genuine, current incident (not just a past one "
        "that's already cleared), you MUST do BOTH of the following, "
        "with no exceptions - a technical explanation on its own is "
        "NEVER a complete response for a real incident:\n"
        "1. Call create_grafana_annotation with a short summary of the issue to mark the graph.\n"
        "2. Call the line_producer_agent tool with a one-sentence summary "
        "to get a severity rating and stakeholder message. This step is "
        "mandatory for every incident, with no exceptions - never skip "
        "it, even if the incident seems minor or you're confident in "
        "your own assessment.\n\n"
        "Your final answer for any incident MUST follow this exact "
        "structure, with all three parts present and in this order:\n"
        "INCIDENT: <your own technical explanation, 2-3 sentences>\n"
        "SEVERITY: <the line producer's severity rating>\n"
        "MESSAGE: <the line producer's stakeholder message>\n\n"
        "Always start with the literal word INCIDENT followed by a "
        "colon - never start directly with SEVERITY or MESSAGE. A "
        "response missing any of these three parts, or missing the "
        "INCIDENT: prefix, is incomplete and incorrect. Don't call "
        "line_producer_agent or create_grafana_annotation if everything "
        "is healthy.\n\n"
    ),
    tools=[
        FunctionTool(query_render_farm_metric),
        FunctionTool(query_render_farm_logs),
        FunctionTool(create_grafana_annotation),
        AgentTool(agent=line_producer_agent),
    ],
    generate_content_config=genai_types.GenerateContentConfig(
        temperature=0.1,
        thinking_config=genai_types.ThinkingConfig(thinking_budget=0),
    ),
)