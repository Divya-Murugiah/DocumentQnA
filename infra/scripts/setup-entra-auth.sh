#!/usr/bin/env sh
# Sets up the two Entra ID app registrations needed for sign-in and saves their
# ids in the azd environment. Run it once, after your first `azd provision` (it
# needs WEB_URL from that), then run `azd provision` again to switch sign-in on.
#
#   <name>-api  the backend, which exposes the "access_as_user" scope
#   <name>-web  the browser app (SPA) that people sign in to
#
# This has to be a script because Bicep can't create app registrations.
# You'll need azd, and to be signed in with `az login` as someone allowed to create app registrations.
set -eu

ENV_NAME=$(azd env get-value AZURE_ENV_NAME)
WEB_URL=$(azd env get-value WEB_URL)
TENANT_ID=$(az account show --query tenantId -o tsv)
GRAPH=https://graph.microsoft.com/v1.0

find_or_create_app() {
  existing=$(az ad app list --display-name "$1" --query "[0].appId" -o tsv)
  if [ -n "$existing" ]; then
    echo "$existing"
  else
    az ad app create --display-name "$1" --sign-in-audience AzureADMyOrg --query appId -o tsv
  fi
}

ensure_service_principal() {
  az ad sp show --id "$1" >/dev/null 2>&1 || az ad sp create --id "$1" >/dev/null
}

echo "Creating app registrations for $ENV_NAME..."
API_APP_ID=$(find_or_create_app "$ENV_NAME-api")
SPA_APP_ID=$(find_or_create_app "$ENV_NAME-web")

# If the API already has an access_as_user scope, reuse its id.
SCOPE_ID=$(az ad app show --id "$API_APP_ID" \
  --query "api.oauth2PermissionScopes[?value=='access_as_user'].id | [0]" -o tsv)
if [ -z "$SCOPE_ID" ]; then
  SCOPE_ID=$(uuidgen | tr '[:upper:]' '[:lower:]')
fi

# Set up the API: identifier URI, v2 tokens, the access_as_user scope, and
# pre-authorise the SPA so people don't get a consent prompt.
az rest --method PATCH --uri "$GRAPH/applications(appId='$API_APP_ID')" \
  --headers Content-Type=application/json --body "{
    \"identifierUris\": [\"api://$API_APP_ID\"],
    \"api\": {
      \"requestedAccessTokenVersion\": 2,
      \"oauth2PermissionScopes\": [{
        \"id\": \"$SCOPE_ID\", \"value\": \"access_as_user\", \"type\": \"User\", \"isEnabled\": true,
        \"adminConsentDisplayName\": \"Use Document QnA\",
        \"adminConsentDescription\": \"Ask questions about documents and keep chat history.\",
        \"userConsentDisplayName\": \"Use Document QnA\",
        \"userConsentDescription\": \"Ask questions about documents and keep your chat history.\"
      }]
    }
  }"
az rest --method PATCH --uri "$GRAPH/applications(appId='$API_APP_ID')" \
  --headers Content-Type=application/json --body "{
    \"api\": {\"preAuthorizedApplications\": [
      {\"appId\": \"$SPA_APP_ID\", \"delegatedPermissionIds\": [\"$SCOPE_ID\"]}
    ]}
  }"

# Set up the SPA: redirect URIs for the live site and for local dev, plus access to the API scope.
az rest --method PATCH --uri "$GRAPH/applications(appId='$SPA_APP_ID')" \
  --headers Content-Type=application/json --body "{
    \"spa\": {\"redirectUris\": [\"$WEB_URL\", \"http://localhost:5173\"]},
    \"requiredResourceAccess\": [{
      \"resourceAppId\": \"$API_APP_ID\",
      \"resourceAccess\": [{\"id\": \"$SCOPE_ID\", \"type\": \"Scope\"}]
    }]
  }"

ensure_service_principal "$API_APP_ID"
ensure_service_principal "$SPA_APP_ID"

azd env set AUTH_ENABLED true
azd env set AUTH_TENANT_ID "$TENANT_ID"
azd env set AUTH_API_CLIENT_ID "$API_APP_ID"
azd env set AUTH_SPA_CLIENT_ID "$SPA_APP_ID"

echo "Done. API app: $API_APP_ID, web app: $SPA_APP_ID"
echo "Now run: azd provision   (updates the App Service settings to require sign-in)"
