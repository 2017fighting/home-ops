# Remote state + locking, same R2 bucket as the PVE/Talos root but a DIFFERENT key
# (ADR-0011's backend, ADR-0020's split): an Access policy edit must not take the
# same state lock — or the same plan review — as a node re-provision.
#
# Credentials: the s3 backend reads only the AWS-standard pair, mapped by the repo
# root .envrc (direnv) from the chezmoi-managed ~/.config/tfbackend/env. Run this
# root from an interactive shell inside the checkout, exactly like terraform/.
terraform {
  backend "s3" {
    bucket = "home-ops-tfstate"
    key    = "terraform/cloudflare/terraform.tfstate"
    region = "auto"

    endpoints = {
      s3 = "https://5f53ad3c8be24cd8ab64dc0fea85c9bc.r2.cloudflarestorage.com"
    }

    skip_credentials_validation = true
    skip_region_validation      = true
    skip_requesting_account_id  = true
    skip_metadata_api_check     = true
    use_path_style              = true
    use_lockfile                = true
  }
}
