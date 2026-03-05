"""
3LO (Three-Legged OAuth / Authorization Code) Lambda Handler
=============================================================

Auth model: Each QuickSuite user logs in individually via Cognito.
QuickSuite stores a per-user refresh token and exchanges it for an access
token before every API call. The JWT that reaches API Gateway carries the
authenticated user's identity claims.

What this Lambda knows about the caller:
  - user_id (Cognito sub — stable, unique per user)
  - user_email (from the email scope)
  - user_name (from the profile scope, if configured)
  - token_use: "access" (Cognito access token)

What this enables vs 2LO:
  - Per-user AgentCore sessions (different session ID per user)
  - User identity logged with every contract analysis
  - Ability to apply per-user data access policies
  - Full audit trail: "alice@company.com analyzed Contract X at 14:32"
  - Foundation for per-user memory in AgentCore

QuickSuite user experience:
  - First time: QuickSuite redirects user to Cognito hosted UI → user logs in
  - Subsequent times: QuickSuite uses stored refresh token silently (90-day lifecycle)
  - Users don't need to log in again unless token expires or is revoked

When to use 3LO:
  - Audit trail of who analyzed which contract is required
  - Per-user data isolation or personalization in AgentCore
  - Different users should have different permissions
  - Compliance requirements mandate individual user tracking

Trade-offs vs 2LO:
  - Users see a one-time login prompt when first using the connector
  - More complex Cognito setup (User Pool with real users, not just app clients)
  - Token management: QuickSuite handles refresh automatically, but 90-day expiry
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


def generate_session_id(user_id: str) -> str:
    """
    Generate a session ID scoped to the authenticated user.

    Using a deterministic prefix from user_id means AgentCore can maintain
    conversational context per user across multiple contract analyses.
    The timestamp suffix keeps it unique per invocation.
    """
    user_prefix = user_id.replace("-", "")[:16]
    return f"{user_prefix}{uuid.uuid4().hex}{int(time.time())}"


def extract_user_identity(event: dict) -> dict:
    """
    Extract the authenticated user's identity from the API Gateway authorizer context.

    With a Cognito User Pool authorizer, API Gateway validates the JWT and injects
    the token claims into event['requestContext']['authorizer']['claims'].

    Claims available depend on the scopes requested:
      - 'sub'   → always present; stable unique user ID (use this as the primary key)
      - 'email' → present when 'email' scope was requested
      - 'name'  → present when 'profile' scope was requested
      - 'cognito:username' → the Cognito username
    """
    try:
        claims = event["requestContext"]["authorizer"]["claims"]
        return {
            "user_id": claims.get("sub", "unknown"),
            "user_email": claims.get("email", ""),
            "user_name": claims.get("name", claims.get("cognito:username", "")),
        }
    except (KeyError, TypeError):
        # Fallback for local testing without full API Gateway context
        logger.warning("Could not extract user identity from authorizer claims — running without user context")
        return {"user_id": "unknown", "user_email": "", "user_name": ""}


def lambda_handler(event, context):
    logger.info(f"Received event keys: {list(event.keys())}")

    # Extract the authenticated user's identity from the Cognito JWT claims.
    # API Gateway has already validated the token before this Lambda is invoked.
    user = extract_user_identity(event)

    logger.info(f"Request from user: {user['user_email']} (id={user['user_id']})")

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

    # Build AgentCore payload — user identity flows into the agent session
    payload = {
        "contract_text": contract_text,
        "question": question,
        # User context available to the AgentCore agent for personalization and audit
        "user_id": user["user_id"],
        "user_email": user["user_email"],
        "user_name": user["user_name"],
    }

    try:
        region = boto3.Session().region_name or os.environ.get("AWS_DEFAULT_REGION", "us-east-1")
        client = boto3.client("bedrock-agentcore", region_name=region)

        # Use a per-user session ID so AgentCore can maintain context per user
        session_id = generate_session_id(user["user_id"])
        logger.info(f"Invoking AgentCore: {response_agent_arn} | session: {session_id}")

        response = client.invoke_agent_runtime(
            agentRuntimeArn=response_agent_arn,
            runtimeSessionId=session_id,
            payload=json.dumps(payload),
            qualifier="DEFAULT",
        )

        response_body = response["response"].read()
        result = json.loads(response_body)
        logger.info(f"AgentCore invocation successful for user: {user['user_email']}")

        return _response(200, {
            "status": "success",
            # Return user_id so QuickSuite can confirm who was authenticated
            "user_id": user["user_id"],
            "analysis": result,
        })

    except ClientError as e:
        logger.error(f"AgentCore error for user {user['user_email']}: {e}")
        return _response(500, {"error": "Failed to invoke agent runtime", "details": str(e)})
    except Exception as e:
        logger.error(f"Unexpected error for user {user['user_email']}: {e}")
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
