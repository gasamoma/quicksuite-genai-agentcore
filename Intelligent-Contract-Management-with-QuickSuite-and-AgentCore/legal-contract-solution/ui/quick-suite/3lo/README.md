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
- **Personalization**: AgentCore can reference the user's past analyses within their session context
