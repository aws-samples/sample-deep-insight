"""Bedrock client and structured calls for the graders that read reports.

The fact check (graders/factcheck.py) uses it now; the LLM judge and pairwise
can share it, so all three run on one model and one configuration
(config/llm.yaml). Calls go through the Converse API with the reply
constrained to a JSON schema (outputConfig.textFormat) and validated again
with pydantic: a reply that breaks the schema is an error, never a score.
"""
import json
import os
from pathlib import Path

import yaml

from graders import cost

CONFIG = Path(__file__).resolve().parents[1] / "config"
PROFILE_PREFIXES = ("global", "us", "eu", "apac", "jp", "au", "ca", "us-gov")


def load_config(path=CONFIG / "llm.yaml"):
    """llm.yaml, with `region: null` resolved from LLM_REGION, eval.env's EVAL_REGION or the AWS default."""
    cfg = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not cfg.get("region"):
        from dotenv import dotenv_values
        env = {**dotenv_values(CONFIG / "eval.env"), **os.environ}
        region = env.get("LLM_REGION") or env.get("EVAL_REGION") or env.get("AWS_REGION") or env.get("AWS_DEFAULT_REGION")
        if not region:
            import boto3
            region = boto3.session.Session().region_name
        if not region:
            raise SystemExit("llm.yaml has no region and none is configured (LLM_REGION, EVAL_REGION or AWS_REGION)")
        cfg["region"] = region
    return cfg


def check_available(cfg, bedrock=None):
    """Fail fast when the model can't be called in this region (no model call, no cost)."""
    import boto3
    bedrock = bedrock or boto3.client("bedrock", region_name=cfg["region"])
    model = cfg["model"]
    try:
        if model.split(".", 1)[0] in PROFILE_PREFIXES:
            status = bedrock.get_inference_profile(inferenceProfileIdentifier=model).get("status")
        else:
            status = bedrock.get_foundation_model(modelIdentifier=model)["modelDetails"].get("modelLifecycle", {}).get("status")
    except Exception as e:
        raise SystemExit(f"grader model {model} isn't available in {cfg['region']} ({type(e).__name__}). Pick another in llm.yaml; "
                         f"see `aws bedrock list-inference-profiles --region {cfg['region']}` "
                         "(a model outside the Claude family, so it isn't grading its own family's writing).")
    if status not in ("ACTIVE", None):
        raise SystemExit(f"grader model {model} is {status} in {cfg['region']}; pick another in llm.yaml")


def make_client(cfg):
    import boto3
    from botocore.config import Config
    return boto3.client("bedrock-runtime", region_name=cfg["region"], config=Config(
        read_timeout=cfg.get("read_timeout", 600), retries={"max_attempts": cfg.get("max_retries", 4), "mode": "adaptive"}))


def strict_schema(model_cls):
    """Pydantic JSON schema → strict structured-output schema.

    Inlines $refs, closes every object (additionalProperties: false, all
    properties required) and drops titles and numeric bounds; the bounds are
    still enforced by pydantic when the reply is validated.
    """
    schema = model_cls.model_json_schema()
    defs = schema.pop("$defs", {})

    def walk(node):
        if isinstance(node, dict):
            if "$ref" in node:
                return walk(defs[node["$ref"].rsplit("/", 1)[-1]])
            node = {k: walk(v) for k, v in node.items() if k not in ("title", "minimum", "maximum", "default")}
            if node.get("type") == "object":
                node["additionalProperties"] = False
                node["required"] = list(node.get("properties", {}))
            return node
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    return walk(schema)


def call(client, cfg, prompt, schema, system):
    """One Converse call whose reply must validate as `schema`; returns (parsed reply, usage)."""
    output_config = {"textFormat": {"type": "json_schema", "structure": {"jsonSchema": {
        "name": schema.__name__, "schema": json.dumps(strict_schema(schema))}}}}
    if cfg.get("effort"):
        output_config["effort"] = cfg["effort"]
    resp = client.converse(
        modelId=cfg["model"],
        system=[{"text": system}],
        messages=[{"role": "user", "content": [{"text": prompt}]}],
        inferenceConfig={"maxTokens": cfg.get("max_tokens", 32000)},
        outputConfig=output_config,
    )
    stop = resp.get("stopReason")
    if stop == "max_tokens":
        raise RuntimeError("grader model hit max_tokens; raise max_tokens in llm.yaml")
    if stop not in ("end_turn", "stop_sequence"):
        raise RuntimeError(f"grader model stopped with {stop!r}")
    text = "".join(b.get("text", "") for b in resp["output"]["message"]["content"])
    try:
        reply = schema.model_validate_json(text)
    except Exception as e:
        raise RuntimeError(f"reply failed {schema.__name__} validation: {e}\n{text[:500]}") from e
    u = resp.get("usage", {})
    usage = {"model_id": cfg["model"], "input": u.get("inputTokens", 0), "output": u.get("outputTokens", 0),
             "cache_read": u.get("cacheReadInputTokens", 0), "cache_write": u.get("cacheWriteInputTokens", 0)}
    return reply, usage


def calls_cost(usages):
    """USD for these calls (config/pricing.yaml), or None if a price is missing."""
    c = cost.compute({"by_agent": {f"llm_{i}": u for i, u in enumerate(usages)}})
    return c["cost_usd"] if c["cost_complete"] else None
