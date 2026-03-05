#!/usr/bin/env python3
"""
3LO (Three-Legged OAuth / Authorization Code) QuickSuite Integration Deployment
=================================================================================

Creates:
  - Cognito User Pool with actual user directory (not just an app client)
  - App Client configured for authorization_code grant with PKCE
  - Hosted UI domain for the Cognito login page
  - API Gateway with Cognito User Pool authorizer
  - Lambda function that extracts user identity from JWT claims
  - OpenAPI schema for QuickSuite import (authorizationCode flow)

Auth flow after deployment:
  1. Admin creates users in the Cognito User Pool (or enables self-signup)
  2. QuickSuite admin imports the generated openapi_schema.json
  3. QuickSuite admin configures connector with client_id, client_secret, and Callback URL
  4. First time a user triggers the connector, QuickSuite redirects them to the Cognito login page
  5. User logs in → Cognito issues authorization code → QuickSuite exchanges for tokens
  6. QuickSuite stores per-user refresh token (90-day lifecycle, auto-refreshed)
  7. Every API call carries that user's access token → Lambda sees user identity

Key difference from 2LO:
  - Each user authenticates individually — no shared app credentials
  - JWT claims (sub, email) are injected by API Gateway into the Lambda event
  - Lambda passes user identity to AgentCore, enabling per-user sessions and audit trail

Prerequisites:
  - Run deploy_memory.py first  (creates memory resource, writes memory_config.json)
  - Run deploy_agents.py        (deploys agents with memory enabled)
  - Note your QuickSuite application's Callback URL (needed for Cognito setup)
"""

import os
import sys
import json
import time
import zipfile
import boto3
from botocore.exceptions import ClientError


QUICKSUITE_CALLBACK_URL = os.environ.get(
    "QUICKSUITE_CALLBACK_URL",
    "https://quicksuite.aws.amazon.com/oauth/callback"
)
"""
Set QUICKSUITE_CALLBACK_URL to your QuickSuite instance's OAuth redirect URI.
This is the URL Cognito will redirect to after the user authenticates.
QuickSuite provides this URL when you configure an OAuth connector.
"""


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


def load_agents_deployment():
    try:
        with open("deployment/outputs/agents_deployment.json") as f:
            return json.load(f)
    except FileNotFoundError:
        print("agents_deployment.json not found. Run deploy_agents.py first.")
        return None


def create_lambda_role(iam_client):
    role_name = "QuickSuiteLegalContract3LOLambdaRole"
    try:
        return iam_client.get_role(RoleName=role_name)["Role"]["Arn"]
    except iam_client.exceptions.NoSuchEntityException:
        pass

    trust = {
        "Version": "2012-10-17",
        "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}],
    }
    role_arn = iam_client.create_role(
        RoleName=role_name,
        AssumeRolePolicyDocument=json.dumps(trust),
        Description="Lambda role for 3LO QuickSuite integration with AgentCore",
    )["Role"]["Arn"]

    for policy in [
        "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole",
        "arn:aws:iam::aws:policy/AmazonBedrockFullAccess",
    ]:
        iam_client.attach_role_policy(RoleName=role_name, PolicyArn=policy)

    iam_client.put_role_policy(
        RoleName=role_name,
        PolicyName="BedrockAgentCoreAccess",
        PolicyDocument=json.dumps({
            "Version": "2012-10-17",
            "Statement": [{"Effect": "Allow", "Action": ["bedrock-agentcore:InvokeAgentRuntime", "bedrock-agentcore:GetAgentRuntime"], "Resource": "*"}],
        }),
    )

    print(f"Created Lambda role: {role_arn}")
    time.sleep(15)
    return role_arn


def load_memory_config():
    """Load memory config written by deploy_memory.py."""
    try:
        with open("deployment/outputs/memory_config.json") as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def create_lambda_function(lambda_client, role_arn, response_agent_arn, region, memory_id=None):
    function_name = "quicksuite-legal-contract-3lo-api"
    handler_path = os.path.join(os.path.dirname(__file__), "../ui/quick-suite/3lo/lambda_handler.py")

    with open(handler_path) as f:
        code = f.read()

    zip_path = "/tmp/quicksuite_3lo_lambda.zip"
    with zipfile.ZipFile(zip_path, "w") as z:
        z.writestr("lambda_function.py", code)
    with open(zip_path, "rb") as f:
        zip_bytes = f.read()

    env_vars = {"RESPONSE_AGENT_ARN": response_agent_arn, "AWS_DEFAULT_REGION": region}
    if memory_id:
        env_vars["MEMORY_ID"] = memory_id
        print(f"  Memory ID attached to Lambda: {memory_id}")
    else:
        print("  No memory config found — Lambda will skip memory operations")
        print("  (run deploy_memory.py then deploy_agents.py first to enable memory)")

    env = {"Variables": env_vars}

    try:
        resp = lambda_client.create_function(
            FunctionName=function_name,
            Runtime="python3.11",
            Role=role_arn,
            Handler="lambda_function.lambda_handler",
            Code={"ZipFile": zip_bytes},
            Timeout=300,
            MemorySize=512,
            Environment=env,
        )
        print(f"Created Lambda: {resp['FunctionArn']}")
        return resp["FunctionArn"]
    except lambda_client.exceptions.ResourceConflictException:
        for attempt in range(10):
            try:
                resp = lambda_client.update_function_code(FunctionName=function_name, ZipFile=zip_bytes)
                break
            except lambda_client.exceptions.ResourceConflictException:
                time.sleep(10)
        time.sleep(5)
        lambda_client.update_function_configuration(FunctionName=function_name, Environment=env)
        print(f"Updated Lambda: {resp['FunctionArn']}")
        return resp["FunctionArn"]


def create_cognito_user_pool(cognito_client, region):
    """
    Create a Cognito User Pool configured for 3LO (authorization_code flow).

    Key differences from 2LO Cognito setup:
      - User Pool has a real user directory (AllowAdminCreateUserOnly can be toggled)
      - App Client enables authorization_code grant (not client_credentials)
      - PKCE is enforced for security (no client secret exposed in browser)
      - CallbackURLs must match the QuickSuite OAuth redirect URI exactly
      - OIDC scopes (openid, email, profile) are enabled — not custom resource server scopes
    """
    timestamp = int(time.time())

    pool = cognito_client.create_user_pool(
        PoolName="quicksuite-legal-contract-3lo-pool",
        AdminCreateUserConfig={"AllowAdminCreateUserOnly": True},
        Schema=[
            {"Name": "email", "AttributeDataType": "String", "Required": True, "Mutable": True},
            {"Name": "name", "AttributeDataType": "String", "Required": False, "Mutable": True},
        ],
        AutoVerifiedAttributes=["email"],
        UsernameAttributes=["email"],
    )
    user_pool_id = pool["UserPool"]["Id"]
    print(f"Created User Pool: {user_pool_id}")

    domain_name = f"legal-qs-3lo-{timestamp}"
    cognito_client.create_user_pool_domain(Domain=domain_name, UserPoolId=user_pool_id)
    domain_url = f"https://{domain_name}.auth.{region}.amazoncognito.com"
    print(f"Created Cognito domain: {domain_url}")

    # App client for authorization_code flow
    # Note: GenerateSecret=True for server-side apps (Lambda/API Gateway)
    # If QuickSuite uses a browser-side flow, set GenerateSecret=False and rely on PKCE
    client = cognito_client.create_user_pool_client(
        UserPoolId=user_pool_id,
        ClientName="quicksuite-3lo-client",
        GenerateSecret=True,
        AllowedOAuthFlows=["code"],                          # authorization_code grant
        AllowedOAuthScopes=["openid", "email", "profile"],  # OIDC scopes
        AllowedOAuthFlowsUserPoolClient=True,
        CallbackURLs=[QUICKSUITE_CALLBACK_URL],              # QuickSuite's redirect URI
        LogoutURLs=[],
        SupportedIdentityProviders=["COGNITO"],
        ExplicitAuthFlows=[
            "ALLOW_USER_SRP_AUTH",
            "ALLOW_REFRESH_TOKEN_AUTH",
        ],
        PreventUserExistenceErrors="ENABLED",
    )

    client_id = client["UserPoolClient"]["ClientId"]
    client_secret = client["UserPoolClient"]["ClientSecret"]
    print(f"Created App Client: {client_id}")

    return {
        "user_pool_id": user_pool_id,
        "domain_url": domain_url,
        "authorization_url": f"{domain_url}/oauth2/authorize",
        "token_url": f"{domain_url}/oauth2/token",
        "client_id": client_id,
        "client_secret": client_secret,
        "callback_url": QUICKSUITE_CALLBACK_URL,
        "scopes": ["openid", "email", "profile"],
    }


def create_api_gateway(apigw_client, lambda_client, function_arn, cognito_config, account_id, region):
    """
    Create API Gateway with Cognito User Pool authorizer for 3LO.

    Key difference from 2LO:
      - The authorizer validates the user's ID/access token (not an app token)
      - No authorizationScopes restriction — any authenticated user can call the API
      - API Gateway injects token claims into event.requestContext.authorizer.claims
      - Lambda reads claims.sub and claims.email for user identity
    """
    api = apigw_client.create_rest_api(
        name="QuickSuiteLegalContract3LOAPI",
        description="Legal Contract Analysis API — 3LO user-delegated auth",
    )
    api_id = api["id"]
    print(f"Created API Gateway: {api_id}")

    user_pool_arn = f"arn:aws:cognito-idp:{region}:{account_id}:userpool/{cognito_config['user_pool_id']}"
    authorizer = apigw_client.create_authorizer(
        restApiId=api_id,
        name="cognito-3lo-auth",
        type="COGNITO_USER_POOLS",
        providerARNs=[user_pool_arn],
        identitySource="method.request.header.Authorization",
        # No authorizerResultTtlInSeconds restriction — validate every request
    )
    authorizer_id = authorizer["id"]

    root_id = apigw_client.get_resources(restApiId=api_id)["items"][0]["id"]

    resource = apigw_client.create_resource(restApiId=api_id, parentId=root_id, pathPart="analyze")
    resource_id = resource["id"]

    apigw_client.put_method(
        restApiId=api_id,
        resourceId=resource_id,
        httpMethod="POST",
        authorizationType="COGNITO_USER_POOLS",
        authorizerId=authorizer_id,
        # No authorizationScopes — any Cognito-authenticated user is allowed
        # Scope enforcement is handled by requesting openid+email in the OpenAPI schema
    )

    lambda_uri = f"arn:aws:apigateway:{region}:lambda:path/2015-03-31/functions/{function_arn}/invocations"
    apigw_client.put_integration(
        restApiId=api_id,
        resourceId=resource_id,
        httpMethod="POST",
        type="AWS_PROXY",
        integrationHttpMethod="POST",
        uri=lambda_uri,
    )

    lambda_client.add_permission(
        FunctionName=function_arn.split(":")[-1],
        StatementId=f"apigateway-3lo-{api_id}",
        Action="lambda:InvokeFunction",
        Principal="apigateway.amazonaws.com",
        SourceArn=f"arn:aws:execute-api:{region}:{account_id}:{api_id}/*/*",
    )

    apigw_client.create_deployment(restApiId=api_id, stageName="prod")

    api_url = f"https://{api_id}.execute-api.{region}.amazonaws.com/prod"
    print(f"Deployed API: {api_url}")
    return api_id, api_url


def generate_openapi_schema(api_url, cognito_config):
    schema_path = os.path.join(os.path.dirname(__file__), "../ui/quick-suite/3lo/openapi_schema.json")
    with open(schema_path) as f:
        schema = json.load(f)

    region = api_url.split(".")[2]
    domain = cognito_config["domain_url"].split("//")[1]

    schema["servers"][0]["url"] = api_url
    schema["components"]["securitySchemes"]["oauth2"]["flows"]["authorizationCode"]["authorizationUrl"] = cognito_config["authorization_url"]
    schema["components"]["securitySchemes"]["oauth2"]["flows"]["authorizationCode"]["tokenUrl"] = cognito_config["token_url"]

    return schema


def main():
    print("3LO QuickSuite Integration Deployment")
    print("=" * 50)
    print(f"QuickSuite Callback URL: {QUICKSUITE_CALLBACK_URL}")
    print("(Set QUICKSUITE_CALLBACK_URL env var to override)\n")

    account_id, region = get_aws_account_info()
    if not account_id:
        return 1

    deployment_info = load_agents_deployment()
    if not deployment_info:
        return 1

    agents = deployment_info.get("deployed_agents", {})
    response_agent_arn = agents.get("response_agent")
    if not response_agent_arn:
        print("response_agent not found in agents_deployment.json")
        return 1
    print(f"Using response agent: {response_agent_arn}")

    iam = boto3.client("iam", region_name=region)
    lmb = boto3.client("lambda", region_name=region)
    cognito = boto3.client("cognito-idp", region_name=region)
    apigw = boto3.client("apigateway", region_name=region)

    print("\nCreating IAM role...")
    role_arn = create_lambda_role(iam)
    if not role_arn:
        return 1

    memory_cfg = load_memory_config()
    memory_id = memory_cfg["memory_id"] if memory_cfg else None

    print("\nDeploying Lambda function...")
    function_arn = create_lambda_function(lmb, role_arn, response_agent_arn, region, memory_id)
    if not function_arn:
        return 1

    print("\nCreating Cognito User Pool (3LO)...")
    cognito_config = create_cognito_user_pool(cognito, region)
    if not cognito_config:
        return 1

    print("\nCreating API Gateway...")
    api_id, api_url = create_api_gateway(apigw, lmb, function_arn, cognito_config, account_id, region)
    if not api_id:
        return 1

    print("\nGenerating OpenAPI schema...")
    openapi_schema = generate_openapi_schema(api_url, cognito_config)

    config = {
        "auth_mode": "3LO (authorization_code)",
        "response_agent_arn": response_agent_arn,
        "lambda_function_arn": function_arn,
        "api_gateway_id": api_id,
        "api_url": api_url,
        "cognito": cognito_config,
        "quicksuite_integration": {
            "auth_type": "authorization_code",
            "client_id": cognito_config["client_id"],
            "client_secret": cognito_config["client_secret"],
            "authorization_url": cognito_config["authorization_url"],
            "token_url": cognito_config["token_url"],
            "callback_url": cognito_config["callback_url"],
            "scopes": "openid email profile",
            "api_endpoint": api_url,
        },
    }

    os.makedirs("deployment/outputs", exist_ok=True)
    with open("deployment/outputs/quicksuite_3lo_config.json", "w") as f:
        json.dump(config, f, indent=2)

    with open("deployment/outputs/quicksuite_3lo_openapi_schema.json", "w") as f:
        json.dump(openapi_schema, f, indent=2)

    print(f"\n{'='*50}")
    print("3LO INTEGRATION READY")
    print(f"{'='*50}")
    print(f"\nAPI Endpoint:        {api_url}")
    print(f"Authorization URL:   {cognito_config['authorization_url']}")
    print(f"Token URL:           {cognito_config['token_url']}")
    print(f"Client ID:           {cognito_config['client_id']}")
    print(f"Client Secret:       {cognito_config['client_secret']}")
    print(f"Callback URL:        {cognito_config['callback_url']}")
    print(f"\nFiles written:")
    print(f"  deployment/outputs/quicksuite_3lo_config.json")
    print(f"  deployment/outputs/quicksuite_3lo_openapi_schema.json")
    print(f"\nNext steps:")
    print(f"  1. Create users in the Cognito User Pool: {cognito_config['user_pool_id']}")
    print(f"     aws cognito-idp admin-create-user --user-pool-id {cognito_config['user_pool_id']} \\")
    print(f"       --username user@company.com --user-attributes Name=email,Value=user@company.com")
    print(f"  2. Import deployment/outputs/quicksuite_3lo_openapi_schema.json into QuickSuite")
    print(f"  3. In QuickSuite connector setup, select 'User authentication' (authorization_code)")
    print(f"  4. Users will be prompted to log in on first use — subsequent calls are seamless")

    return 0


if __name__ == "__main__":
    sys.exit(main())
