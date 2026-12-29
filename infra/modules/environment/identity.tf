resource "azurerm_user_assigned_identity" "app" {
  name                = "${var.name_prefix}-${var.environment}-id"
  resource_group_name = var.resource_group_name
  location            = var.location
  tags                = var.tags
}

resource "azurerm_role_assignment" "app_secrets_user" {
  scope                = azurerm_key_vault.this.id
  role_definition_name = "Key Vault Secrets User"
  principal_id         = azurerm_user_assigned_identity.app.principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "app_blob_reader" {
  scope                = azurerm_storage_account.this.id
  role_definition_name = "Storage Blob Data Reader"
  principal_id         = azurerm_user_assigned_identity.app.principal_id
  principal_type       = "ServicePrincipal"
}

# The ingestion job has its own identity, so its storage write access stays off the public API.
resource "azurerm_user_assigned_identity" "ingestion" {
  name                = "${var.name_prefix}-${var.environment}-ingest-id"
  resource_group_name = var.resource_group_name
  location            = var.location
  tags                = var.tags
}

resource "azurerm_role_assignment" "ingestion_secrets_user" {
  scope                = azurerm_key_vault.this.id
  role_definition_name = "Key Vault Secrets User"
  principal_id         = azurerm_user_assigned_identity.ingestion.principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "ingestion_blob_reader" {
  scope                = azurerm_storage_account.this.id
  role_definition_name = "Storage Blob Data Reader"
  principal_id         = azurerm_user_assigned_identity.ingestion.principal_id
  principal_type       = "ServicePrincipal"
}

# The ingestion job lands raw files here.
resource "azurerm_role_assignment" "ingestion_data_contributor" {
  scope                = azurerm_storage_container.ingestion_data.id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = azurerm_user_assigned_identity.ingestion.principal_id
  principal_type       = "ServicePrincipal"
}

output "managed_identity_id" {
  description = "API managed identity resource ID."
  value       = azurerm_user_assigned_identity.app.id
}

output "managed_identity_client_id" {
  description = "API managed identity client ID."
  value       = azurerm_user_assigned_identity.app.client_id
}

output "managed_identity_principal_id" {
  description = "API managed identity principal (object) ID."
  value       = azurerm_user_assigned_identity.app.principal_id
}
