#!/usr/bin/env python3
"""
AgentCore Memory Resource Deployment
=====================================

Run this ONCE before deploy_agents.py. Creates the memory resource that all
agents will share for per-user short-term and long-term memory.

Memory architecture:
  - One memory resource shared across all legal contract agents
  - Namespaced per user: user/{cognito_sub}/contracts
  - Short-term:  turn-by-turn events within a single contract analysis session
  - Long-term:   extracted insights across sessions (past analyses, user preferences,
                 recurring risk patterns) — available ~2-5 min after first events are stored

Output:
  deployment/outputs/memory_config.json  ← read by deploy_agents.py and deploy_3lo.py
"""

import os
import sys
import json
import boto3
from botocore.exceptions import ClientError


MEMORY_NAME = "legal-contract-user-memory"
EVENT_EXPIRY_DAYS = 90  # How long raw events are retained before being purged


def get_aws_account_info():
    try:
        sts = boto3.client("sts")
        identity = sts.get_caller_identity()
        account_id = identity["Account"]
        region = boto3.Session().region_name or os.environ.get("AWS_DEFAULT_REGION", "us-east-1")
        return account_id, region
    except Exception as e:
        print(f"Failed to get AWS account info: {e}")
        return None, None


def create_memory_resource(client, region, account_id):
    """
    Create the AgentCore memory resource.

    The memory resource is the container that holds:
    - Short-term events (raw turn-by-turn interactions, stored immediately)
    - Long-term records (extracted insights, processed async in background)

    Memory is namespaced by actor_id (user's Cognito sub) so each user's
    history is completely isolated from other users.
    """
    try:
        # Check if memory resource already exists
        existing = client.list_memories()
        for mem in existing.get("memories", []):
            if mem.get("name") == MEMORY_NAME:
                memory_id = mem["id"]
                memory_arn = mem["arn"]
                print(f"Memory resource already exists: {memory_id}")
                return memory_id, memory_arn

        response = client.create_memory(
            name=MEMORY_NAME,
            description=(
                "Per-user memory for legal contract analysis. "
                "Stores short-term session events and extracts long-term insights "
                "such as past risk findings, user preferences, and recurring clause patterns. "
                f"Events expire after {EVENT_EXPIRY_DAYS} days."
            ),
            eventExpiryDuration=EVENT_EXPIRY_DAYS,
            memoryStrategies=[
                {
                    # Semantic extraction: AgentCore reads events and extracts
                    # structured facts like "User flagged high IP risk in NDA on 2026-03-05"
                    "semanticMemoryStrategy": {
                        "name": "contract-insight-extraction",
                        "description": "Extracts key findings, risk patterns, and user preferences from contract analyses",
                    }
                }
            ],
        )

        memory_id = response["memory"]["id"]
        memory_arn = response["memory"]["arn"]
        print(f"Created memory resource: {memory_id}")
        print(f"ARN: {memory_arn}")
        return memory_id, memory_arn

    except ClientError as e:
        print(f"Failed to create memory resource: {e}")
        return None, None
    except Exception as e:
        # If the API shape differs from expected, surface the error clearly
        print(f"Unexpected error creating memory: {e}")
        print("Check that bedrock-agentcore memory is available in your region.")
        return None, None


def main():
    print("AgentCore Memory Resource Deployment")
    print("=" * 50)

    account_id, region = get_aws_account_info()
    if not account_id:
        return 1

    print(f"Account: {account_id}  |  Region: {region}")

    client = boto3.client("bedrock-agentcore", region_name=region)

    print(f"\nCreating memory resource '{MEMORY_NAME}'...")
    memory_id, memory_arn = create_memory_resource(client, region, account_id)
    if not memory_id:
        return 1

    config = {
        "memory_id": memory_id,
        "memory_arn": memory_arn,
        "memory_name": MEMORY_NAME,
        "event_expiry_days": EVENT_EXPIRY_DAYS,
        "namespace_pattern": "user/{user_id}/contracts",
    }

    os.makedirs("deployment/outputs", exist_ok=True)
    with open("deployment/outputs/memory_config.json", "w") as f:
        json.dump(config, f, indent=2)

    print(f"\n{'='*50}")
    print("MEMORY RESOURCE READY")
    print(f"{'='*50}")
    print(f"  Memory ID:  {memory_id}")
    print(f"  Memory ARN: {memory_arn}")
    print(f"  Expiry:     {EVENT_EXPIRY_DAYS} days")
    print(f"  Namespace:  user/{{user_id}}/contracts  (per-user isolation)")
    print(f"\n  Written to: deployment/outputs/memory_config.json")
    print(f"\nNext steps:")
    print(f"  python deployment/deploy_agents.py   (picks up memory config automatically)")
    print(f"  python deployment/deploy_3lo.py      (passes MEMORY_ID to Lambda)")

    return 0


if __name__ == "__main__":
    sys.exit(main())
