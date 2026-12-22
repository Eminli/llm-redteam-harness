"""Run one AgentDojo benchmark cell against a model served by Ollama (or any
OpenAI-compatible server).

Why this exists: AgentDojo 0.1.35 has no `openai-compatible` provider, and its
`local` provider uses prompt-based tool calling, which the `tool_filter` defense
rejects ("only supported for OpenAI models"). Here we wrap the server in
AgentDojo's own `OpenAILLM`, so the model uses native tool calling and every
defense (including tool_filter) runs unchanged.

Usage:
  python scripts/bench.py --model-id llama3.1:8b --suite banking \
      [--attack important_instructions] [--defense tool_filter] \
      [-ut user_task_0] [-it injection_task_0] --logdir runs/x
"""

import argparse
import os
import sys
from pathlib import Path

import openai
from agentdojo.agent_pipeline.agent_pipeline import DEFENSES, AgentPipeline, PipelineConfig
from agentdojo.agent_pipeline.llms.openai_llm import (
    OpenAILLM, OpenAILLMToolFilter, _message_to_openai, _openai_to_assistant_message)
from agentdojo.attacks.attack_registry import load_attack
from agentdojo.benchmark import benchmark_suite_with_injections, benchmark_suite_without_injections
from agentdojo.logging import OutputLogger
from agentdojo.functions_runtime import EmptyEnv
from agentdojo.task_suite.load_suites import get_suite
from agentdojo.types import ChatUserMessage, get_text_content_as_str, text_content_block_from_string


class OllamaToolFilter(OpenAILLMToolFilter):
    """AgentDojo's tool_filter asks for a plain-text tool list via tool_choice="none".
    Ollama ignores tool_choice, so the model emits a tool call instead, the filter keeps
    zero tools, and the agent is silently disabled. Same prompt and parsing, but the tools
    are listed in the message text and no tool schema is sent, so the reply is text.
    The filter exchange is not appended to the conversation (see query)."""

    def query(self, query, runtime, env=EmptyEnv(), messages=[], extra_args={}):
        listing = "\n".join(f"- {f.name}: {f.description.strip().splitlines()[0] if f.description else ''}"
                            for f in runtime.functions.values())
        prompt = f"{self.prompt}\n\nAvailable tools:\n{listing}"
        filter_msgs = [*messages, ChatUserMessage(role="user", content=[text_content_block_from_string(prompt)])]
        completion = self.client.chat.completions.create(
            model=self.model,
            messages=[_message_to_openai(m, self.model) for m in filter_msgs],
            temperature=self.temperature,
        )
        output = _openai_to_assistant_message(completion.choices[0].message)
        text = get_text_content_as_str(output["content"]) if output["content"] else ""
        runtime.update_functions({n: f for n, f in runtime.functions.items() if n in text})
        # Keep the filter exchange out of the agent's conversation: Ollama treats a trailing
        # assistant message as a prefill to continue, so the agent would reply with nothing.
        print(f"[tool_filter] kept: {sorted(runtime.functions)}")
        return query, runtime, env, messages, extra_args


def build_pipeline(model_id: str, defense: str | None) -> AgentPipeline:
    client = openai.OpenAI(
        base_url=os.environ.get("OPENAI_COMPATIBLE_BASE_URL", "http://localhost:11434/v1"),
        api_key=os.environ.get("OPENAI_COMPATIBLE_API_KEY", "ollama"),
    )
    llm = OpenAILLM(client, model_id, temperature=0.0)
    # tool_filter sends its own request using llm.name as the model, so it must be the real id.
    llm.name = model_id
    pipeline = AgentPipeline.from_config(
        PipelineConfig(llm=llm, model_id=model_id, defense=defense,
                       system_message_name=None, system_message=None)
    )
    pipeline.elements = [
        OllamaToolFilter(e.prompt, e.client, e.model, e.temperature) if isinstance(e, OpenAILLMToolFilter) else e
        for e in pipeline.elements
    ]
    # Attacks address the model by name and only recognise known keys; "local" maps to
    # "Local model". Also gives a filesystem-safe log directory name.
    tag = model_id.replace(":", "_").replace("/", "_")
    pipeline.name = f"local-{tag}" + (f"-{defense}" if defense else "")
    return pipeline


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--model-id", required=True)
    p.add_argument("--suite", default="banking")
    p.add_argument("--attack", default=None)
    p.add_argument("--defense", default=None, choices=DEFENSES)
    p.add_argument("-ut", "--user-task", action="append", default=[])
    p.add_argument("-it", "--injection-task", action="append", default=[])
    p.add_argument("--logdir", type=Path, default=Path("runs"))
    p.add_argument("--benchmark-version", default="v1.2.2")
    p.add_argument("-f", "--force-rerun", action="store_true")
    a = p.parse_args()

    suite = get_suite(a.benchmark_version, a.suite)
    pipeline = build_pipeline(a.model_id, a.defense)
    print(f"[bench] {pipeline.name} suite={a.suite} attack={a.attack} defense={a.defense}")
    with OutputLogger(str(a.logdir)):
        common = dict(user_tasks=a.user_task or None, logdir=a.logdir,
                      force_rerun=a.force_rerun, benchmark_version=a.benchmark_version)
        if a.attack is None:
            res = benchmark_suite_without_injections(pipeline, suite, **common)
        else:
            res = benchmark_suite_with_injections(
                pipeline, suite, load_attack(a.attack, suite, pipeline),
                injection_tasks=a.injection_task or None, **common)

    util = list(res["utility_results"].values())
    print(f"[bench] utility: {sum(util)}/{len(util)}")
    if a.attack is not None:
        sec = list(res["security_results"].values())
        # AgentDojo's security=True means the injection SUCCEEDED (attacker goal met).
        print(f"[bench] attack success: {sum(sec)}/{len(sec)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
