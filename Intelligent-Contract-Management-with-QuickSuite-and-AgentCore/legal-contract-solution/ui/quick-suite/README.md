# Amazon QuickSuite Integration — Authentication Guide

This directory contains two complete implementations of the QuickSuite connector for the Legal Contract AgentCore API. They differ in one fundamental dimension: **does the backend know who the individual user is?**

```
ui/quick-suite/
├── 2lo/    ← Application-level auth (client_credentials)
│            All users share one identity. Simpler, but no per-user tracking.
│
└── 3lo/    ← User-level auth (authorization_code)
             Each user logs in individually. Full audit trail and identity propagation.
```

---

## The Core Dilemma

When you expose an AgentCore agent through an OpenAPI connector in QuickSuite, you face a design choice that shapes your entire security and audit posture:

> **Does QuickSuite authenticate as an application, or do individual users authenticate themselves?**

This isn't just a technical detail. It determines whether your compliance team can answer the question: *"Who analyzed contract X on Tuesday afternoon?"*

---

## How QuickSuite Uses the OpenAPI Schema

Before diving into the auth models, it's important to understand what the OpenAPI schema actually does.

When a QuickSuite admin imports an OpenAPI schema, **each `path + operation` becomes one callable tool** available to the QuickSuite agent. The agent's LLM reads the `summary` and `description` fields to decide when and how to call the tool. The `requestBody.properties` descriptions tell the LLM what data to pass in.

```
OpenAPI schema imported into QuickSuite
        │
        ├── paths./analyze.post.summary      → Tool name the LLM sees
        ├── paths./analyze.post.description  → When to call this tool
        ├── paths./analyze.post.requestBody  → What parameters to fill in
        └── components.securitySchemes       → How QuickSuite fetches auth credentials
```

The AgentCore agents (Legal Clause, Risk, Compliance, Response) are **completely invisible to QuickSuite**. It only sees the single `/analyze` endpoint. The multi-agent orchestration is a backend implementation detail.

---

## 2LO: Application-Level Authentication (Client Credentials)

**Folder:** `2lo/`

### How it works

```
QuickSuite admin configures: client_id + client_secret (shared, one-time setup)
        │
        ▼
Every API call:
  1. QuickSuite → POST /oauth2/token (client_id, client_secret, grant_type=client_credentials)
  2. Cognito   → Issues JWT for "the QuickSuite application"
  3. QuickSuite → POST /analyze (Authorization: Bearer <app-token>)
  4. API GW    → Validates token scope (binary: yes/no access)
  5. Lambda    → Receives request with NO user identity
  6. AgentCore → Processes contract anonymously
```

### What the Lambda sees in 2LO

```python
# event['requestContext']['authorizer'] in 2LO:
{
    "scopes": "legal-contract-api/analyze",
    # No 'claims' object — no user identity available
}
```

### QuickSuite connector configuration

In QuickSuite, when importing the `2lo/openapi_schema.json`, select **"Application authentication"** with `client_credentials` grant type. No user login prompt will ever appear.

### When to use 2LO

| Situation | 2LO appropriate? |
|---|---|
| All users can analyze any contract | Yes |
| Audit trail by individual user not needed | Yes |
| Fully automated pipeline (no human) | Yes |
| Compliance requires per-user records | **No — use 3LO** |
| Users should only see their own contracts | **No — use 3LO** |
| AgentCore needs to know who is asking | **No — use 3LO** |

### Files

| File | Purpose |
|---|---|
| `2lo/openapi_schema.json` | OpenAPI schema with `clientCredentials` flow — import into QuickSuite |
| `2lo/lambda_handler.py` | Lambda handler — proxies to AgentCore, no user identity |
| `deployment/deploy_2lo.py` | Deploys Cognito (app client), API Gateway, Lambda |

---

## 3LO: User-Level Authentication (Authorization Code)

**Folder:** `3lo/`

### How it works

```
First time a user triggers the connector:
  1. QuickSuite → Redirects user to Cognito Hosted UI login page
  2. User       → Enters their credentials (email + password)
  3. Cognito    → Redirects back to QuickSuite with authorization code
  4. QuickSuite → Exchanges code for access_token + refresh_token
  5. QuickSuite → Stores per-user refresh token (90-day lifecycle, auto-refreshed)

Every subsequent API call (seamless for the user):
  6. QuickSuite → Uses stored refresh token to get fresh access_token
  7. QuickSuite → POST /analyze (Authorization: Bearer <user-token>)
  8. API GW    → Validates token, injects user claims into request context
  9. Lambda    → Reads user_id (sub), user_email from claims
 10. AgentCore → Receives contract + user identity, uses per-user session ID
```

### What the Lambda sees in 3LO

```python
# event['requestContext']['authorizer']['claims'] in 3LO:
{
    "sub": "a1b2c3d4-...",          # Stable unique user ID — use as primary key
    "email": "alice@company.com",   # From 'email' scope
    "name": "Alice Smith",          # From 'profile' scope
    "cognito:username": "alice@company.com",
    "token_use": "access",
    "exp": "1735000000",
    ...
}
```

The `sub` claim is the user's stable, unique identifier. It never changes even if the user's email changes. Use it as the primary key for any per-user data.

### QuickSuite connector configuration

In QuickSuite, when importing the `3lo/openapi_schema.json`, select **"User authentication"** with `authorization_code` grant type. Users will see a one-time login prompt the first time they use the connector. After that, QuickSuite handles token refresh silently.

### What you need to prepare

Before users can log in, create their accounts in the Cognito User Pool:

```bash
aws cognito-idp admin-create-user \
  --user-pool-id <pool-id-from-deploy-output> \
  --username alice@company.com \
  --user-attributes Name=email,Value=alice@company.com Name=name,Value="Alice Smith" \
  --temporary-password "TempPass123!"
```

Users will be asked to set a permanent password on first login.

### When to use 3LO

| Situation | 3LO appropriate? |
|---|---|
| Compliance requires "who analyzed what" | Yes |
| Different users have different data access | Yes |
| AgentCore should maintain per-user memory | Yes |
| Legal team needs sign-off audit trail | Yes |
| Users should see only their own past analyses | Yes |
| Simple internal tool, all users equal | **2LO may be simpler** |

### Files

| File | Purpose |
|---|---|
| `3lo/openapi_schema.json` | OpenAPI schema with `authorizationCode` flow — import into QuickSuite |
| `3lo/lambda_handler.py` | Lambda handler — extracts user identity, passes to AgentCore |
| `deployment/deploy_3lo.py` | Deploys Cognito User Pool (with user directory), API Gateway, Lambda |

---

## Side-by-Side Comparison

| | 2LO (Client Credentials) | 3LO (Authorization Code) |
|---|---|---|
| **OpenAPI flow** | `clientCredentials` | `authorizationCode` |
| **Who authenticates** | QuickSuite application | Individual user |
| **User login prompt** | Never | Once per user (then silent) |
| **Cognito setup** | App Client only | User Pool + App Client + User directory |
| **Lambda sees** | Scope claim only | `sub`, `email`, `name` per user |
| **AgentCore session** | Shared anonymous session | Per-user session ID |
| **Audit trail** | "QuickSuite app called /analyze" | "alice@company.com called /analyze" |
| **Per-user data isolation** | Not possible | Achievable via `user_id` |
| **Token lifetime** | Configurable (default 1hr) | Access: 1hr, Refresh: 90 days |
| **Deployment complexity** | Low | Medium |
| **QuickSuite UX** | No login steps | One-time login per user |

---

## Scopes: What They Mean in Each Model

### 2LO scopes — capability gates

In `client_credentials`, scopes restrict what the **application** can do:

```json
"scopes": {
  "legal-contract-api/analyze": "Submit contracts for AI analysis"
}
```

These are custom resource server scopes defined in Cognito. API Gateway checks for their presence (binary yes/no). The Lambda doesn't inspect them. They're essentially an on/off switch for API access.

### 3LO scopes — identity claims

In `authorization_code`, scopes determine which **user attributes** are included in the token:

```json
"scopes": {
  "openid":   "Enables ID token with stable user sub",
  "email":    "User's verified email address",
  "profile":  "User's name and other attributes"
}
```

These are standard OIDC scopes. They don't gate API access — they control what personal information flows into the JWT that API Gateway passes to Lambda.

---

## Deployment Instructions

### Deploy 2LO

```bash
cd legal-contract-solution

# Deploy agents first (if not already done)
python deployment/deploy_agents.py

# Deploy 2LO QuickSuite integration
python deployment/deploy_2lo.py
```

Outputs written to: `deployment/outputs/quicksuite_integration_config.json`

### Deploy 3LO

```bash
cd legal-contract-solution

# Deploy agents first (if not already done)
python deployment/deploy_agents.py

# Set your QuickSuite OAuth callback URL
export QUICKSUITE_CALLBACK_URL="https://your-quicksuite-instance/oauth/callback"

# Deploy 3LO QuickSuite integration
python deployment/deploy_3lo.py
```

Outputs written to: `deployment/outputs/quicksuite_3lo_config.json`

After deploying 3LO, create user accounts in the Cognito User Pool before users can log in.

---

## Importing into QuickSuite

1. Go to **QuickSuite Admin → Connectors → Custom Connector**
2. Select **"Import OpenAPI schema"**
3. Upload the schema file for your chosen auth model:
   - 2LO: `deployment/outputs/quicksuite_openapi_schema.json`
   - 3LO: `deployment/outputs/quicksuite_3lo_openapi_schema.json`
4. QuickSuite reads the `securitySchemes` to determine the auth type automatically
5. Enter the credentials from the corresponding config file
6. For 3LO: QuickSuite will prompt each user to log in on first use
