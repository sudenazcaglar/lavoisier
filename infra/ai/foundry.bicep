targetScope = 'resourceGroup'

@description('Region of the shared application resources.')
param location string = resourceGroup().location

@description('Application environment label.')
param environmentName string = 'development'

var suffix = uniqueString(resourceGroup().id)
var tags = {
  project: 'Lavoisier'
  environment: environmentName
}

resource foundry 'Microsoft.CognitiveServices/accounts@2025-06-01' = {
  name: 'ai-lav-${suffix}'
  location: location
  kind: 'AIServices'
  sku: {
    name: 'S0'
  }
  identity: {
    type: 'SystemAssigned'
  }
  tags: tags
  properties: {
    customSubDomainName: 'ai-lav-${suffix}'
    allowProjectManagement: true
    disableLocalAuth: true
    publicNetworkAccess: 'Enabled'
    dynamicThrottlingEnabled: false
  }
}

resource project 'Microsoft.CognitiveServices/accounts/projects@2025-06-01' = {
  parent: foundry
  name: 'lavoisier'
  location: location
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    displayName: 'Lavoisier'
    description: 'Product catalog extraction, enrichment, and showroom assistance.'
  }
}

// Keep application-facing deployment names stable when model versions change.
// Global Standard is metered per token, not reserved throughput.
resource generation 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: foundry
  name: 'catalog-generation'
  sku: {
    name: 'GlobalStandard'
    capacity: 10
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: 'gpt-4.1-mini'
      version: '2025-04-14'
    }
    versionUpgradeOption: 'NoAutoUpgrade'
  }
  dependsOn: [
    project
  ]
}

resource embedding 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: foundry
  name: 'catalog-embedding'
  sku: {
    name: 'GlobalStandard'
    capacity: 10
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: 'text-embedding-3-small'
      version: '1'
    }
    versionUpgradeOption: 'NoAutoUpgrade'
  }
  dependsOn: [
    generation
  ]
}

// These are public endpoint identifiers, not credentials. Data-plane roles
// are assigned separately by the resource owner.
output foundryAccountName string = foundry.name
output foundryProjectName string = project.name
output foundryProjectEndpoint string = 'https://${foundry.name}.services.ai.azure.com/api/projects/${project.name}'
output openAiEndpoint string = 'https://${foundry.name}.openai.azure.com/'
output generationDeploymentName string = generation.name
output embeddingDeploymentName string = embedding.name
