data "sentry_project" "this" {
  count        = local.env.sentry_enabled ? 1 : 0
  organization = var.sentry_organization
  slug         = var.sentry_project
}

resource "sentry_key" "this" {
  count        = local.env.sentry_enabled ? 1 : 0
  organization = var.sentry_organization
  project      = data.sentry_project.this[0].slug
  name         = local.name
}

data "sentry_project_error_monitor" "this" {
  count        = local.env.sentry_enabled ? 1 : 0
  organization = var.sentry_organization
  project      = data.sentry_project.this[0].slug
}

data "sentry_organization_integration" "slack" {
  count        = local.sentry_alerts_enabled ? 1 : 0
  organization = var.sentry_organization
  provider_key = "slack"
  name         = var.sentry_slack_workspace_name
}

resource "sentry_alert" "slack" {
  count        = local.sentry_alerts_enabled ? 1 : 0
  organization = var.sentry_organization
  name         = "${local.name} new or regressed issue"
  environment  = var.environment
  monitor_ids  = [data.sentry_project_error_monitor.this[0].id]

  frequency_minutes = 30

  trigger_conditions = [
    { first_seen_event = {} },
    { regression_event = {} },
  ]

  action_filters = [
    {
      logic_type = "all"
      actions = [
        {
          slack = {
            integration_id = data.sentry_organization_integration.slack[0].id
            channel_id     = var.sentry_alert_slack_channel.id
            channel_name   = var.sentry_alert_slack_channel.name
            tags           = "environment,level"
          }
        }
      ]
    }
  ]
}

locals {
  sentry_alerts_enabled = local.env.sentry_enabled && var.sentry_alert_slack_channel != null

  sentry_secrets = local.env.sentry_enabled ? [
    {
      name  = "sentry-dsn"
      value = sentry_key.this[0].dsn["public"]
    },
  ] : []

  sentry_env_vars = local.env.sentry_enabled ? [
    {
      name        = "SENTRY_DSN"
      secret_name = "sentry-dsn"
    },
  ] : []
}
