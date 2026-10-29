terraform {
  # 1.7+ for `import` blocks (the wildcard DNS record is adopted, not recreated),
  # 1.15 matches the PVE root's floor.
  required_version = ">= 1.15.0"

  required_providers {
    cloudflare = {
      source  = "cloudflare/cloudflare"
      version = "~> 5.28"
    }
  }
}
