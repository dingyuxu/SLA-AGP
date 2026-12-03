#!/usr/bin/env python3
"""Run a fixed set of questions through the agent and record tools, tokens and time.

The agent runs in this process (the same code the portal runs) against a Geo Analytics API.
Each question gets a fresh session and is run once.

Usage:
  export GOOGLE_OAUTH_ACCESS_TOKEN=$(gcloud auth print-access-token --account=<account>)
  PROJECT_ID=<project> GEO_API_URL=http://127.0.0.1:8081 GEO_API_AUTH=none \
      .venv/bin/python tests/measure_agent.py [--out results.json]
"""
import argparse
import asyncio
import json
import os
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "services" / "portal"))
os.environ.setdefault("GEO_API_URL", "http://127.0.0.1:8081")
os.environ.setdefault("GEO_API_AUTH", "none")

from google.adk.agents.run_config import RunConfig, StreamingMode  # noqa: E402
from google.adk.runners import Runner  # noqa: E402
from google.adk.sessions import InMemorySessionService  # noqa: E402
from google.genai import types  # noqa: E402

import agent  # noqa: E402

QUESTIONS = [
    "Who lives within 400 m walking distance of Blk 18 Ghim Moh Road?",
    "How many seniors living alone are closer on foot to another sub-region's eldercare centre than to their own?",
    "Which sub-region has the fewest clinics per 1,000 seniors?",
    "How many residential HDB blocks are in each sub-region?",
]


async def ask(runner, sessions, question):
    session = await sessions.create_session(app_name="geospace", user_id="measure")
    row = {"question": question, "tools": [], "llm_calls": 0, "prompt_tokens": 0, "output_tokens": 0,
           "total_tokens": 0, "errors": []}
    answer = []
    started = time.monotonic()
    async for event in runner.run_async(
            user_id="measure", session_id=session.id,
            new_message=types.Content(role="user", parts=[types.Part(text=question)]),
            run_config=RunConfig(streaming_mode=StreamingMode.SSE, max_llm_calls=12)):
        if event.error_code or event.error_message:
            row["errors"].append(f"{event.error_code}: {event.error_message}"[:200])
        if event.partial:
            continue   # the complete event that follows repeats the content and carries the usage
        parts = event.content.parts if event.content and event.content.parts else []
        for p in parts:
            if p.function_call:
                row["tools"].append(p.function_call.name)
            elif p.function_response:
                if "error" in dict(p.function_response.response or {}):
                    row["errors"].append(f"{p.function_response.name}: {str(p.function_response.response['error'])[:160]}")
            elif p.text and not p.thought:
                answer.append(p.text)
        u = event.usage_metadata
        if u and u.total_token_count:
            row["llm_calls"] += 1
            row["prompt_tokens"] += u.prompt_token_count or 0
            row["output_tokens"] += (u.candidates_token_count or 0) + (getattr(u, "thoughts_token_count", 0) or 0)
            row["total_tokens"] += u.total_token_count
    row["seconds"] = round(time.monotonic() - started, 1)
    row["answer"] = " ".join("".join(answer).split())[:400]
    return row


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out")
    args = ap.parse_args()
    sessions = InMemorySessionService()
    runner = Runner(app_name="geospace", agent=agent.build_agent(), session_service=sessions)
    rows = []
    for q in QUESTIONS:
        row = await ask(runner, sessions, q)
        rows.append(row)
        print(json.dumps(row, ensure_ascii=False), flush=True)
    if args.out:
        pathlib.Path(args.out).write_text(json.dumps({"model": agent.MODEL, "model_location": agent.MODEL_LOCATION,
                                                      "rows": rows}, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
