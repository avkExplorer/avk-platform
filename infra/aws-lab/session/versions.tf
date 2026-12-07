# Phase 9 session stack: applied by `avk aws up`, destroyed by `avk aws down`. Everything is tagged project=avk-lab.
# State lives in the bootstrap bucket (`-backend-config` is passed by the CLI, so no account id is written here).

terraform {
  required_version = "= 1.17.1"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.50"
    }
    cloudflare = {
      source  = "cloudflare/cloudflare"
      version = "= 5.28.1"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.7"
    }
  }

  backend "s3" {
    key          = "session/terraform.tfstate"
    use_lockfile = true
    encrypt      = true
  }
}

provider "aws" {
  region              = var.region
  allowed_account_ids = [var.account_id] # refuse any other account, whatever the credentials say

  default_tags {
    tags = {
      project = "avk-lab"
      app     = var.app
      managed = "terraform"
    }
  }
}

# Reads CLOUDFLARE_API_TOKEN from the environment. Used only for the ACM validation records and the lab CNAME.
provider "cloudflare" {}
