variable "region" {
  type    = string
  default = "us-east-1"
}

variable "app" {
  description = "App name (registered in platform.yaml)."
  type        = string
}

variable "image" {
  description = "Image reference by digest: ghcr.io/<owner>/<app>@sha256:... (already verified by `avk aws up`)."
  type        = string

  validation {
    condition     = can(regex("@sha256:[0-9a-f]{64}$", var.image))
    error_message = "The image must be pinned by digest, never by tag."
  }
}

variable "hostname" {
  description = "Public lab hostname, one level under the domain (free TLS coverage), e.g. lab-hello.avkaiexplorer.com."
  type        = string
}

variable "zone_id" {
  description = "Cloudflare zone id for the domain."
  type        = string
}

variable "container_port" {
  type    = number
  default = 8080
}

variable "health_path" {
  description = "Readiness path the load balancer checks."
  type        = string
  default     = "/readyz"
}

variable "app_env" {
  description = "Non-secret environment for the app container (lab placeholders for login and mail)."
  type        = map(string)
  default     = {}
}

variable "migrate_command" {
  description = "Command for the one-off migration task; empty list = the app has no migrations."
  type        = list(string)
  default     = []
}

variable "cpu" {
  type    = number
  default = 256
}

variable "memory" {
  type    = number
  default = 512
}

variable "db_name" {
  description = "Database and user name. Defaults to the app name with hyphens removed."
  type        = string
  default     = ""
}

variable "account_id" {
  type        = string
  description = "The only AWS account this stack may touch (passed by `avk aws`; not stored in the repo)."
}
