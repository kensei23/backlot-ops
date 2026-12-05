# Backlot Ops 🎬

**An Agentic On-Call Technical Producer for Media Studios**

Backlot Ops is a multi-agent system built with Google ADK, Gemini 2.5 Flash, and Grafana Cloud. It bridges the communication gap between technical engineering data (like CPU spikes and GPU memory errors) and production schedules.

Instead of forcing producers to decipher complex metrics, Backlot Ops actively monitors a live render farm and automatically translates technical incidents into business-focused stakeholder updates—complete with spoken audio briefings.

## 🏗️ Architecture

- **The Simulator:** A background FastAPI task generating synthetic metrics (CPU usage, queue depth, encode FPS) and Loki logs, pushing them live to Grafana Cloud.
- **Zero-Token Pre-Check & Technical Agent (`root_agent`):** A lightweight Python health check polls Grafana Cloud's Prometheus and Loki datasource proxy APIs every 60 seconds with **zero LLM token usage** while healthy. When thresholds are breached (`CPU > 80%` or recent `ERROR` logs), it wakes `root_agent` to investigate and confirm the root cause.
- **Line Producer Agent:** When the technical agent confirms an incident, it consults the line producer agent to assess business severity (`Low`, `Medium`, `High`, `Critical`) and generate a plain-English stakeholder briefing for the production team.
- **Spoken Audio Briefings (`tts.py`):** Automatically converts the Line Producer's stakeholder update into a `.wav` audio alert using Gemini TTS (`gemini-3.1-flash-tts-preview`) and surfaces an interactive audio player directly on the dashboard.
- **Event-Driven Alerting & Auto-Recovery:** Grafana alert rules call `/api/grafana-webhook` the moment a real incident fires, triggering an immediate agent investigation instead of waiting for the next scheduled poll—and automatically clearing the dashboard back to `Healthy` once metrics and the 90-second log window normalize.
- **Closed-Loop Feedback:** The agent automatically writes its findings back to the Grafana dashboard via the Annotations API, dropping a marker exactly where the incident occurred.
- **Production Security Hardening:** Enforces bearer-token authentication (`GRAFANA_WEBHOOK_SECRET`) on the webhook endpoint, dynamic CORS middleware, and IP-based rate limiting (`slowapi`) to protect cloud resources and API quotas.

## 🚀 Quickstart

**1. Prerequisites**
- Python 3.10+
- A free Google AI Studio API key (`GEMINI_API_KEY`)
- A Grafana Cloud stack

**2. Setup**
```bash
python -m venv venv
source venv/bin/activate  # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
```

**3. Configure**

Fill in `.env` with your Gemini key and Grafana Cloud credentials (see the comments in `.env.example` for where to find each value).

**4. Run**
```bash
python main.py
```
Open http://localhost:8080. `main.py` starts the simulator and the monitor loop itself, so don't run `simulator.py` or `monitor.py` alongside it, or you'll push duplicate metrics. Use the **Trigger test incident** button on the dashboard to see the full flow.

**5. Grafana webhook (optional)**

Create a contact point of type Webhook pointing at `https://<your-host>/api/grafana-webhook`, with the Authorization header set to `Bearer <GRAFANA_WEBHOOK_SECRET>`.

## ☁️ Deployment notes

Set the same environment variables on the service. Incident state is held in memory, and each instance runs its own simulator, so run a single instance (`--max-instances 1` on Cloud Run).
````

## Quick test after all of it

Run `python main.py`, press **Trigger test incident** once, and check the history log. It should show exactly one entry for the incident, not two or three, and only one annotation should appear on the Grafana dashboard.

Next I can go through the "fragile" list (import order, rate limiting behind Cloud Run, the pre-check blind spot) whenever you're ready.