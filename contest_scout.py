"""Contest Scout — a small Gemini tool-using agent, traced with Sentry Agent Tracing.

It reads public hackathon pages and extracts entry facts (deadline, fee, AI policy)
into a findings list, then writes a short summary.

Two fetch modes:
  SCOUT_MODE=fixed   (default) clean text extraction, timeout, error handling, size cap
  SCOUT_MODE=legacy  the first version: raw urllib read, no timeout, no error handling, no cap

Usage:
  python contest_scout.py "Check https://dev.to/challenges/sentry-2026-12-02 ..."
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

import sentry_sdk
from sentry_sdk.integrations.google_genai import GoogleGenAIIntegration
from google import genai
from google.genai import types

MODEL = os.environ.get("SCOUT_MODEL", "gemini-3.5-flash-lite")
AGENT_NAME = "Contest Scout"
MODE = os.environ.get("SCOUT_MODE", "fixed")
MAX_CHARS = 6000

sentry_sdk.init(
    dsn=os.environ["SENTRY_DSN"],
    environment=os.environ.get("SCOUT_ENV", "dev"),
    release="contest-scout@0.2.0" if MODE == "fixed" else "contest-scout@0.1.0",
    traces_sample_rate=1.0,
    data_collection={"gen_ai": {"inputs": True, "outputs": True}},
    integrations=[GoogleGenAIIntegration()],
    # keep the demo's own traffic out of production issue noise
    before_send=lambda event, hint: event,
)
sentry_sdk.set_user({"id": "tallylark-scout", "username": "TallyLark"})

# --------------------------------------------------------------------------- tools


class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "template"}

    def __init__(self):
        super().__init__()
        self.parts = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag in ("p", "div", "li", "tr", "h1", "h2", "h3", "h4", "br", "section"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    p = _TextExtractor()
    p.feed(html)
    t = "".join(p.parts)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n\s*\n+", "\n", t)
    return t.strip()


def fetch_page_legacy(url: str) -> str:
    """v0.1: raw read, no timeout, no status handling, no size cap."""
    req = urllib.request.Request(url, headers={"User-Agent": "contest-scout/0.1"})
    with urllib.request.urlopen(req) as r:  # HTTPError on 404 propagates to the agent loop
        return r.read().decode("utf-8", "ignore")


def fetch_page_fixed(url: str) -> str:
    """v0.2: timeout, explicit error result, HTML -> text, 6k char cap."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "contest-scout/0.2 (+https://tallylark.example)"})
        with urllib.request.urlopen(req, timeout=15) as r:
            ctype = r.headers.get("content-type", "")
            body = r.read(2_000_000).decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        return json.dumps({"url": url, "status": e.code, "error": f"HTTP {e.code}"})
    except Exception as e:  # timeout, DNS, TLS...
        return json.dumps({"url": url, "status": 0, "error": f"{type(e).__name__}: {e}"})
    text = html_to_text(body) if "html" in ctype.lower() or body.lstrip().startswith("<") else body
    truncated = len(text) > MAX_CHARS
    return json.dumps({"url": url, "status": 200, "truncated": truncated, "text": text[:MAX_CHARS]})


TOOL_SPECS = [
    types.FunctionDeclaration(
        name="fetch_page",
        description="Fetch a public web page (follows redirects) and return its text.",
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={"url": types.Schema(type=types.Type.STRING, description="Absolute https URL")},
            required=["url"],
        ),
    ),
    types.FunctionDeclaration(
        name="save_finding",
        description="Save one verified fact for the contest report.",
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "contest": types.Schema(type=types.Type.STRING),
                "field": types.Schema(type=types.Type.STRING),
                "value": types.Schema(type=types.Type.STRING),
                "source_url": types.Schema(type=types.Type.STRING),
            },
            required=["contest", "field", "value", "source_url"],
        ),
    ),
    types.FunctionDeclaration(
        name="finish",
        description="Finish the run with a plain-text summary of the findings.",
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={"summary": types.Schema(type=types.Type.STRING)},
            required=["summary"],
        ),
    ),
]

SYSTEM = (
    "You are Contest Scout. Use fetch_page to read the pages the user gives you. "
    "Extract facts only from fetched text; when a fact is not on the page say unknown. "
    "Call save_finding for each fact (deadline, entry_fee, ai_policy, eligibility_korea), "
    "then call finish with a short summary. Never invent a deadline."
)


def run_tool(name: str, args: dict, findings: list) -> dict:
    with sentry_sdk.start_span(
        name=f"execute_tool {name}",
        attributes={
            "sentry.op": "gen_ai.execute_tool",
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.agent.name": AGENT_NAME,
            "gen_ai.tool.name": name,
            "gen_ai.tool.call.arguments": json.dumps(args)[:2000],
        },
    ) as span:
        try:
            if name == "fetch_page":
                url = args.get("url", "")
                if not url.startswith("https://"):
                    raise ValueError("url must be absolute https")
                result = fetch_page_legacy(url) if MODE == "legacy" else fetch_page_fixed(url)
                out = {"ok": True, "result": result}
            elif name == "save_finding":
                findings.append({k: args.get(k, "") for k in ("contest", "field", "value", "source_url")})
                out = {"ok": True, "saved": len(findings)}
            elif name == "finish":
                out = {"ok": True}
            else:
                raise ValueError(f"unknown tool {name}")
            span.set_attribute("gen_ai.tool.call.result", json.dumps(out)[:8000])
            return out
        except Exception as e:
            span.status = "error"
            span.set_attribute("error.type", type(e).__name__)
            span.set_attribute("sentry.status.message", repr(e)[:300])
            raise


def run_agent(task: str, conversation_id: str) -> str:
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    findings: list = []
    started = time.time()
    with sentry_sdk.new_scope() as scope:
        scope.set_attribute("gen_ai.conversation.id", conversation_id)
        with sentry_sdk.start_span(
            name=f"invoke_agent {AGENT_NAME}",
            attributes={
                "sentry.op": "gen_ai.invoke_agent",
                "gen_ai.operation.name": "invoke_agent",
                "gen_ai.agent.name": AGENT_NAME,
                "gen_ai.input.messages": json.dumps(
                    [{"role": "user", "parts": [{"type": "text", "content": task}]}]
                ),
            },
        ) as agent_span:
            contents = [types.Content(role="user", parts=[types.Part(text=task)])]
            config = types.GenerateContentConfig(
                system_instruction=SYSTEM,
                tools=[types.Tool(function_declarations=TOOL_SPECS)],
                temperature=0.1,
            )
            final = ""
            for step in range(12):
                t_call = time.time()
                resp = client.models.generate_content(model=MODEL, contents=contents, config=config)
                um = resp.usage_metadata
                print(
                    f"[step {step}] model={MODEL} prompt_tokens={getattr(um, 'prompt_token_count', '?')} "
                    f"output_tokens={getattr(um, 'candidates_token_count', '?')} latency={time.time() - t_call:.2f}s"
                )
                cand = resp.candidates[0]
                calls = [p.function_call for p in (cand.content.parts or []) if getattr(p, "function_call", None)]
                contents.append(cand.content)
                if not calls:
                    final = resp.text or ""
                    break
                tool_parts = []
                for fc in calls:
                    args = dict(fc.args or {})
                    try:
                        out = run_tool(fc.name, args, findings)
                    except Exception as e:  # legacy run reproduces the crash path
                        sentry_sdk.capture_exception(e)
                        agent_span.status = "error"
                        agent_span.set_attribute("error.type", type(e).__name__)
                        raise
                    tool_parts.append(
                        types.Part.from_function_response(name=fc.name, response={"result": out})
                    )
                    if fc.name == "finish":
                        final = args.get("summary", "")
                contents.append(types.Content(role="user", parts=tool_parts))
                if final:
                    break
            agent_span.set_attribute(
                "gen_ai.output.messages",
                json.dumps([{"role": "assistant", "parts": [{"type": "text", "content": final}]}]),
            )
    print(f"[contest-scout {MODE}] {len(findings)} findings, {time.time() - started:.1f}s, conversation={conversation_id}")
    for f in findings:
        print("  -", f["contest"], "|", f["field"], "|", f["value"][:120])
    print("SUMMARY:", final[:1000])
    return final


if __name__ == "__main__":
    task = sys.argv[1] if len(sys.argv) > 1 else (
        "Check this hackathon page for: submission deadline, entry fee, whether AI use is allowed, "
        "and whether South Korea is eligible: https://dev.to/challenges/sentry-2026-12-02 "
        "Also confirm the official rules at https://dev.to/challenges/sentry-2026-12-02/official-rules"
    )
    conv = os.environ.get("CONVERSATION_ID", f"scout-{MODE}-{int(time.time())}")
    try:
        run_agent(task, conv)
    except Exception as e:
        print(f"[contest-scout {MODE}] run failed: {type(e).__name__}: {e}", file=sys.stderr)
        raise
    finally:
        sentry_sdk.flush(timeout=10)
