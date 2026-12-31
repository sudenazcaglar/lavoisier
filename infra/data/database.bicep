targetScope = 'resourceGroup'

@description('Azure region for the shared application database.')
param location string = resourceGroup().location

@description('Application environment label.')
param environmentName string = 'development'

@description('Microsoft Entra object ID of the resource owner, not the deployment identity.')
@secure()
param sqlAdminObjectId string

@description('Microsoft Entra login of the resource owner.')
@secure()
param sqlAdminLogin string

var suffix = uniqueString(resourceGroup().id)
var tags = {
  project: 'Lavoisier'
  environment: environmentName
}

resource server 'Microsoft.Sql/servers@2023-08-01' = {
  name: 'sql-lav-${suffix}'
  location: location
  tags: tags
  properties: {
    version: '12.0'
    minimalTlsVersion: '1.2'
    // No SQL passwords or open firewall rules. Enable narrowly scoped network
    // access separately when the administrator and runtime are ready.
    publicNetworkAccess: 'Disabled'
    administrators: {
      administratorType: 'ActiveDirectory'
      azureADOnlyAuthentication: true
      login: sqlAdminLogin
      principalType: 'User'
      sid: sqlAdminObjectId
      tenantId: tenant().tenantId
    }
  }
}

resource database 'Microsoft.Sql/servers/databases@2023-08-01' = {
  parent: server
  name: 'lavoisier'
  location: location
  tags: tags
  sku: {
    name: 'GP_S_Gen5'
    tier: 'GeneralPurpose'
    family: 'Gen5'
    capacity: 2
  }
  properties: {
    createMode: 'Default'
    maxSizeBytes: 34359738368
    requestedBackupStorageRedundancy: 'Local'
    useFreeLimit: true
    // Never fall through to paid serverless overage.
    freeLimitExhaustionBehavior: 'AutoPause'
  }
}

output sqlServerName string = server.name
output sqlServerFqdn string = server.properties.fullyQualifiedDomainName
output databaseName string = database.name
output sqlServerResourceId string = server.id
output databaseResourceId string = database.id
