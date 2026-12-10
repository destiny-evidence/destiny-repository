locals {
  db_ssdv2_import_server_id = "${data.azurerm_subscription.current.id}/resourceGroups/${azurerm_resource_group.this.name}/providers/Microsoft.DBforPostgreSQL/flexibleServers/${local.name}-psqlflexibleserver-v2"
  db_ssdv2_import           = local.env.db_ssdv2_enabled ? toset(["ssdv2"]) : toset([])
}

import {
  for_each = local.db_ssdv2_import
  to       = azurerm_postgresql_flexible_server.ssdv2[0]
  id       = local.db_ssdv2_import_server_id
}

import {
  for_each = local.db_ssdv2_import
  to       = azurerm_postgresql_flexible_server_database.ssdv2[0]
  id       = "${local.db_ssdv2_import_server_id}/databases/${local.name}-db"
}

import {
  for_each = local.db_ssdv2_import
  to       = azurerm_postgresql_flexible_server_active_directory_administrator.ssdv2[0]
  id       = "${local.db_ssdv2_import_server_id}/administrators/${var.db_admin_group_id}"
}

import {
  for_each = local.db_ssdv2_import
  to       = azurerm_postgresql_flexible_server_configuration.ssdv2_read_only[0]
  id       = "${local.db_ssdv2_import_server_id}/configurations/default_transaction_read_only"
}

import {
  for_each = local.env.db_ssdv2_enabled ? local.postgresql_configurations : {}
  to       = azurerm_postgresql_flexible_server_configuration.ssdv2_logging[each.key]
  id       = "${local.db_ssdv2_import_server_id}/configurations/${each.key}"
}
