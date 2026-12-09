locals {
  db_import_server_id = "${data.azurerm_subscription.current.id}/resourceGroups/${azurerm_resource_group.this.name}/providers/Microsoft.DBforPostgreSQL/flexibleServers/${local.env.db_server_name}"
  db_import_enabled   = var.environment == "development"
}

import {
  for_each = local.db_import_enabled ? toset(["this"]) : toset([])
  to       = azurerm_postgresql_flexible_server.this
  id       = local.db_import_server_id
}

import {
  for_each = local.db_import_enabled ? toset(["this"]) : toset([])
  to       = azurerm_postgresql_flexible_server_database.this
  id       = "${local.db_import_server_id}/databases/${local.name}-db"
}

import {
  for_each = local.db_import_enabled ? toset(["admin"]) : toset([])
  to       = azurerm_postgresql_flexible_server_active_directory_administrator.admin
  id       = "${local.db_import_server_id}/administrators/${var.db_admin_group_id}"
}

import {
  for_each = local.db_import_enabled ? local.postgresql_configurations : {}
  to       = azurerm_postgresql_flexible_server_configuration.logging[each.key]
  id       = "${local.db_import_server_id}/configurations/${each.key}"
}
