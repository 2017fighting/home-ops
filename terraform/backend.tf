# Remote state + locking (ADR-0011). One authoritative copy, no per-machine file:
# the default workspace maps to the `key` below, and `use_lockfile` takes an R2
# conditional write on `<key>.tflock`, so two machines cannot apply at once.
#
# Credentials: the s3 backend reads only the AWS-standard pair, but those exist
# nowhere except inside this repo — the root .envrc (direnv) maps them from the
# TF_BACKEND_* pair in the chezmoi-managed ~/.config/tfbackend/env (not global,
# never in git; there is no terraform.tfvars any more). `endpoints` is written
# explicitly rather than relying on AWS_ENDPOINT_URL, so the backend cannot be
# silently retargeted by an unrelated variable in the shell.
terraform {
  backend "s3" {
    bucket = "home-ops-tfstate"
    key    = "terraform/terraform.tfstate"
    region = "auto"

    endpoints = {
      s3 = "https://5f53ad3c8be24cd8ab64dc0fea85c9bc.r2.cloudflarestorage.com"
    }

    # R2 is not AWS: skip the credential/region/account probes that would
    # otherwise make `terraform init` reach for the AWS control plane.
    skip_credentials_validation = true
    skip_region_validation      = true
    skip_requesting_account_id  = true
    skip_metadata_api_check     = true
    use_path_style              = true
    use_lockfile                = true
  }
}
