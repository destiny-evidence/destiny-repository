# Azure container registry will be defined in shared infrastructure repository
data "azurerm_container_registry" "this" {
  name                = var.shared_container_registry_name
  resource_group_name = var.shared_resource_group_name
}

resource "azurerm_resource_group" "this" {
  name     = "rg-${local.name}"
  location = var.region
  tags     = merge({ "Budget Code" = var.budget_code }, local.minimum_resource_tags)
}

resource "azurerm_user_assigned_identity" "container_apps_identity" {
  name                = local.name
  location            = azurerm_resource_group.this.location
  resource_group_name = azurerm_resource_group.this.name
}

resource "azurerm_user_assigned_identity" "container_apps_tasks_identity" {
  name                = "${local.name}-tasks"
  location            = azurerm_resource_group.this.location
  resource_group_name = azurerm_resource_group.this.name
}

resource "azurerm_user_assigned_identity" "container_apps_ui_identity" {
  name                = "${local.name}-ui"
  location            = azurerm_resource_group.this.location
  resource_group_name = azurerm_resource_group.this.name
}

resource "azurerm_user_assigned_identity" "es_index_migrator" {
  name                = local.es_index_migrator_name
  location            = azurerm_resource_group.this.location
  resource_group_name = azurerm_resource_group.this.name
}

resource "azuread_group_member" "container_app_to_crud" {
  group_object_id  = var.db_crud_group_id
  member_object_id = azurerm_user_assigned_identity.container_apps_identity.principal_id
}

resource "azuread_group_member" "container_app_tasks_to_crud" {
  group_object_id  = var.db_crud_group_id
  member_object_id = azurerm_user_assigned_identity.container_apps_tasks_identity.principal_id
}


locals {
  # When external directory is enabled, use the external directory app and tenant
  # Otherwise, use the application tenant
  auth_application_id = azuread_application.destiny_repository.client_id
  auth_login_url      = "https://login.microsoftonline.com/${var.azure_tenant_id}"

  env_vars = concat([
    {
      name  = "APP_NAME"
      value = var.app_name
    },
    {
      name  = "AZURE_APPLICATION_ID"
      value = local.auth_application_id
    },
    {
      name  = "AZURE_LOGIN_URL"
      value = local.auth_login_url
    },
    {
      name = "DB_CONFIG",
      value = jsonencode({
        DB_FQDN = local.db_server_fqdn
        DB_NAME = local.db_name
        DB_USER = data.azuread_group.db_crud_group.display_name
      })
    },
    {
      name  = "ENV"
      value = var.environment
    },
    {
      name  = "MESSAGE_BROKER_NAMESPACE"
      value = "${local.active_servicebus_ns.name}.servicebus.windows.net"
    },
    {
      name  = "MESSAGE_BROKER_QUEUE_NAME"
      value = local.active_servicebus_queue.name
    },
    {
      name  = "MESSAGE_BROKER_PRIORITY_QUEUE_NAME"
      value = local.active_servicebus_priority_queue.name
    },
    {
      name  = "MESSAGE_BROKER_LOW_PRIORITY_QUEUE_NAME"
      value = local.active_servicebus_low_priority_queue.name
    },
    {
      name = "AZURE_BLOB_CONFIG"
      value = jsonencode({
        storage_account_name = azurerm_storage_account.this.name
        containers = {
          operations = azurerm_storage_container.operations.name
          full_texts = azurerm_storage_container.full_texts.name
        }
      })
    },
    {
      name        = "ES_CONFIG"
      secret_name = "es-config"
    },
    {
      name        = "OTEL_CONFIG"
      secret_name = "otel-config"
    },
    {
      name  = "OTEL_ENABLED",
      value = var.telemetry_enabled
    },
    {
      name  = "FEATURE_FLAGS"
      value = jsonencode(var.feature_flags)
    },
    {
      name  = "DEDUP_ASSESSMENT_RECORDING"
      value = jsonencode(var.dedup_assessment_recording)
    },
    {
      name  = "DEFAULT_UPLOAD_FILE_CHUNK_SIZE",
      value = tostring(var.default_upload_file_chunk_size)
    },
    {
      name  = "UPLOAD_FILE_CHUNK_SIZE_OVERRIDE",
      value = jsonencode(var.upload_file_chunk_size_override)
    },
    {
      name  = "MAX_REFERENCE_LOOKUP_QUERY_LENGTH",
      value = var.max_reference_lookup_query_length
    },
    {
      name  = "MAX_REFERENCE_EXPORT_SIZE",
      value = var.max_reference_export_size
    },
    {
      name  = "MAX_SINGLE_FILE_SEARCH_EXPORT_SIZE",
      value = var.max_single_file_search_export_size
    },
    {
      name  = "MAX_SEARCH_EXPORT_SIZE",
      value = var.max_search_export_size
    },
    {
      name  = "SEARCH_EXPORT_CHUNK_SIZE",
      value = var.search_export_chunk_size
    },
    {
      name  = "MAX_SEARCH_PAGE_SIZE",
      value = var.max_search_page_size
    },
    {
      name  = "SEARCH_ENHANCEMENT_SCAN_PAGE_SIZE",
      value = var.search_enhancement_scan_page_size
    },
    {
      name  = "ES_AGGREGATION_MAX_BUCKETS",
      value = tostring(var.es_aggregation_max_buckets)
    },
    {
      name  = "MESSAGE_LOCK_RENEWAL_DURATION",
      value = var.message_lock_renewal_duration
    },
    {
      name  = "TRUSTED_UNIQUE_IDENTIFIER_TYPES",
      value = jsonencode(var.trusted_unique_identifier_types)
    },
    {
      name  = "ALLOWED_IMPORT_DOMAINS",
      value = jsonencode(var.allowed_import_domains)
    },
    {
      name  = "AUTH_PROVIDER"
      value = var.auth_provider
    },
    {
      name  = "KEYCLOAK_URL"
      value = var.auth_provider != "azure" ? var.shared_keycloak_url : ""
    },
    {
      name  = "KEYCLOAK_CLIENT_ID"
      value = var.auth_provider != "azure" ? "destiny-repository-client-${var.environment}" : ""
    },
    {
      name  = "CORS_ALLOW_ORIGINS",
      value = jsonencode(local.cors_allow_origins)
    },
  ], local.sentry_env_vars)


  secrets = concat([
    {
      name  = "servicebus-connection-string"
      value = local.active_servicebus_ns.default_primary_connection_string
    },
    {
      name = "es-config"
      value = jsonencode({
        cloud_id        = ec_deployment.cluster.elasticsearch.cloud_id
        api_key         = elasticstack_elasticsearch_security_api_key.app.encoded
        timeout_seconds = var.es_timeout_seconds
        max_retries     = var.es_max_retries
      })
    },
    {
      name = "otel-config"
      value = jsonencode({
        trace_endpoint           = var.honeycombio_trace_endpoint
        meter_endpoint           = var.honeycombio_meter_endpoint
        log_endpoint             = var.honeycombio_log_endpoint
        api_key                  = honeycombio_api_key.this.key
        instrument_sql           = var.otel_instrument_sql
        instrument_elasticsearch = var.otel_instrument_elasticsearch
        instrument_taskiq        = var.otel_instrument_taskiq
        orphan_log_sample_config = {
          notset_sample_rate   = var.otel_orphan_log_sample_rate_notset
          debug_sample_rate    = var.otel_orphan_log_sample_rate_debug
          info_sample_rate     = var.otel_orphan_log_sample_rate_info
          warning_sample_rate  = var.otel_orphan_log_sample_rate_warning
          error_sample_rate    = var.otel_orphan_log_sample_rate_error
          critical_sample_rate = var.otel_orphan_log_sample_rate_critical
        }
      })
    },
  ], local.sentry_secrets)
}

data "azurerm_container_app" "api" {
  # Used as the Front Door origin host_name.
  # No depends_on: the module.container_app.container_app_name reference
  # is sufficient for ordering, and adding depends_on forces the data read
  # to be deferred to apply, cascading "known after apply" into every consumer.
  name                = module.container_app.container_app_name
  resource_group_name = azurerm_resource_group.this.name
}

data "azurerm_container_app" "ui" {
  name                = module.container_app_ui.container_app_name
  resource_group_name = azurerm_resource_group.this.name
}

module "container_app" {
  source                          = "app.terraform.io/destiny-evidence/container-app/azure"
  version                         = "2.0.1"
  app_name                        = var.app_name
  cpu                             = var.container_app_cpu
  environment                     = var.environment
  container_registry_id           = data.azurerm_container_registry.this.id
  container_registry_login_server = data.azurerm_container_registry.this.login_server
  infrastructure_subnet_id        = azurerm_subnet.app.id
  memory                          = var.container_app_memory
  resource_group_name             = azurerm_resource_group.this.name
  region                          = azurerm_resource_group.this.location
  min_replicas                    = var.app_min_replicas
  max_replicas                    = var.app_max_replicas
  tags                            = local.minimum_resource_tags

  identity = {
    id           = azurerm_user_assigned_identity.container_apps_identity.id
    principal_id = azurerm_user_assigned_identity.container_apps_identity.principal_id
    client_id    = azurerm_user_assigned_identity.container_apps_identity.client_id
  }

  env_vars = local.env_vars

  secrets = local.secrets

  # NOTE: ingress changes will be ignored to avoid messing up manual custom domain config. See https://github.com/hashicorp/terraform-provider-azurerm/issues/21866#issuecomment-1755381572.
  ingress = {
    external_enabled           = true
    allow_insecure_connections = false
    target_port                = 8000
    transport                  = "auto"
    traffic_weight = {
      latest_revision = true
      percentage      = 100
    }
  }

  custom_scale_rules = [
    {
      name             = "cpu-scale-rule"
      custom_rule_type = "cpu"
      metadata = {
        type  = "Utilization"
        value = var.cpu_scaling_threshold
      }
    }
  ]
}


module "container_app_tasks" {
  source                          = "app.terraform.io/destiny-evidence/container-app/azure"
  version                         = "2.0.1"
  app_name                        = "${var.app_name}-task"
  cpu                             = var.container_app_tasks_cpu
  environment                     = var.environment
  container_registry_id           = data.azurerm_container_registry.this.id
  container_registry_login_server = data.azurerm_container_registry.this.login_server
  container_app_environment_id    = module.container_app.container_app_env_id
  infrastructure_subnet_id        = azurerm_subnet.tasks.id
  memory                          = var.container_app_tasks_memory
  resource_group_name             = azurerm_resource_group.this.name
  region                          = azurerm_resource_group.this.location
  min_replicas                    = var.tasks_min_replicas
  max_replicas                    = var.tasks_max_replicas
  tags                            = local.minimum_resource_tags


  identity = {
    id           = azurerm_user_assigned_identity.container_apps_tasks_identity.id
    principal_id = azurerm_user_assigned_identity.container_apps_tasks_identity.principal_id
    client_id    = azurerm_user_assigned_identity.container_apps_tasks_identity.client_id
  }

  env_vars = concat(local.env_vars, [
    {
      name  = "APP_NAME"
      value = "${var.app_name}-task"
    },
    {
      name  = "MESSAGE_BROKER_PAUSED_QUEUES"
      value = jsonencode(var.paused_task_queues)
    },
  ])
  secrets = local.secrets

  command = ["taskiq", "worker", "app.tasks:broker", "--fs-discover", "--tasks-pattern", "app/**/tasks.py", "--max-async-tasks", var.container_app_tasks_n_concurrent_jobs]

  # Unfortunately the Azure terraform provider doesn't support setting up managed identity auth for scaling rules.
  # A paused queue loses its rule, or its backlog would scale out workers that never poll it.
  custom_scale_rules = [for rule in [
    {
      name             = "queue-length-scale-rule"
      custom_rule_type = "azure-servicebus"
      metadata = {
        namespace    = local.active_servicebus_ns.name
        queueName    = local.active_servicebus_queue.name
        messageCount = var.queue_active_jobs_scaling_threshold
      }
      authentication = {
        secret_name       = "servicebus-connection-string"
        trigger_parameter = "connection"
      }
    },
    {
      name             = "priority-queue-length-scale-rule"
      custom_rule_type = "azure-servicebus"
      metadata = {
        namespace    = local.active_servicebus_ns.name
        queueName    = local.active_servicebus_priority_queue.name
        messageCount = var.priority_queue_active_jobs_scaling_threshold
      }
      authentication = {
        secret_name       = "servicebus-connection-string"
        trigger_parameter = "connection"
      }
    },
    {
      name             = "low-priority-queue-length-scale-rule"
      custom_rule_type = "azure-servicebus"
      metadata = {
        namespace    = local.active_servicebus_ns.name
        queueName    = local.active_servicebus_low_priority_queue.name
        messageCount = var.low_priority_queue_active_jobs_scaling_threshold
      }
      authentication = {
        secret_name       = "servicebus-connection-string"
        trigger_parameter = "connection"
      }
    },
  ] : rule if !contains(local.paused_task_queue_names, rule.metadata.queueName)]
}

module "container_app_ui" {
  source                          = "app.terraform.io/destiny-evidence/container-app/azure"
  version                         = "2.0.1"
  app_name                        = "${var.app_name}-ui"
  environment                     = var.environment
  container_registry_id           = data.azurerm_container_registry.this.id
  container_registry_login_server = data.azurerm_container_registry.this.login_server
  container_app_environment_id    = module.container_app.container_app_env_id
  infrastructure_subnet_id        = azurerm_subnet.ui.id
  resource_group_name             = azurerm_resource_group.this.name
  region                          = azurerm_resource_group.this.location
  tags                            = local.minimum_resource_tags

  identity = {
    id           = azurerm_user_assigned_identity.container_apps_ui_identity.id
    principal_id = azurerm_user_assigned_identity.container_apps_ui_identity.principal_id
    client_id    = azurerm_user_assigned_identity.container_apps_ui_identity.client_id
  }

  env_vars = [
    {
      name  = "NEXT_PUBLIC_API_URL"
      value = "https://${local.api_hostname}/v1/"
    },
    {
      name = "AUTH_PROVIDER"
      # UI drives a single login flow; map "both" to keycloak as the default.
      value = var.auth_provider == "both" ? "keycloak" : var.auth_provider
    },
    {
      name  = "KEYCLOAK_URL"
      value = var.auth_provider != "azure" ? var.shared_keycloak_url : ""
    },
    {
      name  = "KEYCLOAK_CLIENT_ID"
      value = var.auth_provider != "azure" ? "destiny-auth-ui-client-${var.environment}" : ""
    },
  ]

  ingress = {
    external_enabled           = true
    allow_insecure_connections = false
    target_port                = 3000
    transport                  = "auto"
    traffic_weight = {
      latest_revision = true
      percentage      = 100
    }
  }
}

locals {
  servicebus_is_premium                = var.prod_servicebus_is_premium && local.is_production
  active_servicebus_ns                 = local.servicebus_is_premium ? azurerm_servicebus_namespace.premium[0] : azurerm_servicebus_namespace.this
  active_servicebus_queue              = local.servicebus_is_premium ? azurerm_servicebus_queue.taskiq_premium[0] : azurerm_servicebus_queue.taskiq
  active_servicebus_priority_queue     = local.servicebus_is_premium ? azurerm_servicebus_queue.taskiq_priority_premium[0] : azurerm_servicebus_queue.taskiq_priority
  active_servicebus_low_priority_queue = local.servicebus_is_premium ? azurerm_servicebus_queue.taskiq_low_priority_premium[0] : azurerm_servicebus_queue.taskiq_low_priority
  paused_task_queue_names = [for queue in var.paused_task_queues : {
    high   = local.active_servicebus_priority_queue.name
    normal = local.active_servicebus_queue.name
    low    = local.active_servicebus_low_priority_queue.name
  }[queue]]
}

resource "azurerm_servicebus_namespace" "this" {
  name                = local.name
  resource_group_name = azurerm_resource_group.this.name
  location            = azurerm_resource_group.this.location
  sku                 = "Standard"

  tags = local.minimum_resource_tags
}

resource "azurerm_servicebus_queue" "taskiq" {
  name         = "taskiq"
  namespace_id = azurerm_servicebus_namespace.this.id

  partitioning_enabled = true
  lock_duration        = "PT5M"
}

resource "azurerm_servicebus_queue" "taskiq_priority" {
  name         = "taskiq-priority"
  namespace_id = azurerm_servicebus_namespace.this.id

  partitioning_enabled = true
}

resource "azurerm_servicebus_queue" "taskiq_low_priority" {
  name         = "taskiq-low-priority"
  namespace_id = azurerm_servicebus_namespace.this.id

  partitioning_enabled = true
  lock_duration        = "PT5M"
}

resource "azurerm_servicebus_namespace" "premium" {
  count = local.servicebus_is_premium ? 1 : 0

  name                         = "${local.name}-premium"
  resource_group_name          = azurerm_resource_group.this.name
  location                     = azurerm_resource_group.this.location
  sku                          = "Premium"
  capacity                     = var.servicebus_capacity
  premium_messaging_partitions = var.servicebus_partitions

  tags = local.minimum_resource_tags
}

resource "azurerm_servicebus_queue" "taskiq_premium" {
  count = local.servicebus_is_premium ? 1 : 0

  name         = "taskiq"
  namespace_id = azurerm_servicebus_namespace.premium[0].id

  partitioning_enabled = true
  lock_duration        = "PT5M"
}

resource "azurerm_servicebus_queue" "taskiq_priority_premium" {
  count = local.servicebus_is_premium ? 1 : 0

  name         = "taskiq-priority"
  namespace_id = azurerm_servicebus_namespace.premium[0].id

  partitioning_enabled = true
}

resource "azurerm_servicebus_queue" "taskiq_low_priority_premium" {
  count = local.servicebus_is_premium ? 1 : 0

  name         = "taskiq-low-priority"
  namespace_id = azurerm_servicebus_namespace.premium[0].id

  partitioning_enabled = true
  lock_duration        = "PT5M"
}

resource "azurerm_storage_account" "this" {
  # Storage account name ust be less than 24 characters, only lowercase letters and numbers,
  # and globally unique. This is the best we can do.
  name                     = "${replace(var.app_name, "-", "")}${substr(var.environment, 0, 4)}sa"
  resource_group_name      = azurerm_resource_group.this.name
  location                 = azurerm_resource_group.this.location
  account_tier             = "Standard"
  account_replication_type = "LRS"
  tags                     = local.minimum_resource_tags

  blob_properties {
    delete_retention_policy {
      days = 30
    }
    container_delete_retention_policy {
      days = 30
    }

    cors_rule {
      allowed_origins = local.cors_allow_origins
      allowed_methods = ["GET", "HEAD"]
      allowed_headers = ["*"]
      exposed_headers = ["*"]
      # Match chrome maximum of two hours
      max_age_in_seconds = 7200
    }
  }

  # Avoid accidental blob storage deletion
  lifecycle {
    prevent_destroy = true
  }
}

resource "azurerm_storage_container" "operations" {
  # This is a container designed for storing operational repository files such as
  # batch enhancement results and reference data for robots. These are transient.
  # We should segregate this from permanent data (such as full texts) at the container
  # level to easily apply different storage management policies.
  name                  = "${local.name}-ops"
  storage_account_id    = azurerm_storage_account.this.id
  container_access_type = "private"
}

resource "azurerm_storage_container" "file_uploads" {
  # This is a container designed for storing user-uploaded files, such as reference files to be imported into the DESTINY repository.
  name                  = "file-uploads"
  storage_account_id    = azurerm_storage_account.this.id
  container_access_type = "private"
}

resource "azurerm_storage_container" "import_files" {
  # This is a container designed for storing pre-processed jsonl files to be imported into the DESTINY repository.
  name                  = "import-files"
  storage_account_id    = azurerm_storage_account.this.id
  container_access_type = "private"
}

resource "azurerm_storage_container" "full_texts" {
  # This is a container designed for storing full-text files.
  name                  = "full-texts"
  storage_account_id    = azurerm_storage_account.this.id
  container_access_type = "private"
}

resource "azurerm_storage_management_policy" "operations" {
  storage_account_id = azurerm_storage_account.this.id

  rule {
    name    = "delete-old-${azurerm_storage_container.operations.name}-blobs"
    enabled = false # Disabled for now, enable once comfortable
    filters {
      blob_types   = ["blockBlob"]
      prefix_match = [azurerm_storage_container.operations.name]
    }
    actions {
      base_blob {
        delete_after_days_since_modification_greater_than = 30
      }
      snapshot {
        delete_after_days_since_creation_greater_than = 30
      }
      version {
        delete_after_days_since_creation = 30
      }
    }
  }

  rule {
    name    = "delete-old-${azurerm_storage_container.file_uploads.name}-blobs"
    enabled = true
    filters {
      blob_types   = ["blockBlob"]
      prefix_match = [azurerm_storage_container.file_uploads.name]
    }
    actions {
      base_blob {
        delete_after_days_since_modification_greater_than = 30
      }
      snapshot {
        delete_after_days_since_creation_greater_than = 30
      }
      version {
        delete_after_days_since_creation = 30
      }
    }
  }

  rule {
    name    = "delete-old-${azurerm_storage_container.import_files.name}-blobs"
    enabled = true
    filters {
      blob_types   = ["blockBlob"]
      prefix_match = [azurerm_storage_container.import_files.name]
    }
    actions {
      base_blob {
        delete_after_days_since_modification_greater_than = 30
      }
      snapshot {
        delete_after_days_since_creation_greater_than = 30
      }
      version {
        delete_after_days_since_creation = 30
      }
    }
  }
}

resource "azurerm_role_assignment" "blob_storage_rw" {
  # TODO: granularise permissions per container
  for_each = {
    app        = azurerm_user_assigned_identity.container_apps_identity.principal_id
    tasks      = azurerm_user_assigned_identity.container_apps_tasks_identity.principal_id
    developers = var.developers_group_id
  }
  scope                = azurerm_storage_account.this.id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = each.value
}

resource "ec_deployment" "cluster" {
  name                   = "${var.app_name}-${substr(var.environment, 0, 4)}-es"
  region                 = var.elasticsearch_region
  version                = var.elastic_stack_version
  deployment_template_id = local.env.es_deployment_template_id

  elasticsearch = {
    autoscale = true

    hot = {
      size = "2g"
      autoscaling = {
        max_size          = local.env.es_hot_max_size_memory
        max_size_resource = "memory"
      }
    }

    warm = {
      size = "0g"
      autoscaling = {
        max_size          = "2g" # 400GB storage: https://cloud.elastic.co/pricing
        max_size_resource = "memory"
      }
    }

    cold = {
      size = "0g"
      autoscaling = {
        max_size          = "0g"
        max_size_resource = "memory"
      }
    }

    frozen = {
      size = "0g"
      autoscaling = {
        max_size          = "0g"
        max_size_resource = "memory"
      }
    }

    ml = {
      size = "0g"
      autoscaling = {
        max_size          = "0g"
        max_size_resource = "memory"
      }
    }
  }

  kibana = {}

  observability = {
    deployment_id = "self"
    logs          = true
    metrics       = true
  }

  lifecycle {
    prevent_destroy = true
    ignore_changes = [
      elasticsearch.hot.size,
      elasticsearch.warm.size,
      elasticsearch.cold.size,
      elasticsearch.frozen.size,
      elasticsearch.ml.size
    ]
  }
}

resource "elasticstack_elasticsearch_security_api_key" "app" {
  name = "${var.app_name}-${var.environment}-app"
  role_descriptors = jsonencode({
    app_access = {
      cluster = ["monitor"]
      indices = [
        {
          names                    = local.managed_indices
          privileges               = ["read", "write", "create_index", "manage"]
          allow_restricted_indices = false
        }
      ]
    }
  })
}


resource "elasticstack_elasticsearch_security_api_key" "read_only" {
  name = "${var.app_name}-${var.environment}-read-only"
  role_descriptors = jsonencode({
    app_access = {
      cluster = ["monitor"]
      indices = [
        {
          names                    = local.managed_indices
          privileges               = ["read"]
          allow_restricted_indices = false
        }
      ]
    }
  })
}

resource "elasticstack_elasticsearch_snapshot_lifecycle" "snapshots" {
  name = "snapshot-policy"

  schedule   = local.env.es_snapshot_schedule
  repository = "found-snapshots" # Default Elastic Cloud repository

  expire_after = "30d"
  min_count    = local.env.es_snapshot_retention
}

resource "azurerm_role_assignment" "es_index_migrator_acr_access" {
  principal_id         = azurerm_user_assigned_identity.es_index_migrator.principal_id
  scope                = data.azurerm_container_registry.this.id
  role_definition_name = "AcrPull"

  # terraform seems unable to replace the role assignment, so we need to ignore changes
  lifecycle {
    ignore_changes = [principal_id, scope]
  }
}

resource "elasticstack_elasticsearch_security_api_key" "es_index_migrator" {
  name = local.es_index_migrator_name
  role_descriptors = jsonencode({
    app_access = {
      # "manage" is required to pre-compile index migration scripts
      cluster = ["monitor", "manage"]
      indices = [
        {
          names                    = local.managed_indices
          privileges               = ["all"]
          allow_restricted_indices = false
        }
      ]
    }
  })
}

resource "azurerm_container_app_job" "es_index_migrator" {
  name                         = local.es_index_migrator_name
  location                     = azurerm_resource_group.this.location
  resource_group_name          = azurerm_resource_group.this.name
  container_app_environment_id = module.container_app.container_app_env_id

  replica_timeout_in_seconds = var.elasticsearch_index_migrator_timeout

  # If the replica fails, do not retry
  replica_retry_limit = 0

  manual_trigger_config {
    parallelism              = 1
    replica_completion_count = 1
  }

  registry {
    identity = azurerm_user_assigned_identity.es_index_migrator.id
    server   = data.azurerm_container_registry.this.login_server
  }

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.es_index_migrator.id]
  }

  secret {
    name = "es-config"
    value = jsonencode({
      cloud_id        = ec_deployment.cluster.elasticsearch.cloud_id
      api_key         = elasticstack_elasticsearch_security_api_key.es_index_migrator.encoded
      timeout_seconds = var.es_timeout_seconds
      max_retries     = var.es_max_retries
    })
  }

  secret {
    name = "otel-config"
    value = jsonencode({
      trace_endpoint           = var.honeycombio_trace_endpoint
      meter_endpoint           = var.honeycombio_meter_endpoint
      log_endpoint             = var.honeycombio_log_endpoint
      api_key                  = honeycombio_api_key.this.key
      instrument_sql           = var.otel_instrument_sql
      instrument_elasticsearch = var.otel_instrument_elasticsearch
      instrument_taskiq        = var.otel_instrument_taskiq
    })
  }

  dynamic "secret" {
    for_each = local.sentry_secrets
    content {
      name  = secret.value.name
      value = secret.value.value
    }
  }

  template {
    container {
      image   = "mcr.microsoft.com/azuredocs/containerapps-helloworld:latest"
      name    = "${local.es_index_migrator_name}0"
      command = ["echo", "'Empty command'"]
      cpu     = 0.5
      memory  = "1Gi"

      env {
        name  = "APP_NAME"
        value = local.es_index_migrator_name
      }

      env {
        name        = "ES_CONFIG"
        secret_name = "es-config"
      }

      env {
        name        = "OTEL_CONFIG"
        secret_name = "otel-config"
      }

      env {
        name  = "ENV"
        value = var.environment
      }

      env {
        name  = "OTEL_ENABLED"
        value = var.telemetry_enabled
      }

      dynamic "env" {
        for_each = local.sentry_env_vars
        content {
          name        = env.value.name
          secret_name = env.value.secret_name
        }
      }

      env {
        name  = "REINDEX_STATUS_POLLING_INTERVAL"
        value = var.es_migrator_reindex_polling_interval
      }

      env {
        name = "SLOWLOG_THRESHOLDS"
        value = jsonencode({
          warn = var.es_slowlog_warn_threshold
          info = var.es_slowlog_info_threshold
        })
      }
    }
  }

  # Allow us to update the image via github actions or the Azure Portal
  # Allow us to specify the command via the Azure Portal when triggering the job without it being overwritten
  lifecycle {
    ignore_changes = [template[0].container[0].image, template[0].container[0].command]
  }
}

locals {
  scheduled_jobs = {
    expire_pending_enhancements = {
      cron_expression = "*/10 * * * *" # Every 10 minutes
      command         = ["python", "-m", "app.run_task", "app.domain.references.tasks:expire_and_replace_stale_pending_enhancements"]
      timeout_seconds = 180
      env_vars = [
        {
          name  = "EXPIRE_PENDING_ENHANCEMENTS_BATCH_SIZE"
          value = var.expire_pending_enhancements_batch_size
        }
      ]
    }
  }
}

resource "azurerm_container_app_job" "scheduled_jobs" {
  for_each = local.scheduled_jobs

  name                         = "${replace(each.key, "_", "-")}-${substr(var.environment, 0, 4)}"
  location                     = azurerm_resource_group.this.location
  resource_group_name          = azurerm_resource_group.this.name
  container_app_environment_id = module.container_app.container_app_env_id

  replica_timeout_in_seconds = lookup(each.value, "timeout_seconds", 3600)
  replica_retry_limit        = lookup(each.value, "retry_limit", 1)

  tags = merge(
    local.minimum_resource_tags,
    {
      "app"         = var.app_name
      "environment" = var.environment
      "job-type"    = "scheduled"
    }
  )

  schedule_trigger_config {
    # A job's schedule can't be switched off, and recreating the job would lose its deployed image, so maintenance sets it to 30 February, which never comes.
    cron_expression          = var.db_maintenance ? "0 0 30 2 *" : each.value.cron_expression
    parallelism              = 1
    replica_completion_count = 1
  }

  registry {
    identity = azurerm_user_assigned_identity.container_apps_tasks_identity.id
    server   = data.azurerm_container_registry.this.login_server
  }

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.container_apps_tasks_identity.id]
  }

  dynamic "secret" {
    for_each = local.secrets
    content {
      name  = secret.value.name
      value = secret.value.value
    }
  }

  template {
    container {
      image   = "${data.azurerm_container_registry.this.login_server}/destiny-repository:${var.environment}"
      name    = "${replace(each.key, "_", "-")}-${substr(var.environment, 0, 4)}"
      command = each.value.command
      cpu     = lookup(each.value, "cpu", 0.5)
      memory  = lookup(each.value, "memory", "1Gi")

      dynamic "env" {
        for_each = concat(local.env_vars, [
          {
            name  = "APP_NAME"
            value = "${var.app_name}-scheduled-job"
          },
          {
            name  = "AZURE_CLIENT_ID"
            value = azurerm_user_assigned_identity.container_apps_tasks_identity.client_id
          }
        ], lookup(each.value, "env_vars", []))
        content {
          name        = env.value.name
          value       = lookup(env.value, "value", null)
          secret_name = lookup(env.value, "secret_name", null)
        }
      }
    }
  }

  # Allow image updates via GitHub Actions deployment workflow
  lifecycle {
    ignore_changes = [template[0].container[0].image]
  }
}
