# The CLIENT CERTIFICATE GATE (ADR-0063): the managed CA's hostname associations, and the
# client certificates this zone issues.
#
# TWO OBJECTS, ONE DERIVATION. `local.mtls_host_list` (locals.tf) is the every-surface list —
# it is also what `waf.tf`'s `block` rule reads — so the name is associated with the CA here and
# refused there without a certificate, and the two cannot disagree about which names are gated.
#
# WHY THE ASSOCIATION ALONE GATES NOTHING (this is the failure mode that shapes everything
# else): uploading/associating a CA only tells Cloudflare to ASK for a client certificate. What
# REFUSES a request without one is the WAF `block` in `waf.tf` (`not
# cf.tls_client_auth.cert_verified`), and if that rule is deleted or a certificate expires
# unrenewed, the name answers the internet with nothing but the app's own login in front of it.
# That is why `scripts/checks/gate.py`'s `public_surface` asserts the pair exists and is
# ordered above the skip, and why the probe in `docs/edge-debugging.md` fetches each gated name
# WITHOUT a certificate and expects a refusal.
#
# NO `mtls_certificate_id`: omitting it associates the hostnames with the account's ACTIVE
# CLOUDFLARE-MANAGED CA, which is the only kind this plan can use — a CA you upload (BYOCA)
# is an Enterprise feature, recorded in ADR-0063 fact 1. WHO is admitted is not decided by
# that CA, though: the account's CA set is dashboard-widenable, so `waf.tf` pins the SHA-256
# fingerprint of every certificate issued HERE (`device[*].fingerprint_sha256`) and refuses
# anything else, including a certificate from another CA the account happens to trust.
# ONE-WAY: the provider warns that this object "cannot be destroyed from Terraform" — an apply
# that removes a hostname here, or the row that put it here, leaves the association standing in
# the API. Removing one is a dashboard/API action (`PUT …/certificate_authorities/
# hostname_associations` with the shorter list), which is also the only way to make a gated name
# answer again — so the rollback in README.md names it, rather than implying a plan can do it.
resource "cloudflare_certificate_authorities_hostname_associations" "mtls" {
  count = length(local.mtls_host_list) > 0 ? 1 : 0

  zone_id   = var.zone_id
  hostnames = local.mtls_host_list
}

# One certificate per DEVICE, issued from a CSR committed in `client-certs/` (ADR-0063 D4).
# The private key is generated where the certificate is installed from and never enters this
# repo or the state — the CSR and the issued chain are public, and `client-certs/README.md` is
# the three commands that produce them. An empty `client-certs/*.csr` set is legal and means
# "no device enrolled yet": the association above then publishes a name nobody can enter,
# which is why the cutover in README.md opens DNS only AFTER a certificate has been installed.
resource "cloudflare_client_certificate" "device" {
  for_each = {
    for path in fileset("${path.module}/client-certs", "*.csr") :
    trimsuffix(basename(path), ".csr") => path
  }

  zone_id = var.zone_id
  csr     = file("${path.module}/client-certs/${each.value}")
  # A decade, and that is the decision rather than a default: a phone cannot renew itself, the
  # issuer has no ACME for client certificates, and an expiry date nobody watches is how this
  # door becomes a locked one. The date is readable in `terraform output` and in the plan.
  # Losing a device is a REVOCATION (which frees the zone's 100-certificate quota slot at
  # once), and the procedure is in `docs/agents/commands.md`.
  validity_days = 3650
}
