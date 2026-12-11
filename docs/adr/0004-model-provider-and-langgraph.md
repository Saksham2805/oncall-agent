# ADR-0004: Model provider behind the agent, orchestrated with LangGraph

- Status: accepted
- Date: 2026-12-10
- Supersedes: the OpenAI choice in ADR-0001 and the plan

## Context
The plan used OpenAI models locally and a managed provider only after the AWS migration.
Local development should cost nothing and still exercise everything a paid model would:
tool calling, structured results, budgets, and failures such as rate limits and quotas.

## Decision

1. **Model access:** OpenRouter's OpenAI-compatible chat-completions API, called over
   `httpx` by a small adapter (`openrouter.py`). Default model for every node: the free
   `meta/muse-ember-1.1:free` (tool calling supported, 1M context). The key lives in a
   Kubernetes secret (`oncall-openrouter`) in the cluster and in a mode-600 file locally.
2. **One conversation format inside the agent.** Nodes exchange content blocks as dicts
   (`text`, `tool_use`, `tool_result`); the adapter translates them to and from the
   provider's wire format. Adding a provider (Bedrock on AWS) means one new adapter, with
   no change to the graph.
3. **Models per graph node**, from configuration (`ONCALL_MODELS_JSON`), so a single step
   can move to a stronger model when evaluation shows it pays off.
4. **Orchestration:** LangGraph for the graph, parallel investigators (`Send`), Postgres
   checkpoints and resume. LangChain chat-model wrappers are not used; each node calls the
   adapter directly, which keeps request parameters explicit.
5. **Model steps return structured results through a local "submit" tool** whose schema is
   the Pydantic model of the result, validated by the agent; invalid submissions go back to
   the model as tool errors. This works the same with and without other tools in the step.
6. **Deterministic grounding before any model review:** every evidence item must cite a tool
   call made in its step (results are shown to the model labelled `R1`, `R2`, ...) and quote
   text found in that call's result; anything else is dropped. Hypotheses citing unknown
   evidence lose those citations, and hypotheses left with none are dropped.
7. **Free-tier limits are handled, not hit:** the adapter rate-limits itself to 18 requests
   a minute (free models allow 20), and a 429 for the daily quota ends the investigation as
   an exhausted budget instead of retrying.
8. **Budgets per investigation** (model calls, tool calls, estimated cost, wall time). An
   exhausted budget, a refusal, or a step that fails validation ends the run with a partial
   report marked as such, instead of an error.

## Consequences
- Free models are slower and weaker than paid ones; prompts and grounding have to carry
  more of the weight, which also makes the evaluation results conservative.
- The daily free quota (50 requests) bounds how many live investigations can run per day.
- Without a key the agent runs as a stub, so the rest of the system works in any
  environment.
