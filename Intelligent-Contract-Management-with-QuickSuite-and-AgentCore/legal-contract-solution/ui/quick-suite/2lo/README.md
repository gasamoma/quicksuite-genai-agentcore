# 2LO — Application-Level Authentication (Client Credentials)

This folder implements the **Two-Legged OAuth (2LO)** approach for the QuickSuite connector. QuickSuite authenticates as a single application using a shared `client_id` and `client_secret`. No individual user identity is propagated to the backend.

## Files

| File | Description |
|---|---|
| `openapi_schema.json` | OpenAPI 3.0 schema for QuickSuite import — uses `clientCredentials` flow |
| `lambda_handler.py` | Lambda function deployed behind API Gateway — proxies to AgentCore |

Deployment script: `../../deployment/deploy_2lo.py`

## Auth Flow

```
[QuickSuite] ──POST /oauth2/token──► [Cognito]
              client_id + client_secret
                          │
                          ▼
              Cognito issues app-level JWT
                          │
[QuickSuite] ──POST /analyze──────► [API Gateway]
              Authorization: Bearer <app-token>
                          │
              API GW validates scope
                          │
                          ▼
                      [Lambda]
              No user identity in event
                          │
                          ▼
                  [AgentCore Agent]
              Anonymous contract analysis
```

## What the Lambda receives

The API Gateway Cognito authorizer validates the token scope but injects no user claims into the Lambda event. The Lambda's `event['requestContext']['authorizer']` contains only OAuth scope information:

```python
# In 2LO, no per-user claims are available
event['requestContext']['authorizer'] == {
    "scopes": "legal-contract-api/analyze"
}
```

## Cognito configuration (created by deploy_2lo.py)

- **User Pool**: Created with `AllowAdminCreateUserOnly=True` — no self-signup
- **App Client**: `client_credentials` grant only, `GenerateSecret=True`
- **Resource Server**: Custom scope `legal-contract-api/analyze`
- **No actual users**: The User Pool is used only as an OAuth server, not a user directory

## QuickSuite connector setup

When importing `openapi_schema.json` into QuickSuite:
1. QuickSuite reads `securitySchemes.oauth2.flows.clientCredentials` automatically
2. Select **"Application authentication"** in the connector settings
3. Enter the `client_id`, `client_secret`, and `token_url` from the deploy output
4. No Callback URL needed — there is no user redirect

## Known limitations

- **No audit trail per user**: All contract analyses appear as the QuickSuite application in CloudTrail
- **No per-user AgentCore sessions**: All users share the same anonymous session context
- **No data isolation**: Cannot restrict which contracts a specific user can analyze
- **Flat access model**: Any QuickSuite user who can trigger the connector has full access

If any of these limitations are a concern for your use case, see the `../3lo/` folder.
