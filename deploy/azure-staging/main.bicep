// cosmocai staging: one disposable resource group for personal dev/test.
// Deploy only through stage.sh, which validates inputs and asks for
// confirmation. Nothing outside the resource group is created or changed.
targetScope = 'subscription'

@description('Azure region, e.g. eastus2.')
param location string

@description('Dedicated resource group for this environment; deleted as a whole by stage.sh destroy.')
param resourceGroupName string = 'rg-cosmocai-staging'

@description('Source IPv4 ranges allowed to reach HTTPS (443). Nothing else is reachable from the internet.')
@minLength(1)
param allowedSourceCidrs array

@description('SSH public key for the VM admin user. No SSH port is opened; operations use az vm run-command.')
param sshPublicKey string

@description('Public git repository and commit the VM builds New API and its configuration from.')
param appRepo string = 'https://github.com/kaibocai/new-api.git'
param appRef string

@description('VM admin user (SSH key only; no SSH port is opened).')
param adminUsername string = 'ccadmin'

param vmSize string = 'Standard_B2ms'
param dataDiskSizeGB int = 32

@description('Daily automatic shutdown (deallocation) time, HHmm, in autoShutdownTimeZone.')
param autoShutdownTime string = '2200'
param autoShutdownTimeZone string = 'Central Standard Time'

@description('Time zone for New API logs inside the containers.')
param appTimeZone string = 'America/Chicago'

var tags = {
  project: 'cosmocai'
  environment: 'staging'
  purpose: 'personal-dev-test'
  managedBy: 'deploy/azure-staging'
  'cosmocai-stage': 'true'
}

resource rg 'Microsoft.Resources/resourceGroups@2024-03-01' = {
  name: resourceGroupName
  location: location
  tags: tags
}

module stage 'stage.bicep' = {
  scope: rg
  name: 'cosmocai-staging-resources'
  params: {
    location: location
    tags: tags
    allowedSourceCidrs: allowedSourceCidrs
    sshPublicKey: sshPublicKey
    appRepo: appRepo
    appRef: appRef
    adminUsername: adminUsername
    vmSize: vmSize
    dataDiskSizeGB: dataDiskSizeGB
    autoShutdownTime: autoShutdownTime
    autoShutdownTimeZone: autoShutdownTimeZone
    appTimeZone: appTimeZone
    dnsLabel: 'cosmocai-stg-${uniqueString(subscription().id, resourceGroupName)}'
  }
}

output resourceGroup string = rg.name
output fqdn string = stage.outputs.fqdn
output publicIp string = stage.outputs.publicIp
output vmName string = stage.outputs.vmName
output dataDiskName string = stage.outputs.dataDiskName
