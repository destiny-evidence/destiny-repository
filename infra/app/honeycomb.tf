resource "honeycombio_environment" "this" {
  name = var.environment
}

resource "honeycombio_api_key" "this" {
  name           = "${var.app_name}-${var.environment}-ingest-api-key"
  environment_id = honeycombio_environment.this.id
  type           = "ingest"

  permissions {
    create_datasets = true
  }
}

data "honeycombio_query_specification" "error_logs" {
  calculation {
    op = "COUNT"
  }

  filter {
    column = "service.name"
    op     = "in"
    # The app appends the environment to APP_NAME; the database migrator's name is fixed in code.
    value = join(",", [
      local.name,
      "${var.app_name}-task-${var.environment}",
      "${var.app_name}-scheduled-job-${var.environment}",
      local.database_migrator_name,
      "${local.es_index_migrator_name}-${var.environment}",
    ])
  }

  filter {
    column = "severity"
    op     = "in"
    value  = "error,critical"
  }

  time_range = 3600
}

resource "honeycombio_trigger" "error_burst" {
  count = local.env.alerts_enabled ? 1 : 0

  name        = "${local.name} error burst"
  description = "Fallback for Sentry: more than 100 error logs from destiny-repository in an hour."

  query_json = data.honeycombio_query_specification.error_logs.json
  frequency  = 900

  threshold {
    op    = ">"
    value = 100
  }

  recipient {
    type   = "slack"
    target = local.env.honeycomb_alert_slack_channel
  }
}
