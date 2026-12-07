variable "region" {
  description = "AWS region for the lab."
  type        = string
  default     = "us-east-1"
}

variable "github_owner" {
  description = "GitHub account that owns the app repositories."
  type        = string
  default     = "avkExplorer"
}

variable "apps" {
  description = "Apps whose `lab` GitHub environment may assume a deploy role."
  type        = list(string)
  default     = ["hello"]
}

variable "account_id" {
  type        = string
  description = "The only AWS account this stack may touch (passed by `avk aws`; not stored in the repo)."
}
