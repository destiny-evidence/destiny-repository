variable "app_name" {
  type        = string
  default     = "destiny-repository"
  description = "Application Name"
}

variable "admin_login" {
  type        = string
  description = "admin login for the app database"
}

variable "admin_password" {
  type        = string
  description = "admin password for the app database"
  sensitive   = true
}

variable "app_min_replicas" {
  description = "Minimum number of replicas for the app container app"
  type        = number
  default     = 2
}

variable "tasks_min_replicas" {
  description = "Minimum number of replicas for the tasks container app"
  type        = number
  default     = 2
}

variable "app_max_replicas" {
  description = "Maximum number of replicas for the app container app"
  type        = number
  default     = 10
}

variable "tasks_max_replicas" {
  description = "Maximum number of replicas for the tasks container app"
  type        = number
  default     = 10
}

variable "auth_provider" {
  description = "Authentication provider for JWT validation. Pinned to 'both'; see validation below."
  type        = string
  default     = "both"

  validation {
    condition     = var.auth_provider == "both"
    error_message = "auth_provider must be 'both': Azure managed identities depend on Azure token validation remaining enabled alongside Keycloak."
  }
}

variable "shared_container_registry_name" {
  description = "Name of the shared container registry. Sourced from the destiny-evidence-shared TFC variable set."
  type        = string
}

variable "shared_resource_group_name" {
  description = "Resource group containing shared infrastructure (Keycloak, registry, etc). Sourced from the destiny-evidence-shared TFC variable set."
  type        = string
}

variable "shared_keycloak_url" {
  description = "Public-facing Keycloak base URL. Used both as the iss claim expected by the server and as the authority for the UI. Sourced from the destiny-evidence-shared TFC variable set."
  type        = string
}

variable "shared_frontdoor_profile_name" {
  description = "Name of the shared Azure Front Door profile used to expose the API publicly. Sourced from the destiny-evidence-shared TFC variable set."
  type        = string
}

variable "dnsimple_account_id" {
  description = "DNSimple account ID used to manage DNS records for evidence-repository.org. Sourced from the destiny-evidence-shared TFC variable set."
  type        = string
}

variable "dnsimple_token" {
  description = "DNSimple API token used to manage DNS records. Sourced from the destiny-evidence-shared TFC variable set."
  type        = string
  sensitive   = true
}

variable "dnsimple_zone_name" {
  description = "DNSimple zone (apex domain) that owns the API hostname."
  type        = string
  default     = "evidence-repository.org"
}

variable "api_subdomain" {
  description = "Subdomain (relative to dnsimple_zone_name) for the API Front Door endpoint. For example: 'api' in production, 'api.stag' in staging."
  type        = string
}

variable "ui_subdomain" {
  description = "Subdomain (relative to dnsimple_zone_name) for the UI Front Door endpoint. For example: 'ui' in production, 'ui.stag' in staging."
  type        = string
}

variable "cors_allow_origins" {
  description = "Origins permitted by the API's CORS policy (e.g. https://data.evidence-repository.org)."
  type        = list(string)
}

variable "azure_tenant_id" {
  description = "ID of the azure application "
  type        = string
}

variable "budget_code" {
  description = "Budget code for tagging resource groups. Required tag for resource groups"
  type        = string
}

variable "container_app_cpu" {
  description = "CPU for the app container app"
  type        = number
  default     = 0.5
}

variable "container_app_memory" {
  description = "Memory for the app container app"
  type        = string
  default     = "1Gi"
}

variable "container_app_tasks_cpu" {
  description = "CPU for the tasks container app"
  type        = number
  default     = 0.5
}

variable "container_app_tasks_memory" {
  description = "Memory for the tasks container app"
  type        = string
  default     = "1Gi"
}

variable "container_app_tasks_n_concurrent_jobs" {
  description = "Number of concurrent jobs for the tasks container app"
  type        = number
  default     = 4
}

variable "cpu_scaling_threshold" {
  description = "CPU threshold for scaling the app container app"
  type        = number
  default     = 70
}

variable "queue_active_jobs_scaling_threshold" {
  description = "Active jobs threshold for scaling the tasks container app"
  type        = number
  default     = 100
}

variable "priority_queue_active_jobs_scaling_threshold" {
  description = "Active jobs threshold for scaling the tasks container app for high priority tasks."
  type        = number
  default     = 4
}

variable "low_priority_queue_active_jobs_scaling_threshold" {
  description = "Active jobs threshold for scaling the tasks container app for low priority tasks."
  type        = number
  default     = 100
}

variable "paused_task_queues" {
  description = "Task queues (high, normal, low) the workers stop receiving from. A paused queue keeps its messages and loses its scale rule until unpaused."
  type        = set(string)
  default     = []

  validation {
    condition     = alltrue([for queue in var.paused_task_queues : contains(["high", "normal", "low"], queue)])
    error_message = "paused_task_queues may contain only high, normal and low."
  }
}

variable "db_maintenance" {
  description = "Makes the active database read-only and stops the scheduled jobs from running. Pause the task queues first."
  type        = bool
  default     = false
}

variable "maintenance_mode" {
  description = "Points the API and UI Front Door routes at the shared maintenance page, which answers every request with a 503."
  type        = bool
  default     = false
}

variable "db_ssdv2_active" {
  description = "Points the app, alerts and diagnostics at the SSD v2 database server. Needs db_ssdv2_enabled for the environment."
  type        = bool
  default     = false

  validation {
    condition     = !var.db_ssdv2_active || local.env.db_ssdv2_enabled
    error_message = "db_ssdv2_active needs db_ssdv2_enabled for this environment."
  }
}


variable "created_by" {
  description = "Who created this infrastructure. Required tag for resource groups"
  type        = string
}

variable "developers_group_id" {
  type        = string
  description = "Id of a group to assign to all API roles on destiny repository, allowing api authentication for devs"
}

variable "db_crud_group_id" {
  type        = string
  description = "Id of a group to assign DB crud access to. Not exclusive to other DB groups."
}

variable "db_admin_group_id" {
  type        = string
  description = "Id of a group to assign DB admin access to. Not exclusive to other DB groups."
}

variable "environment" {
  description = "The name of the environment this stack is being deployed to"
  type        = string
}

variable "github_app_id" {
  description = "The app id for GitHub app used to configure github"
  type        = string
}

variable "github_app_installation_id" {
  description = "The app installation ID for the GitHub App used to configure github"
  type        = string
}

variable "github_app_pem" {
  description = "The app pem file for authenticating as a GitHub App"
  type        = string
  sensitive   = true
}

variable "github_repo" {
  type        = string
  default     = "destiny-evidence/destiny-repository"
  description = "GitHub repo to use for GitHub Actions"
}

variable "owner" {
  description = "Email of the owner of this infrastructure. Required tag for resource groups"
  type        = string
}

variable "project" {
  description = "Email of the owner of this infrastructure. Required tag for resource groups"
  type        = string
}

variable "region" {
  description = "The region resources will be deployed into"
  type        = string
}

variable "open_alex_incremental_updater_client_id" {
  description = "The client id of the open alex incremental updater application"
  type        = string
}

variable "destiny_demonstrator_ui_app_name" {
  description = "The name of the destiny demonstrator ui application"
  type        = string
  default     = "demonstrator-ui"
}

variable "ai_evidence_summariser_app_name" {
  description = "The name of the AI evidence summariser application. Set to null to disable its role assignments."
  type        = string
  default     = null
}

variable "research_mapper_app_name" {
  description = "The name of the Research Mapper application. Set to null to disable its role assignments."
  type        = string
  default     = null
}

# elasticsearch is not available in all regions, see https://www.elastic.co/cloud/regions
variable "elasticsearch_region" {
  description = "Region for the Elasticsearch cluster"
  type        = string
  default     = "azure-westeurope"
}

variable "elastic_stack_version" {
  description = "Version of the Elastic Stack to use"
  type        = string
  default     = "9.0.2"
}

variable "elastic_cloud_apikey" {
  description = "API key for the Elastic Cloud provider"
  type        = string
  sensitive   = true
}

variable "elasticsearch_index_migrator_timeout" {
  description = "How long to wait for an ES index migration to complete when running a container app job in seconds"
  type        = number
  default     = 28800 # 8 hour timeout
}

variable "database_migrator_timeout" {
  description = "How long to wait for a database migration to complete when running a container app job in seconds"
  type        = number
  default     = 28800 # 8 hour timeout
}

variable "pypi_repository" {
  description = "PyPI repository to publish to, either 'pypi' or 'testpypi'"
  type        = string
}

variable "honeycombio_api_key_id" {
  description = "API key id for Honeycomb.io"
  type        = string
  sensitive   = true
}

variable "honeycombio_api_key_secret" {
  description = "API key secret for Honeycomb.io"
  type        = string
  sensitive   = true
}

variable "honeycombio_configuration_api_key" {
  description = "Configuration API key for Honeycomb.io"
  type        = string
  sensitive   = true
}

variable "honeycombio_trace_endpoint" {
  description = "Trace endpoint for Honeycomb.io"
  type        = string
  default     = "https://api.honeycomb.io/v1/traces"
}

variable "honeycombio_meter_endpoint" {
  description = "Meter endpoint for Honeycomb.io"
  type        = string
  default     = "https://api.honeycomb.io/v1/metrics"
}

variable "honeycombio_log_endpoint" {
  description = "Logging endpoint for Honeycomb.io"
  type        = string
  default     = "https://api.honeycomb.io/v1/logs"
}

variable "otel_orphan_log_sample_rate_notset" {
  description = "OTel log sampling rate for NOTSET level (0.0 to 1.0)"
  type        = number
  default     = 0.0
}

variable "otel_orphan_log_sample_rate_debug" {
  description = "OTel log sampling rate for DEBUG level (0.0 to 1.0)"
  type        = number
  default     = 0.0
}

variable "otel_orphan_log_sample_rate_info" {
  description = "OTel log sampling rate for INFO level (0.0 to 1.0)"
  type        = number
  default     = 0.01
}

variable "otel_orphan_log_sample_rate_warning" {
  description = "OTel log sampling rate for WARNING level (0.0 to 1.0)"
  type        = number
  default     = 1.0
}

variable "otel_orphan_log_sample_rate_error" {
  description = "OTel log sampling rate for ERROR level (0.0 to 1.0)"
  type        = number
  default     = 1.0
}

variable "otel_orphan_log_sample_rate_critical" {
  description = "OTel log sampling rate for CRITICAL level (0.0 to 1.0)"
  type        = number
  default     = 1.0
}

variable "telemetry_enabled" {
  description = "Whether telemetry is enabled for the application"
  type        = bool
  default     = true
}

variable "feature_flags" {
  description = "Feature flags for the application"
  type        = map(bool)
  default     = {}
}

variable "default_upload_file_chunk_size" {
  description = "Default number of entries to write per file upload chunk"
  type        = number
  default     = 1
}

variable "upload_file_chunk_size_override" {
  description = "Per-UploadFile override of the upload file chunk size. Keys must match the UploadFile StrEnum values (e.g. search_export)."
  type        = map(number)
  default = {
    search_export = 1000
  }
}

variable "max_reference_lookup_query_length" {
  description = "Maximum number of identifiers to allow in a single reference lookup query"
  type        = number
  default     = 100
}

variable "max_reference_export_size" {
  description = "Maximum number of reference IDs to allow in a single reference export request"
  type        = number
  default     = 10000
}

variable "max_single_file_search_export_size" {
  description = "Maximum number of references a search export may match to be produced as a single file, and the most a caller without the large export entitlement may export"
  type        = number
  default     = 10000
}

variable "max_search_export_size" {
  description = "Maximum number of references a search export may match, for callers with the large export entitlement"
  type        = number
  default     = 20000000
}

variable "search_export_chunk_size" {
  description = "Number of references in each chunk of a search export too large to produce as a single file"
  type        = number
  default     = 1000
}

variable "max_search_page_size" {
  description = "Maximum number of references a caller may request per page of search results"
  type        = number
  default     = 100

  validation {
    condition     = var.max_search_page_size >= 20 && var.max_search_page_size <= 10000
    error_message = "max_search_page_size must be between 20 (the default page size) and 10000 (the result window)."
  }
}

variable "expire_pending_enhancements_batch_size" {
  description = "Maximum number of stale pending enhancements expired and replaced by a single run of the expire_pending_enhancements job"
  type        = number
  default     = 10000
}

variable "search_enhancement_scan_page_size" {
  description = "References scanned per page when collecting a search-based enhancement request"
  type        = number
  default     = 10000
}

variable "es_aggregation_max_buckets" {
  description = "Maximum buckets returned per Elasticsearch terms aggregation."
  type        = number
  default     = 1000
}

variable "es_timeout_seconds" {
  description = "Request timeout for the Elasticsearch client in seconds"
  type        = number
  default     = 30
}

variable "es_max_retries" {
  description = "Maximum retries per Elasticsearch request. Zero disables retries, including retry on timeout."
  type        = number
  default     = 5
}

variable "es_migrator_reindex_polling_interval" {
  description = "How frequently to poll the reindexing task when migrating indices"
  type        = number
  default     = 5 * 60 # 5min

}

variable "prod_servicebus_is_premium" {
  description = "Temporary flag to upgrade production Service Bus to Premium for OpenAlex ingestion."
  type        = bool
  default     = true
}

variable "servicebus_capacity" {
  description = "Messaging units for Premium Service Bus. Must be 1, 2, 4, 8, or 16 and >= servicebus_partitions. Ignored for Standard."
  type        = number
  default     = 2

  validation {
    condition     = contains([1, 2, 4, 8, 16], var.servicebus_capacity)
    error_message = "Capacity must be 1, 2, 4, 8, or 16 messaging units."
  }
}

variable "servicebus_partitions" {
  description = "Number of partitions for Premium Service Bus. Must be 1, 2, or 4 and <= servicebus_capacity. Ignored for Standard."
  type        = number
  default     = 2

  validation {
    condition     = contains([1, 2, 4], var.servicebus_partitions)
    error_message = "Partitions must be 1, 2, or 4."
  }
}

variable "message_lock_renewal_duration" {
  description = "Duration to renew message locks for in seconds"
  type        = number
  default     = 12 * 60 * 60 # 12 hours
}

variable "trusted_unique_identifier_types" {
  description = "External identifier types that are certain to be unique. Used for shortcutting deduplication."
  type        = list(string)
  default     = []
}

variable "dedup_assessment_recording" {
  description = "Overrides for deduplication assessment evidence retention: evidence_sample_rate_bits and near_miss_margin. Unset keys take the application defaults."
  type        = map(number)
  default     = {}
}

variable "allowed_import_domains" {
  description = "Allowed domain suffixes for import storage URLs. Empty list disables the check."
  type        = list(string)
  default     = ["blob.core.windows.net"]
}

variable "otel_instrument_sql" {
  description = "Whether to enable OpenTelemetry auto-instrumentation for SQL operations"
  type        = bool
  default     = false
}

variable "otel_instrument_elasticsearch" {
  description = "Whether to enable OpenTelemetry auto-instrumentation for Elasticsearch operations"
  type        = bool
  default     = false
}

variable "otel_instrument_taskiq" {
  description = "Whether to enable OpenTelemetry auto-instrumentation for TaskIQ operations"
  type        = bool
  default     = false
}

variable "es_slowlog_warn_threshold" {
  description = "Elasticsearch slowlog warn threshold"
  type        = string
  default     = null
}

variable "es_slowlog_info_threshold" {
  description = "Elasticsearch slowlog info threshold"
  type        = string
  default     = null
}

variable "alert_email_recipients" {
  description = "List of email addresses to receive alerts"
  type        = list(string)
  default     = []
}

variable "alert_slack_webhook_url" {
  description = "Slack webhook URL for alerts (optional)"
  type        = string
  default     = ""
  sensitive   = true
}

variable "ci_slack_webhook_url" {
  description = "Slack webhook URL for deploy notifications"
  type        = string
  sensitive   = true
}

variable "sentry_auth_token" {
  description = "Sentry internal integration token. Needed in every workspace, including temporary ones, as the Sentry provider checks it on every plan."
  type        = string
  sensitive   = true
}

variable "sentry_organization" {
  description = "Slug of the Sentry organisation"
  type        = string
  default     = "destiny-evidence"
}

variable "sentry_project" {
  description = "Slug of the Sentry project, created in destiny-shared-infra"
  type        = string
  default     = "destiny-repository"
}

variable "sentry_slack_workspace_name" {
  description = "Name of the Slack workspace connected to Sentry through the Slack integration"
  type        = string
  default     = null
}

variable "sentry_alert_slack_channel" {
  description = "Slack channel for this environment's Sentry alerts. id is the channel ID shown in Slack's channel details."
  type = object({
    id   = string
    name = string
  })
  default = null
}
