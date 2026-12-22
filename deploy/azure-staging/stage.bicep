// Resources of the cosmocai staging environment (see main.bicep).
//
//   client --443--> Standard public IP -> Standard L4 load balancer
//          -> NSG (443 from allowedSourceCidrs only) -> VM: Envoy (TLS)
//          -> New API -> PostgreSQL / Redis / mock (private Docker network)
targetScope = 'resourceGroup'

param location string
param tags object
param allowedSourceCidrs array
param sshPublicKey string
param appRepo string
param appRef string
param vmSize string
param dataDiskSizeGB int
param autoShutdownTime string
param autoShutdownTimeZone string
param appTimeZone string
param dnsLabel string
param adminUsername string

var prefix = 'cosmocai-stg'
var vmName = '${prefix}-vm'
var lbName = '${prefix}-lb'

resource nsg 'Microsoft.Network/networkSecurityGroups@2024-05-01' = {
  name: '${prefix}-nsg'
  location: location
  tags: tags
  properties: {
    // The default rules still allow the load balancer health probe and
    // deny all other inbound traffic, including SSH.
    securityRules: [
      {
        name: 'allow-https-from-allowed-sources'
        properties: {
          priority: 100
          direction: 'Inbound'
          access: 'Allow'
          protocol: 'Tcp'
          sourceAddressPrefixes: allowedSourceCidrs
          sourcePortRange: '*'
          destinationAddressPrefix: '*'
          destinationPortRange: '443'
        }
      }
    ]
  }
}

resource vnet 'Microsoft.Network/virtualNetworks@2024-05-01' = {
  name: '${prefix}-vnet'
  location: location
  tags: tags
  properties: {
    addressSpace: { addressPrefixes: ['10.60.0.0/24'] }
    subnets: [
      {
        name: 'app'
        properties: {
          addressPrefix: '10.60.0.0/26'
          networkSecurityGroup: { id: nsg.id }
          // Egress goes through the load balancer's outbound rule only.
          defaultOutboundAccess: false
        }
      }
    ]
  }
}

resource pip 'Microsoft.Network/publicIPAddresses@2024-05-01' = {
  name: '${prefix}-pip'
  location: location
  tags: tags
  sku: { name: 'Standard', tier: 'Regional' }
  properties: {
    publicIPAllocationMethod: 'Static'
    publicIPAddressVersion: 'IPv4'
    idleTimeoutInMinutes: 4
    dnsSettings: { domainNameLabel: dnsLabel }
  }
}

resource lb 'Microsoft.Network/loadBalancers@2024-05-01' = {
  name: lbName
  location: location
  tags: tags
  sku: { name: 'Standard', tier: 'Regional' }
  properties: {
    frontendIPConfigurations: [
      { name: 'fe', properties: { publicIPAddress: { id: pip.id } } }
    ]
    backendAddressPools: [ { name: 'be' } ]
    probes: [
      {
        name: 'https-tcp'
        properties: { protocol: 'Tcp', port: 443, intervalInSeconds: 5, probeThreshold: 2 }
      }
    ]
    loadBalancingRules: [
      {
        name: 'https'
        properties: {
          frontendIPConfiguration: { id: resourceId('Microsoft.Network/loadBalancers/frontendIPConfigurations', lbName, 'fe') }
          backendAddressPool: { id: resourceId('Microsoft.Network/loadBalancers/backendAddressPools', lbName, 'be') }
          probe: { id: resourceId('Microsoft.Network/loadBalancers/probes', lbName, 'https-tcp') }
          protocol: 'Tcp'
          frontendPort: 443
          backendPort: 443
          // Long SSE streams: the LB drops a flow only after 30 idle minutes.
          idleTimeoutInMinutes: 30
          enableTcpReset: true
          enableFloatingIP: false
          disableOutboundSnat: true
        }
      }
    ]
    outboundRules: [
      {
        name: 'egress'
        properties: {
          frontendIPConfigurations: [
            { id: resourceId('Microsoft.Network/loadBalancers/frontendIPConfigurations', lbName, 'fe') }
          ]
          backendAddressPool: { id: resourceId('Microsoft.Network/loadBalancers/backendAddressPools', lbName, 'be') }
          protocol: 'All'
          enableTcpReset: true
          idleTimeoutInMinutes: 4
          allocatedOutboundPorts: 1024
        }
      }
    ]
  }
}

resource nic 'Microsoft.Network/networkInterfaces@2024-05-01' = {
  name: '${prefix}-nic'
  location: location
  tags: tags
  properties: {
    ipConfigurations: [
      {
        name: 'ipconfig1'
        properties: {
          subnet: { id: vnet.properties.subnets[0].id }
          privateIPAllocationMethod: 'Dynamic'
          loadBalancerBackendAddressPools: [ { id: lb.properties.backendAddressPools[0].id } ]
        }
      }
    ]
  }
}

// Separate resource so the database, secrets and certificate survive a VM
// re-creation; deleted with the resource group.
resource dataDisk 'Microsoft.Compute/disks@2024-03-02' = {
  name: '${prefix}-data'
  location: location
  tags: tags
  sku: { name: 'StandardSSD_LRS' }
  properties: {
    creationData: { createOption: 'Empty' }
    diskSizeGB: dataDiskSizeGB
  }
}

var cloudInit = replace(replace(replace(replace(replace(loadTextContent('cloud-init.yaml'),
  '__FQDN__', pip.properties.dnsSettings.fqdn),
  '__PUBLIC_IP__', pip.properties.ipAddress),
  '__REPO__', appRepo),
  '__REF__', appRef),
  '__TZ__', appTimeZone)

resource vm 'Microsoft.Compute/virtualMachines@2024-07-01' = {
  name: vmName
  location: location
  tags: tags
  properties: {
    hardwareProfile: { vmSize: vmSize }
    securityProfile: {
      securityType: 'TrustedLaunch'
      uefiSettings: { secureBootEnabled: true, vTpmEnabled: true }
    }
    storageProfile: {
      imageReference: {
        publisher: 'Canonical'
        offer: 'ubuntu-24_04-lts'
        sku: 'server'
        version: 'latest'
      }
      osDisk: {
        name: '${prefix}-osdisk'
        createOption: 'FromImage'
        diskSizeGB: 64
        managedDisk: { storageAccountType: 'StandardSSD_LRS' }
        deleteOption: 'Delete'
      }
      dataDisks: [
        {
          lun: 0
          createOption: 'Attach'
          managedDisk: { id: dataDisk.id }
          deleteOption: 'Detach'
        }
      ]
    }
    osProfile: {
      computerName: vmName
      adminUsername: adminUsername
      customData: base64(cloudInit)
      linuxConfiguration: {
        disablePasswordAuthentication: true
        provisionVMAgent: true
        ssh: {
          publicKeys: [
            { path: '/home/${adminUsername}/.ssh/authorized_keys', keyData: sshPublicKey }
          ]
        }
      }
    }
    networkProfile: {
      networkInterfaces: [ { id: nic.id } ]
    }
    diagnosticsProfile: {
      bootDiagnostics: { enabled: true }
    }
  }
}

resource autoShutdown 'Microsoft.DevTestLab/schedules@2018-09-15' = {
  name: 'shutdown-computevm-${vmName}'
  location: location
  tags: tags
  properties: {
    status: 'Enabled'
    taskType: 'ComputeVmShutdownTask'
    dailyRecurrence: { time: autoShutdownTime }
    timeZoneId: autoShutdownTimeZone
    targetResourceId: vm.id
    notificationSettings: { status: 'Disabled' }
  }
}

output fqdn string = pip.properties.dnsSettings.fqdn
output publicIp string = pip.properties.ipAddress
output vmName string = vm.name
output dataDiskName string = dataDisk.name
