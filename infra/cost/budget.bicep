targetScope = 'resourceGroup'

@description('Monthly budget amount in the subscription billing currency.')
@minValue(1)
param monthlyAmount int

@description('Email used only for Azure budget alerts.')
@secure()
param alertEmail string

@description('First day of the budget start month in UTC.')
param startDate string

var notificationDefaults = {
  enabled: true
  operator: 'GreaterThanOrEqualTo'
  contactEmails: [
    alertEmail
  ]
  contactGroups: []
  contactRoles: []
}

resource monthlyBudget 'Microsoft.Consumption/budgets@2023-11-01' = {
  name: 'lavoisier-monthly'
  properties: {
    amount: monthlyAmount
    category: 'Cost'
    timeGrain: 'Monthly'
    timePeriod: {
      startDate: startDate
    }
    notifications: {
      actual50: union(notificationDefaults, {
        threshold: 50
        thresholdType: 'Actual'
      })
      actual80: union(notificationDefaults, {
        threshold: 80
        thresholdType: 'Actual'
      })
      actual100: union(notificationDefaults, {
        threshold: 100
        thresholdType: 'Actual'
      })
      forecast100: union(notificationDefaults, {
        threshold: 100
        thresholdType: 'Forecasted'
      })
    }
  }
}
