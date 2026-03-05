"""
3LO (Three-Legged OAuth / Authorization Code) Lambda Handler
=============================================================
With short-term and long-term AgentCore Memory support.

Auth model: Each QuickSuite user logs in individually via Cognito.
The user's identity (sub, email) flows through API Gateway into this Lambda
and down to the AgentCore session.

Memory model:
  SHORT-TERM  — turn-by-turn events stored during/after each session via create_event().
                AgentCore can reference these within the same session.

  LONG-TERM   — insights extracted asynchronously from short-term events by AgentCore
                (semantic extraction strategy). Available ~2-5 min after first events.
                Retrieved before each invocation via retrieve_memory_records(), giving
                the agent context about the user's past contract analyses.

Memory is namespaced per user: user/{cognito_sub}/contracts
Each user's history is fully isolated — users cannot see each other's memory.

Memory is optional infrastructure: if MEMORY_ID is not set or memory calls fail,
the Lambda continues normally and returns a standard analysis. Memory errors are
logged but never surfaced as API errors.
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

MEMORY_ID = os.environ.get("MEMORY_ID")  # Set by deploy_3lo.py; None if memory not deployed


# ---------------------------------------------------------------------------
# Session ID
# ---------------------------------------------------------------------------

def generate_session_id(user_id: str) -> str:
    """
    Generate a session ID scoped to the authenticated user.

    Prefix from user_id keeps the session associated with this user in
    AgentCore's short-term memory store. Timestamp suffix ensures uniqueness
    per invocation so each contract analysis is a distinct session.
    """
    user_prefix = user_id.replace("-", "")[:16]
    return f"{user_prefix}{uuid.uuid4().hex}{int(time.time())}"


# ---------------------------------------------------------------------------
# User identity
# ---------------------------------------------------------------------------

def extract_user_identity(event: dict) -> dict:
    """
    Extract the authenticated user's identity from the API Gateway authorizer context.

    With a Cognito User Pool authorizer, API Gateway validates the JWT and injects
    all token claims into event['requestContext']['authorizer']['claims'].

    Claims available (depends on scopes requested):
      sub                  → stable unique user ID — never changes, use as primary key
      email                → present when 'email' scope requested
      name                 → present when 'profile' scope requested
      cognito:username     → the Cognito username
    """
    try:
        claims = event["requestContext"]["authorizer"]["claims"]
        return {
            "user_id":    claims.get("sub", "unknown"),
            "user_email": claims.get("email", ""),
            "user_name":  claims.get("name", claims.get("cognito:username", "")),
        }
    except (KeyError, TypeError):
        logger.warning("Could not extract user identity from authorizer claims — running without user context")
        return {"user_id": "unknown", "user_email": "", "user_name": ""}


# ---------------------------------------------------------------------------
# Long-term memory: retrieve
# ---------------------------------------------------------------------------

def retrieve_user_memory(memory_client, user_id: str, question: str) -> list[str]:
    """
    Retrieve relevant long-term memory records for this user before invoking the agent.

    Uses semantic search: AgentCore finds memory records whose extracted content
    is semantically similar to the current question. This surfaces things like:
      - "User previously flagged high IP-risk clauses in software NDAs"
      - "User prefers executive-style summaries over technical details"
      - "User's last 3 analyses were all vendor contracts with indemnity concerns"

    Returns a list of summary strings to include in the agent prompt as context.
    Returns [] if:
      - No memory exists yet for this user (first use — completely normal)
      - Memory service is unavailable
      - Any error occurs (memory is additive, not load-bearing)
    """
    if not MEMORY_ID:
        return []

    namespace = f"user/{user_id}/contracts"

    try:
        response = memory_client.retrieve_memory_records(
            memoryId=MEMORY_ID,
            namespace=namespace,
            searchCriteria={
                "searchQuery": question or "contract analysis risk compliance clauses",
            },
        )

        records = response.get("memoryRecords", [])
        summaries = [r["content"]["text"] for r in records if r.get("content", {}).get("text")]

        if summaries:
            logger.info(f"Retrieved {len(summaries)} memory records for user {user_id}")
        else:
            logger.info(f"No existing memory records for user {user_id} (first use or no matches)")

        return summaries

    except ClientError as e:
        logger.warning(f"Could not retrieve memory for user {user_id}: {e}")
        return []
    except Exception as e:
        logger.warning(f"Unexpected error retrieving memory for user {user_id}: {e}")
        return []


# ---------------------------------------------------------------------------
# Short-term memory: store
# ---------------------------------------------------------------------------

def store_interaction(
    memory_client,
    user_id: str,
    session_id: str,
    contract_text: str,
    question: str,
    result: dict,
) -> None:
    """
    Store this contract analysis as a short-term memory event.

    AgentCore's semantic extraction strategy runs asynchronously in the background,
    processing these raw events into structured long-term memory records.
    Those records will be available for future retrieve_user_memory() calls.

    Stored as a two-turn conversation:
      user turn      → what the user asked (question + contract summary)
      assistant turn → what the agent concluded (summary of analysis result)

    The full contract text is NOT stored verbatim — only a brief description —
    to keep memory payloads small and relevant for future semantic retrieval.

    This call is fire-and-forget: errors are logged but never raised.
    The main API response is already sent before this completes.
    """
    if not MEMORY_ID:
        return

    namespace = f"user/{user_id}/contracts"

    # Build a brief summary of the result for the assistant turn
    # Avoid storing the full JSON blob — a concise summary is more useful for recall
    analysis_summary = _summarise_result(result)

    contract_snippet = contract_text[:300].strip()
    if len(contract_text) > 300:
        contract_snippet += "... [truncated]"

    user_turn_content = (
        f"Analyzed contract: {contract_snippet}\n"
        f"Question: {question}" if question else f"Analyzed contract: {contract_snippet}"
    )

    try:
        memory_client.create_event(
            memoryId=MEMORY_ID,
            actorId=user_id,       # Per-user isolation
            sessionId=session_id,  # Groups turns within this analysis session
            namespace=namespace,
            payload=[
                {"role": "user",      "content": {"text": user_turn_content}},
                {"role": "assistant", "content": {"text": analysis_summary}},
            ],
        )
        logger.info(f"Stored memory event for user {user_id} in session {session_id}")

    except ClientError as e:
        logger.warning(f"Could not store memory event for user {user_id}: {e}")
    except Exception as e:
        logger.warning(f"Unexpected error storing memory event for user {user_id}: {e}")


def _summarise_result(result: dict) -> str:
    """
    Extract a concise text summary from the AgentCore response for memory storage.
    Tries to find the most human-readable part of the result.
    """
    try:
        # Try to get the final response text from the nested response structure
        analysis = result.get("contract_analysis", result)
        response_part = analysis.get("response", analysis)

        # If it's a nested dict, look for a summary or final_response key
        if isinstance(response_part, dict):
            for key in ("summary_response", "final_response", "summary", "response"):
                if key in response_part and isinstance(response_part[key], str):
                    text = response_part[key]
                    return text[:500] + ("..." if len(text) > 500 else "")

        # Fallback: stringify up to 500 chars
        text = json.dumps(response_part)
        return text[:500] + ("..." if len(text) > 500 else "")

    except Exception:
        return "Contract analysis completed."


# ---------------------------------------------------------------------------
# Main handler
# ---------------------------------------------------------------------------

def lambda_handler(event, context):
    logger.info(f"Received event keys: {list(event.keys())}")

    # 1. Extract the authenticated user's identity from Cognito JWT claims.
    #    API Gateway validated the token before this Lambda was invoked.
    user = extract_user_identity(event)
    logger.info(f"Request from user: {user['user_email']} (id={user['user_id']})")

    # 2. Parse request body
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

    # 3. Build per-user session ID
    session_id = generate_session_id(user["user_id"])

    # 4. Retrieve relevant long-term memory records for this user.
    #    On first use this returns [] — the agent works normally without history.
    region = boto3.Session().region_name or os.environ.get("AWS_DEFAULT_REGION", "us-east-1")
    memory_client = boto3.client("bedrock-agentcore", region_name=region)

    memory_context = retrieve_user_memory(memory_client, user["user_id"], question)

    # 5. Build AgentCore payload — user identity and memory context included
    payload = {
        "contract_text": contract_text,
        "question": question,
        # User identity — lets response_agent personalise and log who is asking
        "user_id":    user["user_id"],
        "user_email": user["user_email"],
        "user_name":  user["user_name"],
        # Long-term memory context — past analyses retrieved from memory store
        # Empty list on first use; populated on subsequent analyses
        "memory_context": memory_context,
    }

    # 6. Invoke AgentCore
    try:
        agentcore_client = boto3.client("bedrock-agentcore", region_name=region)

        logger.info(
            f"Invoking AgentCore: {response_agent_arn} | "
            f"session: {session_id} | "
            f"memory records: {len(memory_context)}"
        )

        response = agentcore_client.invoke_agent_runtime(
            agentRuntimeArn=response_agent_arn,
            runtimeSessionId=session_id,
            payload=json.dumps(payload),
            qualifier="DEFAULT",
        )

        response_body = response["response"].read()
        result = json.loads(response_body)
        logger.info(f"AgentCore invocation successful for user: {user['user_email']}")

    except ClientError as e:
        logger.error(f"AgentCore error for user {user['user_email']}: {e}")
        return _response(500, {"error": "Failed to invoke agent runtime", "details": str(e)})
    except Exception as e:
        logger.error(f"Unexpected error for user {user['user_email']}: {e}")
        return _response(500, {"error": "Internal server error", "details": str(e)})

    # 7. Store this interaction in short-term memory for long-term extraction.
    #    Done AFTER the response is ready — memory write never delays the user.
    store_interaction(memory_client, user["user_id"], session_id, contract_text, question, result)

    return _response(200, {
        "status": "success",
        "user_id": user["user_id"],
        "analysis": result,
    })


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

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
