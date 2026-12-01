#!/usr/bin/env python3
"""Replay synthetic Discord mention routing cases without invoking handlers."""

from __future__ import annotations

import argparse
import json
import math
import os
import time
from collections import Counter
from pathlib import Path

import requests
from pydantic import BaseModel, ConfigDict, TypeAdapter

from five08.agent.routing import (
    DECISIONS_URL as DECISIONS_URL,
    ROUTES,
    ROUTING_INSTRUCTIONS,
    JEV_ROUTING_MODEL,
    JEV_ROUTING_THRESHOLD,
    Choice,
    Route,
    RoutingAnswer,
    request_decision,
)
from five08.discord_bot.cogs.agent import AgentCog
from five08.llm import ProviderModel
from five08.tls import default_ca_bundle_path

DEFAULT_CORPUS = (
    Path(__file__).resolve().parents[1]
    / "tests/evals/discord-agent/routing/mentions.v1.json"
)
CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENAI_CHAT_URL = "https://api.openai.com/v1/chat/completions"
DEFAULT_MODELS = (JEV_ROUTING_MODEL, "cloudflare/clef", "cloudflare/clef-flash")


class RoutingCase(BaseModel):
    id: str
    message: str
    route: Route
    challenge: bool = False


class ChatRoutingAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    choice: Choice


def load_cases() -> list[RoutingCase]:
    cases = TypeAdapter(list[RoutingCase]).validate_json(DEFAULT_CORPUS.read_bytes())
    if not cases or len({case.id for case in cases}) != len(cases):
        raise ValueError("The routing corpus must have unique case IDs")
    return cases


def request_json(url: str, body: dict, api_key: str) -> dict:
    response = requests.post(
        url,
        headers={"Authorization": f"Bearer {api_key}"},
        json=body,
        timeout=6,
        verify=default_ca_bundle_path(),
        allow_redirects=False,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("Expected a provider response object")
    return payload


def request_chat(
    model: str, message: str, api_key: str, *, direct_openai: bool = False
) -> dict:
    body = ProviderModel.openai_compatible(model=model).chat_completion_kwargs(
        messages=[
            {
                "role": "system",
                "content": f"{ROUTING_INSTRUCTIONS} Select one route and return its "
                f"key as the JSON choice. Options: {json.dumps(ROUTES)}",
            },
            {"role": "user", "content": json.dumps({"discord_message": message})},
        ],
        temperature=0,
        max_tokens=64,
        reasoning_effort="minimal",
        response_format={
            "type": "json_schema",
            "json_schema": {
                "name": "discord_mention_route",
                "strict": True,
                "schema": ChatRoutingAnswer.model_json_schema(),
            },
        },
    )
    if direct_openai:
        return request_json(OPENAI_CHAT_URL, body, api_key)
    body["provider"] = {"require_parameters": True}
    if model == "moonshotai/kimi-k2.6":
        # Use Kimi's non-thinking mode for this short classification task.
        body["reasoning"] = {"enabled": False}
    return request_json(CHAT_URL, body, api_key)


def run_comparison(
    cases: list[RoutingCase],
    models: list[str],
    api_key: str,
    threshold: float,
    *,
    chat_models: tuple[str, ...] = (),
    direct_openai: bool = False,
) -> dict:
    if direct_openai and models:
        raise ValueError("Direct OpenAI runs cannot include OpenRouter models")
    rows = []
    all_models = [*models, *chat_models]
    for case in cases:
        rules = AgentCog._agent_request_route(case.message)
        row = {**case.model_dump(), "rules": rules, "candidates": {}}
        for model in all_models:
            started = time.perf_counter()
            candidate = {"route": rules, "outcome": "error"}
            try:
                is_chat = model in chat_models
                if is_chat:
                    payload = request_chat(
                        model, case.message, api_key, direct_openai=direct_openai
                    )
                else:
                    payload = request_decision(model, case.message, api_key)
                candidate.update(
                    {key: payload.get(key) for key in ("model", "provider", "usage")}
                )
                if direct_openai and is_chat:
                    candidate["provider"] = "OpenAI"
                if is_chat:
                    content = payload["choices"][0]["message"]["content"]
                    choice = ChatRoutingAnswer.model_validate_json(content).choice
                    probability = None
                else:
                    answer = RoutingAnswer.model_validate(payload["answers"]["route"])
                    candidate["probabilities"] = answer.probabilities
                    choice = answer.choice
                    probability = answer.probabilities[choice]
            except requests.HTTPError as exc:
                candidate["error"] = f"HTTP {exc.response.status_code}"
            except (
                requests.RequestException,
                ValueError,
                LookupError,
                TypeError,
            ) as exc:
                candidate["error"] = type(exc).__name__
            else:
                candidate.update(choice=choice, outcome="deferred")
                if choice != "abstain" and (
                    probability is None or probability >= threshold
                ):
                    candidate.update(route=choice, outcome="accepted")
            candidate["latency_ms"] = round((time.perf_counter() - started) * 1000)
            row["candidates"][model] = candidate
        rows.append(row)

    summary = {}
    for model in all_models:
        counts = Counter()
        latencies = []
        costs = []
        for row in rows:
            candidate = row["candidates"][model]
            counts[candidate["outcome"]] += 1
            rules_correct = row["rules"] == row["route"]
            correct = candidate["route"] == row["route"]
            counts["correct"] += correct
            counts["improvements"] += correct and not rules_correct
            counts["regressions"] += rules_correct and not correct
            counts["workflow_sent_elsewhere"] += (
                row["route"] == "workflow" and candidate["route"] != "workflow"
            )
            latencies.append(candidate["latency_ms"])
            usage = candidate.get("usage")
            cost = usage.get("cost") if isinstance(usage, dict) else None
            if isinstance(cost, int | float) and not isinstance(cost, bool):
                costs.append(cost)
        summary[model] = {
            "endpoint": ("openai-direct" if direct_openai else "chat")
            if model in chat_models
            else "decisions",
            **dict(counts),
            "p50_latency_ms": sorted(latencies)[math.ceil(len(latencies) * 0.50) - 1],
            "p95_latency_ms": sorted(latencies)[math.ceil(len(latencies) * 0.95) - 1],
            "reported_cost_usd": sum(costs) if costs else None,
            "calls_with_reported_cost": len(costs),
        }
    return {
        "threshold": threshold,
        "cases": len(rows),
        "rules_correct": sum(row["rules"] == row["route"] for row in rows),
        "models": summary,
        "observations": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--live", action="store_true", help="Call the selected provider models"
    )
    parser.add_argument("--model", action="append", help="Override candidate model IDs")
    parser.add_argument(
        "--chat-model",
        action="append",
        help="Use an OpenRouter chat model as a baseline",
    )
    parser.add_argument(
        "--openai-chat-model",
        action="append",
        help="Call the OpenAI Chat Completions API directly instead of OpenRouter",
    )
    parser.add_argument("--threshold", type=float, default=JEV_ROUTING_THRESHOLD)
    args = parser.parse_args()
    if not 0.5 < args.threshold <= 1:
        parser.error("--threshold must be greater than 0.5 and at most 1")
    direct_openai = bool(args.openai_chat_model)
    if direct_openai and (args.model or args.chat_model):
        parser.error("Run direct OpenAI models separately from OpenRouter models")
    if (args.model or args.chat_model or direct_openai) and not args.live:
        parser.error("Selecting models requires --live")
    chat_models = tuple(dict.fromkeys(args.openai_chat_model or args.chat_model or ()))
    models = list(dict.fromkeys(args.model or ()))
    if args.live and not (models or chat_models):
        models = list(DEFAULT_MODELS)
    if set(models).intersection(chat_models):
        parser.error("Select one endpoint per model ID")
    key_name = "OPENAI_API_KEY" if direct_openai else "OPENROUTER_API_KEY"
    api_key = os.getenv(key_name, "").strip() if args.live else ""
    if args.live and not api_key:
        parser.error(f"{key_name} is required for the selected live models")

    report = run_comparison(
        load_cases(),
        models,
        api_key,
        args.threshold,
        chat_models=chat_models,
        direct_openai=direct_openai,
    )
    print(json.dumps(report, indent=2))
    return int(
        any(model.get("error", 0) for model in report["models"].values())
        or any(row["rules"] != row["route"] for row in report["observations"])
    )


if __name__ == "__main__":
    raise SystemExit(main())
