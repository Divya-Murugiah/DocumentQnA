// Every resource Document QnA needs. All data access goes through the app's
// user-assigned managed identity. Keys and local auth are switched off everywhere,
// and the only thing the app gets in its settings is resource NAMES.

param environmentName string
param location string
param staticWebAppLocation string
param tags object
param principalId string

param chatModelName string
param chatModelVersion string
param chatDeploymentCapacity int
param embeddingModelName string
param embeddingModelVersion string
param embeddingDeploymentCapacity int
param embeddingDimensions int

param searchSku string
param semanticRankerPlan string
param appServiceSku string
param extractor string

param authEnabled bool
param authTenantId string
param authApiClientId string
param authSpaClientId string
param additionalCorsOrigins string

// A unique lowercase suffix, so names that have to be globally unique (storage, search, cosmos...) don't collide.
var token = toLower(uniqueString(subscription().id, resourceGroup().id, environmentName))

// Names for the sub-resources. Change them here, or in the app settings once it's deployed.
var documentsContainerName = 'documents'
var imagesContainerName = 'document-images'
var queueName = 'indexing-jobs'
var searchIndexName = 'document-chunks'
var cosmosDatabaseName = 'documentqna'
var conversationsContainerName = 'conversations'
var cosmosDocumentsContainerName = 'documents'
var jobsContainerName = 'jobs'
var chatDeploymentName = 'chat'
var embeddingDeploymentName = 'embedding'

// Ids of the built-in roles we use (full list: https://learn.microsoft.com/azure/role-based-access-control/built-in-roles)
var roles = {
  storageBlobDataContributor: 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
  storageQueueDataContributor: '974c5e8b-45b9-4653-ba55-5f855dd0fb88'
  searchIndexDataContributor: '8ebe5a00-799e-43f5-93ac-243d3dce84a7'
  searchServiceContributor: '7ca78c08-252a-4471-8644-bb5ff32d4ba0'
  cognitiveServicesOpenAIUser: '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd'
  cognitiveServicesUser: 'a97b65f3-24c7-4388-baec-2e87135dc908'
  monitoringMetricsPublisher: '3913510d-42f4-4e42-8a64-420c390055eb'
}
// Cosmos DB does its own data RBAC, so this is "Cosmos DB Built-in Data Contributor".
var cosmosDataContributor = '00000000-0000-0000-0000-000000000002'

// --- identity ---
resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${environmentName}'
  location: location
  tags: tags
}

// Who gets access to the data: the app's identity, and whoever is running azd (so
// PLATFORM=azure works on your machine too). The keys are fixed so the role
// assignment names can be worked out before the identity exists.
var principalKeys = empty(principalId) ? ['app'] : ['app', 'developer']

// --- monitoring ---
resource logs 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: 'log-${environmentName}'
  location: location
  tags: tags
  properties: {
    sku: { name: 'PerGB2018' }
    retentionInDays: 30
  }
}

resource appInsights 'Microsoft.Insights/components@2020-02-02' = {
  name: 'appi-${environmentName}'
  location: location
  tags: tags
  kind: 'web'
  properties: {
    Application_Type: 'web'
    WorkspaceResourceId: logs.id
    DisableLocalAuth: true // telemetry has to go in through the managed identity
  }
}

// --- storage ---
resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: 'st${token}'
  location: location
  tags: tags
  kind: 'StorageV2'
  sku: { name: 'Standard_LRS' }
  properties: {
    allowSharedKeyAccess: false // Entra ID sign-in only, no keys
    allowBlobPublicAccess: false
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
    defaultToOAuthAuthentication: true
  }
}

resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {
  parent: storage
  name: 'default'
  properties: {
    deleteRetentionPolicy: { enabled: true, days: 7 }
  }
}

resource documentsContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobService
  name: documentsContainerName
}

resource imagesContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobService
  name: imagesContainerName
}

resource queueService 'Microsoft.Storage/storageAccounts/queueServices@2023-05-01' = {
  parent: storage
  name: 'default'
}

resource queue 'Microsoft.Storage/storageAccounts/queueServices/queues@2023-05-01' = {
  parent: queueService
  name: queueName
}

// --- AI Search ---
resource search 'Microsoft.Search/searchServices@2023-11-01' = {
  name: 'srch-${token}'
  location: location
  tags: tags
  sku: { name: searchSku }
  properties: {
    replicaCount: 1
    partitionCount: 1
    disableLocalAuth: true // RBAC only - no admin or query keys
    semanticSearch: semanticRankerPlan
  }
}

// --- Cosmos DB ---
resource cosmos 'Microsoft.DocumentDB/databaseAccounts@2024-11-15' = {
  name: 'cosmos-${token}'
  location: location
  tags: tags
  kind: 'GlobalDocumentDB'
  properties: {
    databaseAccountOfferType: 'Standard'
    locations: [{ locationName: location, failoverPriority: 0 }]
    consistencyPolicy: { defaultConsistencyLevel: 'Session' }
    capabilities: [{ name: 'EnableServerless' }]
    disableLocalAuth: true // Entra ID sign-in only, no keys
    minimalTlsVersion: 'Tls12'
  }
}

resource cosmosDatabase 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases@2024-11-15' = {
  parent: cosmos
  name: cosmosDatabaseName
  properties: { resource: { id: cosmosDatabaseName } }
}

resource conversationsContainer 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2024-11-15' = {
  parent: cosmosDatabase
  name: conversationsContainerName
  properties: {
    resource: {
      id: conversationsContainerName
      partitionKey: { paths: ['/userId'], kind: 'Hash' } // each user gets their own partition
    }
  }
}

resource cosmosDocumentsContainer 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2024-11-15' = {
  parent: cosmosDatabase
  name: cosmosDocumentsContainerName
  properties: {
    resource: {
      id: cosmosDocumentsContainerName
      partitionKey: { paths: ['/id'], kind: 'Hash' }
    }
  }
}

resource jobsContainer 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2024-11-15' = {
  parent: cosmosDatabase
  name: jobsContainerName
  properties: {
    resource: {
      id: jobsContainerName
      partitionKey: { paths: ['/id'], kind: 'Hash' }
      defaultTtl: 604800 // keep indexing job status around for 7 days
    }
  }
}

// --- Foundry (AI Services) ---
// A single AI Services account holds both the model deployments and Document Intelligence.
resource aiServices 'Microsoft.CognitiveServices/accounts@2024-10-01' = {
  name: 'ai-${token}'
  location: location
  tags: tags
  kind: 'AIServices'
  sku: { name: 'S0' }
  properties: {
    customSubDomainName: 'ai-${token}' // Entra ID auth needs this, and the endpoints are built from the name
    disableLocalAuth: true // no API keys
    publicNetworkAccess: 'Enabled'
  }
}

resource chatDeployment 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {
  parent: aiServices
  name: chatDeploymentName
  sku: { name: 'GlobalStandard', capacity: chatDeploymentCapacity }
  properties: {
    model: { format: 'OpenAI', name: chatModelName, version: chatModelVersion }
  }
}

resource embeddingDeployment 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {
  parent: aiServices
  name: embeddingDeploymentName
  sku: { name: 'GlobalStandard', capacity: embeddingDeploymentCapacity }
  properties: {
    model: { format: 'OpenAI', name: embeddingModelName, version: embeddingModelVersion }
  }
  dependsOn: [chatDeployment] // deployments on the same account have to be created one at a time
}

// --- frontend ---
resource web 'Microsoft.Web/staticSites@2024-04-01' = {
  name: 'swa-${environmentName}'
  location: staticWebAppLocation
  tags: union(tags, { 'azd-service-name': 'web' })
  sku: { name: 'Free', tier: 'Free' }
  properties: {}
}

// --- backend ---
resource plan 'Microsoft.Web/serverfarms@2024-04-01' = {
  name: 'plan-${environmentName}'
  location: location
  tags: tags
  kind: 'linux'
  sku: { name: appServiceSku }
  properties: { reserved: true }
}

var webOrigin = 'https://${web.properties.defaultHostname}'
var corsOrigins = empty(additionalCorsOrigins) ? webOrigin : '${webOrigin},${additionalCorsOrigins}'

resource api 'Microsoft.Web/sites@2024-04-01' = {
  name: 'app-${environmentName}-${take(token, 6)}'
  location: location
  tags: union(tags, { 'azd-service-name': 'api' })
  kind: 'app,linux'
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${identity.id}': {} }
  }
  properties: {
    serverFarmId: plan.id
    httpsOnly: true
    siteConfig: {
      linuxFxVersion: 'PYTHON|3.12'
      // Two workers, and each one runs its own indexing thread off the shared queue.
      appCommandLine: 'gunicorn -w 2 -k uvicorn.workers.UvicornWorker --timeout 600 -b 0.0.0.0:8000 main:app'
      alwaysOn: true // otherwise the indexing worker would go to sleep
      healthCheckPath: '/healthz'
      ftpsState: 'Disabled'
      minTlsVersion: '1.2'
      http20Enabled: true
      appSettings: [
        { name: 'SCM_DO_BUILD_DURING_DEPLOYMENT', value: 'true' }
        { name: 'WEBSITES_PORT', value: '8000' }
        { name: 'PLATFORM', value: 'azure' }
        { name: 'APP_ENV', value: 'azure' }
        { name: 'FRONTEND_ORIGIN', value: corsOrigins }
        // The managed identity that DefaultAzureCredential picks up in the code.
        { name: 'AZURE_CLIENT_ID', value: identity.properties.clientId }
        // Just the resource names - the code works out the endpoints.
        { name: 'AZURE_STORAGE_ACCOUNT_NAME', value: storage.name }
        { name: 'AZURE_STORAGE_DOCUMENTS_CONTAINER', value: documentsContainer.name }
        { name: 'AZURE_STORAGE_IMAGES_CONTAINER', value: imagesContainer.name }
        { name: 'AZURE_STORAGE_QUEUE_NAME', value: queue.name }
        { name: 'AZURE_SEARCH_SERVICE_NAME', value: search.name }
        { name: 'AZURE_SEARCH_INDEX_NAME', value: searchIndexName }
        { name: 'AZURE_COSMOS_ACCOUNT_NAME', value: cosmos.name }
        { name: 'AZURE_COSMOS_DATABASE_NAME', value: cosmosDatabase.name }
        { name: 'AZURE_COSMOS_CONVERSATIONS_CONTAINER', value: conversationsContainer.name }
        { name: 'AZURE_COSMOS_DOCUMENTS_CONTAINER', value: cosmosDocumentsContainer.name }
        { name: 'AZURE_COSMOS_JOBS_CONTAINER', value: jobsContainer.name }
        { name: 'AZURE_AI_SERVICES_NAME', value: aiServices.name }
        { name: 'AZURE_EXTRACTOR', value: extractor }
        { name: 'AZURE_DOCUMENT_INTELLIGENCE_NAME', value: aiServices.name }
        { name: 'AZURE_CHAT_DEPLOYMENT', value: chatDeployment.name }
        { name: 'AZURE_EMBEDDING_DEPLOYMENT', value: embeddingDeployment.name }
        { name: 'AZURE_EMBEDDING_DIMENSIONS', value: string(embeddingDimensions) }
        // Where telemetry goes. This isn't a secret - local auth is off, so the identity still has to sign in.
        { name: 'APPLICATIONINSIGHTS_CONNECTION_STRING', value: appInsights.properties.ConnectionString }
        { name: 'AUTH_ENABLED', value: string(authEnabled) }
        { name: 'AUTH_TENANT_ID', value: authTenantId }
        { name: 'AUTH_API_CLIENT_ID', value: authApiClientId }
        { name: 'AUTH_SPA_CLIENT_ID', value: authSpaClientId }
      ]
    }
  }
}

// --- role assignments ---
resource blobRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for key in principalKeys: {
  name: guid(storage.id, key == 'app' ? identity.id : principalId, roles.storageBlobDataContributor)
  scope: storage
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.storageBlobDataContributor)
    principalId: key == 'app' ? identity.properties.principalId : principalId
    principalType: key == 'app' ? 'ServicePrincipal' : 'User'
  }
}]

resource queueRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for key in principalKeys: {
  name: guid(storage.id, key == 'app' ? identity.id : principalId, roles.storageQueueDataContributor)
  scope: storage
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.storageQueueDataContributor)
    principalId: key == 'app' ? identity.properties.principalId : principalId
    principalType: key == 'app' ? 'ServicePrincipal' : 'User'
  }
}]

resource searchDataRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for key in principalKeys: {
  name: guid(search.id, key == 'app' ? identity.id : principalId, roles.searchIndexDataContributor)
  scope: search
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.searchIndexDataContributor)
    principalId: key == 'app' ? identity.properties.principalId : principalId
    principalType: key == 'app' ? 'ServicePrincipal' : 'User'
  }
}]

// So the app can create or update the index schema when it starts.
resource searchServiceRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for key in principalKeys: {
  name: guid(search.id, key == 'app' ? identity.id : principalId, roles.searchServiceContributor)
  scope: search
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.searchServiceContributor)
    principalId: key == 'app' ? identity.properties.principalId : principalId
    principalType: key == 'app' ? 'ServicePrincipal' : 'User'
  }
}]

resource openAIRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for key in principalKeys: {
  name: guid(aiServices.id, key == 'app' ? identity.id : principalId, roles.cognitiveServicesOpenAIUser)
  scope: aiServices
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.cognitiveServicesOpenAIUser)
    principalId: key == 'app' ? identity.properties.principalId : principalId
    principalType: key == 'app' ? 'ServicePrincipal' : 'User'
  }
}]

// Document Intelligence, which lives on the same account.
resource cognitiveRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for key in principalKeys: {
  name: guid(aiServices.id, key == 'app' ? identity.id : principalId, roles.cognitiveServicesUser)
  scope: aiServices
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.cognitiveServicesUser)
    principalId: key == 'app' ? identity.properties.principalId : principalId
    principalType: key == 'app' ? 'ServicePrincipal' : 'User'
  }
}]

resource telemetryRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(appInsights.id, identity.id, roles.monitoringMetricsPublisher)
  scope: appInsights
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.monitoringMetricsPublisher)
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

resource cosmosRoles 'Microsoft.DocumentDB/databaseAccounts/sqlRoleAssignments@2024-11-15' = [for key in principalKeys: {
  parent: cosmos
  name: guid(cosmos.id, key == 'app' ? identity.id : principalId, cosmosDataContributor)
  properties: {
    roleDefinitionId: '${cosmos.id}/sqlRoleDefinitions/${cosmosDataContributor}'
    principalId: key == 'app' ? identity.properties.principalId : principalId
    scope: cosmos.id
  }
}]

// --- outputs ---
output storageAccountName string = storage.name
output documentsContainer string = documentsContainer.name
output imagesContainer string = imagesContainer.name
output queueName string = queue.name
output searchServiceName string = search.name
output searchIndexName string = searchIndexName
output cosmosAccountName string = cosmos.name
output cosmosDatabaseName string = cosmosDatabase.name
output conversationsContainer string = conversationsContainer.name
output cosmosDocumentsContainer string = cosmosDocumentsContainer.name
output jobsContainer string = jobsContainer.name
output aiServicesName string = aiServices.name
output chatDeployment string = chatDeployment.name
output embeddingDeployment string = embeddingDeployment.name
output apiUrl string = 'https://${api.properties.defaultHostName}'
output webUrl string = webOrigin
