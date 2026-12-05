# Shared application state and background loops for the deployed service.
#
# This ports the core logic from simulator.py (synthetic data generation)
# and monitor.py (proactive health checks) into reusable async functions,
# so the same behavior runs as background tasks inside the deployed Cloud
# Run service - making the hosted URL self-contained, not dependent on
# anything running on a local machine.
#
# simulator.py and monitor.py remain as standalone scripts for local dev
# and testing - this isn't a replacement for those, it's the same logic
# adapted to run inside main.py's FastAPI app instead.

import asyncio
import os
import random
import time
import re
from datetime import datetime, timezone

import requests
from google.adk.runners import InMemoryRunner
from google.genai import types as genai_types

from backlot_ops_agent.agent import (
    root_agent,
    query_render_farm_metric,
    query_render_farm_logs,
)
from tts import text_to_speech

METRICS_URL = os.environ["GRAFANA_METRICS_URL"].rstrip("/")
METRICS_USERNAME = os.environ["GRAFANA_METRICS_USERNAME"]
METRICS_API_KEY = os.environ["GRAFANA_METRICS_API_KEY"]
LOGS_URL = os.environ["GRAFANA_LOGS_URL"]
LOGS_USERNAME = os.environ["GRAFANA_LOGS_USERNAME"]
LOGS_API_KEY = os.environ["GRAFANA_LOGS_API_KEY"]
METRICS_PUSH_URL = f"{METRICS_URL}/api/v1/push/influx/write"
SEVERITY_RE = re.compile(r"SEVERITY:\s*(\w+)", re.IGNORECASE)
MESSAGE_RE = re.compile(r"MESSAGE:\s*(.+)", re.IGNORECASE | re.DOTALL)

CHECK_INTERVAL_SECONDS = 60
MAX_HISTORY = 20
SEVERITY_RANK = {"Low": 1, "Medium": 2, "High": 3, "Critical": 4}

# Split the agent's raw incident text into a severity label, a short
# technical summary, and the line producer's stakeholder-facing message,
# so the frontend can render them as separate elements instead of one
# unbroken paragraph.
def parse_incident_text(text: str) -> dict:
    severity_match = SEVERITY_RE.search(text)
    message_match = MESSAGE_RE.search(text)

    severity = severity_match.group(1).strip().title() if severity_match else "Unknown"
    message = message_match.group(1).strip() if message_match else text.strip()

    summary = text[:severity_match.start()].strip() if severity_match else ""
    if summary.upper().startswith("INCIDENT:"):
        summary = summary[len("INCIDENT:"):].strip()

    return {"severity": severity, "summary": summary, "message": message}

# In-memory state shared between the background loops and the web dashboard.
# Note: For a production deployment with multiple Cloud Run instances,
# this should be moved to Redis or Firestore.
class AppState:

    def __init__(self):
        self.status = "starting"
        self.last_message = ""
        self.last_summary = ""
        self.last_severity = None
        self.last_check = None
        self.alert_history = []
        self.force_incident_flag = False
        self.audio_url = None
        self._tasks = set() 

    def request_incident(self):
        self.force_incident_flag = True

    def record_check(self, status: str, raw_text: str):
        now = datetime.now(timezone.utc).isoformat()
        was_incident = self.status == "incident"
        self.status = status
        self.last_check = now

        if status == "incident":
            parsed = parse_incident_text(raw_text)
            prev_severity = self.last_severity
            self.last_severity = parsed["severity"]
            self.last_summary = parsed["summary"]
            self.last_message = parsed["message"]

            # same incident still ongoing: only re-announce if severity went up
            if was_incident:
                new_rank = SEVERITY_RANK.get(parsed["severity"], 0)
                old_rank = SEVERITY_RANK.get(prev_severity, 0)
                if new_rank <= old_rank:
                    return

            self.alert_history.append({
                "timestamp": now,
                "severity": parsed["severity"],
                "summary": parsed["summary"],
                "message": parsed["message"],
            })
            self.alert_history = self.alert_history[-MAX_HISTORY:]
            self.audio_url = None
            if parsed["message"]:
                task = asyncio.create_task(self._generate_alert_audio(parsed["message"], now))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
        else:
            self.last_severity = None
            self.last_summary = ""
            self.last_message = raw_text
            self.audio_url = None

    async def _generate_alert_audio(self, message: str, timestamp: str):
        try:
            await asyncio.to_thread(text_to_speech, message, "static/latest_alert.wav")
            # Append timestamp query param so the browser never plays a cached old alert
            self.audio_url = f"/latest_alert.wav?t={int(time.time())}"
            print("[tts] Generated new spoken alert audio")
        except Exception as e:
            print(f"[tts] Failed to generate audio: {e}")


state = AppState()
agent_lock = asyncio.Lock()

# --- Simulator state (ported from simulator.py) ---
sim_data = {
    "cpu_percent": 45.0,
    "active_jobs": 6,
    "queue_depth": 3,
    "encode_fps": 60.0,
    "jobs_completed_total": 0,
    "jobs_failed_total": 0,
}
_incident_active = False
_incident_ticks_remaining = 0


def _send_metrics():
    timestamp_ns = int(time.time() * 1_000_000_000)
    lines = [
        f"render_farm,node=render01 cpu_percent={sim_data['cpu_percent']:.1f},"
        f"active_jobs={sim_data['active_jobs']},queue_depth={sim_data['queue_depth']} {timestamp_ns}",
        f"encode_pipeline,node=encode01 fps={sim_data['encode_fps']:.1f} {timestamp_ns}",
        f"job_stats jobs_completed_total={sim_data['jobs_completed_total']},"
        f"jobs_failed_total={sim_data['jobs_failed_total']} {timestamp_ns}",
    ]
    requests.post(
        METRICS_PUSH_URL,
        headers={
            "Authorization": f"Bearer {METRICS_USERNAME}:{METRICS_API_KEY}",
            "Content-Type": "text/plain",
        },
        data="\n".join(lines),
        timeout=10,
    )


def _send_log(level: str, message: str):
    timestamp_ns = str(int(time.time() * 1_000_000_000))
    payload = {
        "streams": [
            {"stream": {"job": "render-farm", "level": level}, "values": [[timestamp_ns, message]]}
        ]
    }
    requests.post(LOGS_URL, auth=(LOGS_USERNAME, LOGS_API_KEY), json=payload, timeout=10)


def _simulator_tick():
    global _incident_active, _incident_ticks_remaining

    if state.force_incident_flag and not _incident_active:
        _incident_active = True
        _incident_ticks_remaining = 5
        state.force_incident_flag = False
        _send_log("error", "Render node render01 reporting elevated job failures")

    if _incident_active:
        sim_data["cpu_percent"] = min(98, sim_data["cpu_percent"] + random.uniform(12, 18))
        sim_data["queue_depth"] += random.randint(1, 3)
        sim_data["encode_fps"] = max(10, sim_data["encode_fps"] - random.uniform(3, 8))
        if random.random() < 0.6:
            sim_data["jobs_failed_total"] += 1
            _send_log("error", "Job render_job_%d failed: GPU memory allocation error" % random.randint(1000, 9999))

        _incident_ticks_remaining -= 1
        if _incident_ticks_remaining <= 0:
            _incident_active = False
            sim_data["cpu_percent"] = random.uniform(40, 55)
            sim_data["queue_depth"] = random.randint(2, 4)
            sim_data["encode_fps"] = random.uniform(55, 62)
            _send_log("info", "Render farm metrics returning to normal range")
    else:
        sim_data["cpu_percent"] = max(20, min(70, sim_data["cpu_percent"] + random.uniform(-3, 3)))
        sim_data["queue_depth"] = max(0, sim_data["queue_depth"] + random.randint(-1, 1))
        sim_data["encode_fps"] = max(45, min(65, sim_data["encode_fps"] + random.uniform(-2, 2)))
        if random.random() < 0.7:
            sim_data["jobs_completed_total"] += 1
            _send_log("info", "Job render_job_%d completed successfully" % random.randint(1000, 9999))

    sim_data["active_jobs"] = max(0, sim_data["queue_depth"] // 2 + random.randint(3, 6))
    _send_metrics()

async def handle_webhook_alert(alert_payload: dict):
    alerts = alert_payload.get("alerts", [])
    if not alerts:
        print("[webhook] received payload with no alerts, ignoring")
        return

    firing = [a for a in alerts if a.get("status") == "firing"]
    resolved = [a for a in alerts if a.get("status") == "resolved"]

    if not firing and resolved:
        print(f"[webhook] {len(resolved)} alert(s) resolved, checking if we should clear status")
        # Only flip back to healthy if we're not currently mid-incident from
        # a different, still-active cause - a fresh real check is safer than
        # blindly trusting one resolved alert when other conditions might
        # still be firing.
        try:
            async with agent_lock:
                runner = InMemoryRunner(agent=root_agent)
                session = await runner.session_service.create_session(app_name=runner.app_name, user_id="webhook-resolve")
                message = genai_types.Content(role="user", parts=[genai_types.Part(text=CHECK_PROMPT)])
                final_text = ""
                async for event in runner.run_async(user_id="webhook-resolve", session_id=session.id, new_message=message):
                    if event.is_final_response() and event.content and event.content.parts:
                        final_text = event.content.parts[0].text or ""
            final_text = final_text.strip()
            final_text_upper = final_text.upper()
            if "INCIDENT:" in final_text_upper or "SEVERITY:" in final_text_upper:
                print("[webhook] resolved alert, but agent still finds an active incident - not clearing")
                state.record_check("incident", final_text)
            else:
                print("[webhook] confirmed clear, marking healthy")
                state.record_check("healthy", final_text)
        except Exception as e:
            print(f"[webhook] error re-checking after resolve: {e}")
        return

    if not firing:
        print("[webhook] no firing alerts in payload, ignoring")
        return

    print(f"[webhook] investigating {len(firing)} firing alert(s)")

    try:
        summaries = []
        for a in firing:
            name = a.get("labels", {}).get("alertname", "Unknown alert")
            summary = a.get("annotations", {}).get("summary", "")
            values = a.get("values", {})
            summaries.append(f"{name}: {summary} (values: {values})")

        alert_context = "\n".join(summaries)

        webhook_prompt = (
            "Grafana has just fired the following alert(s):\n\n"
            f"{alert_context}\n\n"
            "Investigate the render farm's current metrics and recent logs to "
            "confirm what's happening. Use these exact criteria: CPU usage "
            "above 80%, or any ERROR level log entries in the last few minutes, "
            "count as a genuine incident. Queue depth alone does not. If, after "
            "investigating, you find no genuine incident by these criteria, "
            "reply with only the single word HEALTHY. Otherwise, start your "
            "reply with INCIDENT: followed by a 2-3 sentence plain English "
            "explanation of what's wrong and likely why."
        )

        print("[webhook] waiting for agent lock...")
        async with agent_lock:
            print("[webhook] lock acquired, calling agent...")
            runner = InMemoryRunner(agent=root_agent)
            session = await runner.session_service.create_session(app_name=runner.app_name, user_id="webhook")
            message = genai_types.Content(role="user", parts=[genai_types.Part(text=webhook_prompt)])

            final_text = ""
            async for event in runner.run_async(user_id="webhook", session_id=session.id, new_message=message):
                if event.is_final_response() and event.content and event.content.parts:
                    final_text = event.content.parts[0].text or ""
            final_text = final_text.strip()

        print(f"[webhook] Agent replied: {final_text}")

        final_text_upper = final_text.upper()
        if "INCIDENT:" in final_text_upper or "SEVERITY:" in final_text_upper:
            state.record_check("incident", final_text)
        else:
            state.record_check("healthy", final_text)

    except Exception as e:
        print(f"[webhook] error during investigation: {e}")

async def run_simulator_loop():
    while True:
        try:
            await asyncio.to_thread(_simulator_tick)
        except Exception as e:
            print(f"[simulator] error: {e}")
        await asyncio.sleep(15)


# --- Monitor loop (ported from monitor.py) ---
CHECK_PROMPT = (
    "Check the render farm's current CPU usage, queue depth, and recent "
    "logs for errors.\n\n"
    "Use these exact criteria to decide if this is an incident:\n"
    "- CPU usage above 80% counts as an incident.\n"
    "- Any ERROR level log entries in the last few minutes count as an incident.\n"
    "- Queue depth alone, regardless of the number, is NOT an incident - "
    "jobs waiting in a queue is normal operation, not a problem.\n"
    "- Moderate CPU usage (below 80%) with no error logs is healthy, "
    "even if it seems busy.\n\n"
    "If none of the incident criteria above are met, reply with only the "
    "single word HEALTHY and nothing else - do not add commentary or "
    "caveats.\n\n"
    "If any incident criterion IS met, start your reply with INCIDENT: "
    "followed by a 2-3 sentence plain English explanation of what's "
    "wrong and likely why."
)


async def _check_once(runner: InMemoryRunner) -> str:
    async with agent_lock:
        session = await runner.session_service.create_session(app_name=runner.app_name, user_id="monitor")
        message = genai_types.Content(role="user", parts=[genai_types.Part(text=CHECK_PROMPT)])
        final_text = ""
        async for event in runner.run_async(user_id="monitor", session_id=session.id, new_message=message):
            if event.is_final_response() and event.content and event.content.parts:
                final_text = event.content.parts[0].text or ""
        return final_text.strip()

# Zero-cost Python pre-check against Grafana so Gemini is only called
# when metrics/logs breach thresholds or an active incident needs clearing.
async def _needs_agent_investigation() -> bool:
    if state.status == "incident":
        return True

    cpu_res, log_res = await asyncio.gather(
        query_render_farm_metric("render_farm_cpu_percent"),
        query_render_farm_logs('{job="render-farm", level="error"}'),
    )

    if "[error]" in log_res.lower():
        return True

    for line in cpu_res.splitlines():
        if "->" in line:
            try:
                val = float(line.split("->")[-1].strip())
                if val > 80.0:
                    return True
            except ValueError:
                pass

    return False


async def run_monitor_loop():
    runner = InMemoryRunner(agent=root_agent)

    # Run one initial check on startup so the dashboard transitions out of "starting"
    try:
        result = await _check_once(runner)
        print(f"[monitor] initial check replied: {result}")
        result_upper = result.upper()
        if "INCIDENT:" in result_upper or "SEVERITY:" in result_upper:
            state.record_check("incident", result)
        else:
            state.record_check("healthy", result)
    except Exception as e:
        print(f"[monitor] initial check failed: {e}")

    while True:
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)

        try:
            should_investigate = await _needs_agent_investigation()
        except Exception as e:
            print(f"[monitor] pre-check error: {e}")
            continue

        if not should_investigate:
            if state.status != "healthy":
                # recovers from error / connectivity_issue states, otherwise they never clear
                state.record_check("healthy", "HEALTHY")
            else:
                state.last_check = datetime.now(timezone.utc).isoformat()
            print("[monitor] pre-check healthy (0 LLM calls)")
            continue

        try:
            result = await _check_once(runner)
        except Exception as e:
            state.record_check("error", str(e))
            continue

        print(f"\n[monitor] Agent replied: {result}\n")

        result_lower = result.lower()
        if "unable to retrieve" in result_lower or "issue connecting" in result_lower or "can't see" in result_lower:
            print("[monitor] transient connectivity issue, treating as non-incident")
            state.record_check("connectivity_issue", result)
        else:
            result_upper = result.upper()
            if "INCIDENT:" in result_upper or "SEVERITY:" in result_upper:
                state.record_check("incident", result)
            else:
                state.record_check("healthy", result)