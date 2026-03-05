# 3LO — User-Level Authentication (Authorization Code)

This folder implements the **Three-Legged OAuth (3LO)** approach for the QuickSuite connector. Each QuickSuite user authenticates individually via Cognito. Their identity (`sub`, `email`) flows through API Gateway into the Lambda and down to the AgentCore session.

## Files

| File | Description |
|---|---|
| `openapi_schema.json` | OpenAPI 3.0 schema for QuickSuite import — uses `authorizationCode` flow |
| `lambda_handler.py` | Lambda function — extracts user identity from JWT claims, passes to AgentCore |

Deployment script: `../../deployment/deploy_3lo.py`

## Auth Flow

```
First use (per user — one time only):
[QuickSuite] ──redirects user──────► [Cognito Hosted UI]
                                      User enters email + password
                                                │
                                      Cognito issues authorization code
                                                │
[QuickSuite] ──exchanges code──────► [Cognito]
              receives access_token + refresh_token
              stores refresh_token per user (90-day lifecycle)

Every API call (seamless after first login):
[QuickSuite] ──POST /analyze──────► [API Gateway]
              Authorization: Bearer <user-access-token>
                          │
              API GW validates token, injects claims
                          │
                          ▼
                      [Lambda]
              claims.sub   = "a1b2c3d4-..."
              claims.email = "alice@company.com"
                          │
                          ▼
                  [AgentCore Agent]
              payload includes user_id + user_email
              per-user session ID for contextual memory
```

## What the Lambda receives

The API Gateway Cognito authorizer validates the user's token and injects all JWT claims into the Lambda event. The Lambda reads them from `event['requestContext']['authorizer']['claims']`:

```python
claims = event['requestContext']['authorizer']['claims']

# Always present:
user_id    = claims['sub']               # "a1b2c3d4-e5f6-..."  (stable, use as PK)

# Present when 'email' scope was requested:
user_email = claims['email']             # "alice@company.com"

# Present when 'profile' scope was requested:
user_name  = claims['name']             # "Alice Smith"
username   = claims['cognito:username'] # "alice@company.com"
```

The `sub` claim is the Cognito-assigned unique identifier for the user. It is stable — it never changes even if the user's email changes. Use it as the primary key for any per-user storage.

## Cognito configuration (created by deploy_3lo.py)

- **User Pool**: Full user directory with email as username, email auto-verification
- **App Client**: `authorization_code` grant with `GenerateSecret=True`
- **Scopes**: OIDC standard scopes — `openid`, `email`, `profile`
- **Hosted UI domain**: Cognito hosts the login page at `legal-qs-3lo-{timestamp}.auth.{region}.amazoncognito.com`
- **Callback URL**: Must exactly match the QuickSuite OAuth redirect URI

## Before users can log in

Users must exist in the Cognito User Pool. Create them after running `deploy_3lo.py`:

```bash
# Create a single user
aws cognito-idp admin-create-user \
  --user-pool-id <user_pool_id> \
  --username alice@company.com \
  --user-attributes \
    Name=email,Value=alice@company.com \
    Name=name,Value="Alice Smith" \
  --temporary-password "TempPass123!"

# User will be required to set a permanent password on first login
```

For bulk user creation, use a CSV import or connect Cognito to your corporate identity provider (SAML/OIDC federation).

## QuickSuite connector setup

When importing `openapi_schema.json` into QuickSuite:
1. QuickSuite reads `securitySchemes.oauth2.flows.authorizationCode` automatically
2. Select **"User authentication"** in the connector settings
3. Enter the `client_id`, `client_secret`, `authorization_url`, `token_url`, and `callback_url` from the deploy output
4. The Callback URL in QuickSuite must match exactly what was set in `QUICKSUITE_CALLBACK_URL` during deployment
5. Set requested scopes to: `openid email profile`

## User experience

- **First use**: QuickSuite displays a "Connect your account" prompt. Clicking it redirects the user to the Cognito Hosted UI login page. After login, they return to QuickSuite automatically.
- **Subsequent use**: Completely seamless — QuickSuite uses the stored refresh token silently. No login prompt.
- **Token expiry**: Refresh tokens last 90 days by default. If expired, QuickSuite shows the login prompt again.
- **Revocation**: An admin can invalidate a user's sessions in the Cognito console, forcing re-login.

## What 3LO enables vs 2LO

- **Full audit trail**: Every contract analysis in CloudWatch/CloudTrail is tagged with the user's email
- **Per-user AgentCore sessions**: `generate_session_id(user_id)` creates a stable session prefix per user, allowing AgentCore to maintain conversational context across multiple analyses by the same user
- **User-level data policies**: The Lambda can enforce "can this user analyze this contract?" before invoking AgentCore
- **Personalization via memory**: AgentCore references the user's past analyses when synthesizing each new response (see below)

---

## Memory: Short-Term and Long-Term

### Overview

When `MEMORY_ID` is configured (set by `deploy_memory.py` + `deploy_3lo.py`), the Lambda adds two memory operations around every AgentCore invocation:

```
User submits contract
        │
        ▼
[Lambda] retrieve_user_memory()
  → semantic search of user's past analyses in AgentCore memory store
  → returns list of extracted insight strings (empty on first use)
        │
        ▼
[Lambda] invoke_agent_runtime(payload includes memory_context=[...])
        │
        ▼
[response_agent.py] includes memory_context in synthesis prompt:
  "Context from this user's previous analyses:
   - User flagged high IP-risk in prior NDA
   - User prefers executive summaries"
        │
        ▼
[Lambda] store_interaction()
  → create_event() stores user turn + assistant response in short-term memory
  → AgentCore's semantic extraction runs async in background (~2-5 min)
  → extracted insights become available for future retrieve calls
```

### Short-term memory

Stored via `create_event()` after each analysis. Groups the user's question and the agent's response as a two-turn conversation within a session. Gives AgentCore within-session context — if a user asks follow-up questions in the same session, the agent remembers earlier turns.

### Long-term memory

Extracted asynchronously from short-term events by AgentCore's semantic extraction strategy. Produces structured insights like:

- *"User analyzed a software NDA on 2026-03-05 — identified high IP ownership risk"*
- *"User has reviewed 4 vendor contracts; indemnity and liability caps are a recurring concern"*
- *"User prefers risk summaries to lead with the most critical issues first"*

These are retrieved before each new analysis via `retrieve_memory_records()` and injected into the agent prompt as context.

### Memory namespace

All of a user's memory is stored under:
```
user/{cognito_sub}/contracts
```

The `cognito_sub` claim is the stable, unique Cognito user identifier. Even if a user's email changes, their memory namespace remains the same. Users cannot access each other's memory.

### Memory is optional

If `MEMORY_ID` is not set (i.e. `deploy_memory.py` was not run), the Lambda skips all memory operations and the agent works normally. Memory errors are logged but never returned as API errors — the analysis result is always returned regardless.

### Retention

Memory events expire after 90 days (configured in `deploy_memory.py`). Long-term extracted records follow the same retention window.
