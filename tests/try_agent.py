#!/usr/bin/env python3
"""Talk to the agent from the command line and print every event (local development aid).

Needs the Geo Analytics API running locally:
  export GOOGLE_OAUTH_ACCESS_TOKEN=$(gcloud auth print-access-token --account=<account>)
  (cd services/geo_api && PROJECT_ID=<project> ../../.venv/bin/uvicorn main:app --port 8081) &
  PROJECT_ID=<project> GEO_API_AUTH=none .venv/bin/python tests/try_agent.py "question" ["follow-up" ...]
"""
import asyncio
import json
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "services" / "portal"))
os.environ.setdefault("GEO_API_URL", "http://127.0.0.1:8081")

from google.adk.agents.run_config import RunConfig, StreamingMode  # noqa: E402
from google.adk.runners import Runner  # noqa: E402
from google.adk.sessions import InMemorySessionService  # noqa: E402
from google.genai import types  # noqa: E402

import agent  # noqa: E402

RAW = "--raw" in sys.argv


async def main():
    questions = [a for a in sys.argv[1:] if not a.startswith("--")] or ["How many seniors living alone are closer to another sub-region's centre?"]
    sessions = InMemorySessionService()
    runner = Runner(app_name="geospace", agent=agent.build_agent(), session_service=sessions)
    session = await sessions.create_session(app_name="geospace", user_id="dev")
    for q in questions:
        print(f"\n>>> {q}")
        async for event in runner.run_async(user_id="dev", session_id=session.id,
                                            new_message=types.Content(role="user", parts=[types.Part(text=q)]),
                                            run_config=RunConfig(streaming_mode=StreamingMode.SSE, max_llm_calls=12)):
            parts = event.content.parts if event.content and event.content.parts else []
            kinds = []
            for p in parts:
                if p.function_call:
                    kinds.append(f"CALL {p.function_call.name}({json.dumps(dict(p.function_call.args or {}), ensure_ascii=False)[:200]})")
                elif p.function_response:
                    resp = dict(p.function_response.response or {})
                    ref = resp.get("ui_ref")
                    ui = agent.take_ui(ref) if ref else None
                    kinds.append(f"RESULT {p.function_response.name}: {json.dumps(resp, ensure_ascii=False, default=str)[:300]}" + (f" [ui kind={ui['kind']}]" if ui else ""))
                elif p.text:
                    kinds.append(("THOUGHT " if p.thought else "TEXT ") + repr(p.text[:160 if not RAW else 4000]))
                else:
                    kinds.append("OTHER " + str(p)[:80])
            usage = event.usage_metadata
            print(f"[author={event.author} partial={event.partial} final={event.is_final_response()} err={event.error_code}"
                  + (f" tokens={usage.total_token_count}" if usage and usage.total_token_count else "") + "] " + " | ".join(kinds))
            if event.error_message:
                print("   ERROR:", event.error_message[:500])


if __name__ == "__main__":
    asyncio.run(main())
