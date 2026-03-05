"""
2LO (Two-Legged OAuth / Client Credentials) Lambda Handler
===========================================================

Auth model: QuickSuite authenticates as an APPLICATION using a shared
client_id + client_secret. All QuickSuite users share one identity.

What this Lambda knows about the caller:
  - That the request has a valid Cognito token (enforced by API Gateway)
  - The OAuth scope the token carries
  - Nothing about which individual user triggered the request

What this Lambda does NOT know:
  - Which QuickSuite user submitted the contract
  - User email, department, or role
  - Whether this user has previously analyzed contracts

When to use 2LO:
  - All users have identical permissions
  - No per-user audit trail required
  - Fully automated pipelines (no human in the loop)
  - Simpler setup is preferred

Trade-offs vs 3LO:
  - Simpler deployment and no user login prompts
  - No per-user identity in AgentCore sessions
  - No user-level audit trail (CloudTrail shows app identity, not user)
  - Cannot apply per-user data access policies in AgentCore
"""

import json
import os
import uuid
import time
import logging
import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)


def generate_session_id() -> str:
    """Generate a unique session ID (33+ chars required by AgentCore)."""
    return f"{uuid.uuid4().hex}{int(time.time())}"


def lambda_handler(event, context):
    logger.info(f"Received event keys: {list(event.keys())}")

    # API Gateway has already validated the Cognito token before reaching here.
    # The scope check (legal-contract-api/analyze) was enforced at the method level.
    # No user identity is available in 2LO — the authorizer only carries scope claims.

    try:
        body = json.loads(event["body"]) if isinstance(event.get("body"), str) else event.get("body", {})
    except (json.JSONDecodeError, TypeError):
        return _response(400, {"error": "Request body must be valid JSON"})

    contract_text = body.get("contract_text", "").strip()
    question = body.get("question", "")

    if not contract_text:
        return _response(400, {"error": "contract_text is required"})

    response_agent_arn = os.environ.get("RESPONSE_AGENT_ARN")
    if not response_agent_arn:
        logger.error("RESPONSE_AGENT_ARN environment variable not set")
        return _response(500, {"error": "Agent not configured"})

    # Build AgentCore payload — no user identity included in 2LO
    payload = {
        "contract_text": contract_text,
        "question": question,
        # Note: no user_id or user_email — anonymous from AgentCore's perspective
    }

    try:
        region = boto3.Session().region_name or os.environ.get("AWS_DEFAULT_REGION", "us-east-1")
        client = boto3.client("bedrock-agentcore", region_name=region)

        logger.info(f"Invoking AgentCore: {response_agent_arn}")
        response = client.invoke_agent_runtime(
            agentRuntimeArn=response_agent_arn,
            runtimeSessionId=generate_session_id(),
            payload=json.dumps(payload),
            qualifier="DEFAULT",
        )

        response_body = response["response"].read()
        result = json.loads(response_body)
        logger.info("AgentCore invocation successful")

        return _response(200, {
            "status": "success",
            "analysis": result,
        })

    except ClientError as e:
        logger.error(f"AgentCore error: {e}")
        return _response(500, {"error": "Failed to invoke agent runtime", "details": str(e)})
    except Exception as e:
        logger.error(f"Unexpected error: {e}")
        return _response(500, {"error": "Internal server error", "details": str(e)})


def _response(status_code: int, body: dict) -> dict:
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Headers": "Content-Type,Authorization",
            "Access-Control-Allow-Methods": "POST,OPTIONS",
        },
        "body": json.dumps(body),
    }
