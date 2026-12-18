locals {
  # db_ssdv2_active picks the server the app uses; turning it off rolls back without removing the SSD v2 server.
  db_server_id   = var.db_ssdv2_active ? azurerm_postgresql_flexible_server.ssdv2[0].id : azurerm_postgresql_flexible_server.this.id
  db_server_fqdn = var.db_ssdv2_active ? azurerm_postgresql_flexible_server.ssdv2[0].fqdn : azurerm_postgresql_flexible_server.this.fqdn
  db_name        = var.db_ssdv2_active ? azurerm_postgresql_flexible_server_database.ssdv2[0].name : azurerm_postgresql_flexible_server_database.this.name
}

# The server the app isn't using stays read-only, so nothing can write to both.
resource "azurerm_postgresql_flexible_server_configuration" "read_only" {
  name      = "default_transaction_read_only"
  server_id = azurerm_postgresql_flexible_server.this.id
  value     = var.db_maintenance || var.db_ssdv2_active ? "on" : "off"
}

resource "azurerm_postgresql_flexible_server_configuration" "ssdv2_read_only" {
  count     = local.env.db_ssdv2_enabled ? 1 : 0
  name      = "default_transaction_read_only"
  server_id = azurerm_postgresql_flexible_server.ssdv2[0].id
  value     = var.db_maintenance || !var.db_ssdv2_active ? "on" : "off"
}

resource "azurerm_postgresql_flexible_server" "ssdv2" {
  count = local.env.db_ssdv2_enabled ? 1 : 0

  name                          = "${local.name}-psqlflexibleserver-v2"
  resource_group_name           = azurerm_resource_group.this.name
  location                      = azurerm_resource_group.this.location
  version                       = "18"
  delegated_subnet_id           = azurerm_subnet.db.id
  private_dns_zone_id           = azurerm_private_dns_zone.db.id
  public_network_access_enabled = false
  administrator_login           = var.admin_login
  administrator_password        = var.admin_password
  zone                          = "1"
  backup_retention_days         = local.env.db_backup_days

  # Azure can refuse to enable high availability until a restored disk has finished filling, so this is separate from db_ha_enabled.
  dynamic "high_availability" {
    for_each = local.env.db_ssdv2_ha_enabled ? [1] : []
    content {
      mode = "ZoneRedundant"
    }
  }

  storage_mb         = local.env.db_storage_mb
  storage_type       = "PremiumV2_LRS"
  storage_iops       = local.env.db_ssdv2_iops
  storage_throughput = local.env.db_ssdv2_throughput

  sku_name = local.env.db_sku_name

  authentication {
    password_auth_enabled         = true # required for init container, see https://covidence.atlassian.net/wiki/spaces/Platforms/pages/624033793/DESTINY+DB+Authentication
    active_directory_auth_enabled = true
    tenant_id                     = var.azure_tenant_id
  }

  depends_on = [azurerm_private_dns_zone_virtual_network_link.db]
  tags       = local.minimum_resource_tags

  # avoid migrating back to the primary availability zone after failover
  lifecycle {
    ignore_changes = [
      zone,
      high_availability[0].standby_availability_zone
    ]
  }
}

resource "azurerm_postgresql_flexible_server_database" "ssdv2" {
  count = local.env.db_ssdv2_enabled ? 1 : 0

  name      = "${local.name}-db"
  server_id = azurerm_postgresql_flexible_server.ssdv2[0].id
  collation = "en_US.utf8"
  charset   = "UTF8"

  # Avoid accidental database deletion
  lifecycle {
    prevent_destroy = true
  }
}

resource "azurerm_postgresql_flexible_server_active_directory_administrator" "ssdv2" {
  count = local.env.db_ssdv2_enabled ? 1 : 0

  server_name         = azurerm_postgresql_flexible_server.ssdv2[0].name
  resource_group_name = azurerm_resource_group.this.name
  tenant_id           = var.azure_tenant_id
  object_id           = var.db_admin_group_id
  principal_name      = data.azuread_group.db_admin_group.display_name
  principal_type      = "Group"
}

resource "azurerm_postgresql_flexible_server_configuration" "ssdv2_logging" {
  for_each  = local.env.db_ssdv2_enabled ? local.postgresql_configurations : {}
  name      = each.key
  server_id = azurerm_postgresql_flexible_server.ssdv2[0].id
  value     = each.value
}
