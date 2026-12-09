locals {
  name                   = "${var.app_name}-${var.environment}"
  is_production          = var.environment == "production"
  es_index_migrator_name = "es-index-migrator-${var.environment}"
  # var.app_name-* can be removed the list below after we migrate to versioned indicies
  managed_indices = [
    "${var.app_name}-*",
    "reference*",
    "robot-automation-percolation*"
  ]

  environment_configs = {
    development = {
      db_server_name        = "${local.name}-psqlflexibleserver-v2"
      db_storage_mb         = 32768 # 32GB
      db_storage_type       = "PremiumV2_LRS"
      db_storage_tier       = null
      db_storage_iops       = 3000
      db_storage_throughput = 125
      db_backup_days        = 7
      db_ha_enabled         = false
      db_sku_name           = "GP_Standard_D2ds_v4"

      alerts_enabled = false
      sentry_enabled = true

      db_log_retention_days         = 30
      db_logfiles_retention_days    = 3
      db_log_disconnections         = "on"
      db_log_min_duration_statement = 500 # Log queries > 500ms

      es_snapshot_schedule      = "0 30 1 * * ?" # Daily at 01:30
      es_snapshot_retention     = 7
      es_hot_max_size_memory    = "8g" # 280GB storage: https://cloud.elastic.co/pricing
      es_deployment_template_id = "azure-general-purpose"
    }

    staging = {
      db_server_name        = "${local.name}-psqlflexibleserver"
      db_storage_mb         = 524288 # 512GiB
      db_storage_type       = "Premium_LRS"
      db_storage_tier       = "P20"
      db_storage_iops       = null
      db_storage_throughput = null
      db_backup_days        = 7
      db_ha_enabled         = false
      db_sku_name           = "GP_Standard_D2ds_v4"

      alerts_enabled          = true
      sentry_enabled          = true
      db_storage_warning_pct  = 70
      db_storage_critical_pct = 85
      db_cpu_warning_pct      = 80
      db_cpu_critical_pct     = 90
      db_memory_warning_pct   = 80
      db_memory_critical_pct  = 90

      db_log_retention_days         = 30
      db_logfiles_retention_days    = 7
      db_log_disconnections         = "on"
      db_log_min_duration_statement = 500 # Log queries > 500ms

      es_snapshot_schedule      = "0 30 1 * * ?"
      es_snapshot_retention     = 7
      es_hot_max_size_memory    = "8g" # 280GB storage: https://cloud.elastic.co/pricing
      es_deployment_template_id = "azure-general-purpose"
    }

    production = {
      db_server_name        = "${local.name}-psqlflexibleserver"
      db_storage_mb         = 8388608 # 8TB
      db_storage_type       = "Premium_LRS"
      db_storage_tier       = "P60"
      db_storage_iops       = null
      db_storage_throughput = null
      db_backup_days        = 35
      db_ha_enabled         = true
      db_sku_name           = "GP_Standard_D8ds_v5" # More memory -> better chance of indexes being cached in memory, improving performance

      alerts_enabled          = true
      sentry_enabled          = true
      db_storage_warning_pct  = 70
      db_storage_critical_pct = 85
      db_cpu_warning_pct      = 70
      db_cpu_critical_pct     = 85
      db_memory_warning_pct   = 70
      db_memory_critical_pct  = 85

      db_log_retention_days         = 30
      db_logfiles_retention_days    = 7
      db_log_disconnections         = "off" # High volume in production
      db_log_min_duration_statement = 500   # Log queries > 500ms

      es_snapshot_schedule      = "0 30 1 * * ?" # Daily at 01:30
      es_snapshot_retention     = 30             # 30 days
      es_hot_max_size_memory    = "60g"          # 2TB storage: https://cloud.elastic.co/pricing
      es_deployment_template_id = "azure-cpu-optimized"
    }
  }

  # Active environment configuration. Unknown environments are temporary workspaces,
  # which use development's config without Sentry.
  env = lookup(
    local.environment_configs,
    var.environment,
    merge(local.environment_configs["development"], { sentry_enabled = false }),
  )

  minimum_resource_tags = {
    # All these tags are required for UCL tenant compliance policies
    "Created by"  = var.created_by,
    "Environment" = var.environment
    "Owner"       = var.owner
    "Project"     = var.project
    "Region"      = var.region
  }

  cors_allow_origins = concat(var.cors_allow_origins, [
    "https://${local.ui_hostname}",
    "https://${data.azurerm_container_app.ui.ingress[0].fqdn}",
  ])
}
