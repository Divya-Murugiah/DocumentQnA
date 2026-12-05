// Document QnA on Azure. Run `azd up` to deploy it (more in infra/README.md).
// This creates the resource group and then everything in resources.bicep.
targetScope = 'subscription'

@minLength(1)
@maxLength(40)
@description('azd environment name, e.g. "docqna-dev". Used to name resources.')
param environmentName string

@minLength(1)
@description('Region for all resources except the Static Web App.')
param location string

@description('Static Web Apps is only offered in some regions.')
@allowed(['westus2', 'centralus', 'eastus2', 'westeurope', 'eastasia'])
param staticWebAppLocation string = 'eastus2'

@description('Your user object id (azd fills it in). Gets the same data roles as the app so you can run PLATFORM=azure locally. Leave empty to skip.')
param principalId string = ''

// --- Models (check which models and versions your region has before deploying) ---
param chatModelName string = 'gpt-4.1'
param chatModelVersion string = '2025-04-14'
param chatDeploymentCapacity int = 50
param embeddingModelName string = 'text-embedding-3-large'
param embeddingModelVersion string = '1'
param embeddingDeploymentCapacity int = 50
param embeddingDimensions int = 1536

@description('AI Search tier. Basic or higher is needed for the semantic ranker.')
@allowed(['basic', 'standard', 'standard2', 'standard3'])
param searchSku string = 'basic'

@description('"free" gives 1,000 semantic ranker queries a month; use "standard" in production.')
@allowed(['free', 'standard'])
param semanticRankerPlan string = 'free'

param appServiceSku string = 'P0v3'

@description('"local" extracts text with PyMuPDF / python-docx at no extra cost; "document_intelligence" uses the Layout model (billed per page).')
@allowed(['local', 'document_intelligence'])
param extractor string = 'local'

// --- Entra ID sign-in (run infra/scripts/setup-entra-auth.sh first, then azd provision) ---
param authEnabled bool = false
param authTenantId string = ''
param authApiClientId string = ''
param authSpaClientId string = ''

@description('Extra allowed browser origins for the API, comma separated (e.g. http://localhost:5173).')
param additionalCorsOrigins string = ''

var tags = { 'azd-env-name': environmentName }

resource rg 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: 'rg-${environmentName}'
  location: location
  tags: tags
}

module resources 'resources.bicep' = {
  name: 'document-qna'
  scope: rg
  params: {
    environmentName: environmentName
    location: location
    staticWebAppLocation: staticWebAppLocation
    tags: tags
    principalId: principalId
    chatModelName: chatModelName
    chatModelVersion: chatModelVersion
    chatDeploymentCapacity: chatDeploymentCapacity
    embeddingModelName: embeddingModelName
    embeddingModelVersion: embeddingModelVersion
    embeddingDeploymentCapacity: embeddingDeploymentCapacity
    embeddingDimensions: embeddingDimensions
    searchSku: searchSku
    semanticRankerPlan: semanticRankerPlan
    appServiceSku: appServiceSku
    extractor: extractor
    authEnabled: authEnabled
    authTenantId: authTenantId
    authApiClientId: authApiClientId
    authSpaClientId: authSpaClientId
    additionalCorsOrigins: additionalCorsOrigins
  }
}

// azd saves these in .azure/<env>/.env. They use the same names the app reads, so
// you can run `azd env get-values` to get everything you need for PLATFORM=azure locally.
output AZURE_RESOURCE_GROUP string = rg.name
output AZURE_LOCATION string = location
output AZURE_STORAGE_ACCOUNT_NAME string = resources.outputs.storageAccountName
output AZURE_STORAGE_DOCUMENTS_CONTAINER string = resources.outputs.documentsContainer
output AZURE_STORAGE_IMAGES_CONTAINER string = resources.outputs.imagesContainer
output AZURE_STORAGE_QUEUE_NAME string = resources.outputs.queueName
output AZURE_SEARCH_SERVICE_NAME string = resources.outputs.searchServiceName
output AZURE_SEARCH_INDEX_NAME string = resources.outputs.searchIndexName
output AZURE_COSMOS_ACCOUNT_NAME string = resources.outputs.cosmosAccountName
output AZURE_COSMOS_DATABASE_NAME string = resources.outputs.cosmosDatabaseName
output AZURE_COSMOS_CONVERSATIONS_CONTAINER string = resources.outputs.conversationsContainer
output AZURE_COSMOS_DOCUMENTS_CONTAINER string = resources.outputs.cosmosDocumentsContainer
output AZURE_COSMOS_JOBS_CONTAINER string = resources.outputs.jobsContainer
output AZURE_AI_SERVICES_NAME string = resources.outputs.aiServicesName
output AZURE_DOCUMENT_INTELLIGENCE_NAME string = resources.outputs.aiServicesName
output AZURE_CHAT_DEPLOYMENT string = resources.outputs.chatDeployment
output AZURE_EMBEDDING_DEPLOYMENT string = resources.outputs.embeddingDeployment
output AZURE_EMBEDDING_DIMENSIONS int = embeddingDimensions
output API_BASE_URL string = resources.outputs.apiUrl
output WEB_URL string = resources.outputs.webUrl
