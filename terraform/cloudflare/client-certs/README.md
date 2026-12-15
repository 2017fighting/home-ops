# One CSR per device, committed; the private key never comes here (ADR-0063 D4).
#
# WHY THE CSR IS PUBLIC AND THE KEY IS NOT: a Certificate Signing Request contains the public
# half plus the subject — it is what the CA signs, and Terraform hands it to
# `cloudflare_client_certificate` (`../mtls.tf`). The key that pairs with it is generated on the
# machine the certificate is installed FROM and stays there; for a phone, that is the operator's
# laptop, which then exports a `.p12` and imports it into the app (an iPhone cannot generate a
# keypair for a website). Nothing in git or in the Terraform state is a credential.
#
# The three commands, run from the repo root, for the device `iphone-13-mini` (the subject is
# free-form — there is no `Common Name` selector here, so the certificate is admitted by its
# SHA-256 fingerprint (`waf.tf` derives the set from these CSRs), not by what it is called):
#
#   openssl req -new -newkey rsa:2048 -nodes \
#     -keyout ~/.config/mtls/iphone-13-mini.key \
#     -out terraform/cloudflare/client-certs/iphone-13-mini.csr \
#     -subj "/CN=iphone-13-mini/O=homelab"
#
#   mise run tf-cloudflare-apply          # issues the certificate for every *.csr present
#
#   terraform -chdir=terraform/cloudflare output -raw mtls_client_certificates \
#     | jq -r '."iphone-13-mini"' > ~/.config/mtls/iphone-13-mini.crt
#   openssl pkcs12 -export -legacy \
#     -inkey ~/.config/mtls/iphone-13-mini.key \
#     -in    ~/.config/mtls/iphone-13-mini.crt \
#     -out   ~/.config/mtls/iphone-13-mini.p12
#
# then import the `.p12` in the app: Bitwarden (iOS 2026.4.1+) asks for it when you set the
# self-hosted server URL; Immich asks for it under "SSL client certificate [EXPERIMENTAL]",
# BEFORE the first login.
#
# A LOST DEVICE takes TWO halves, and neither alone is a revocation: revoke the certificate in the
# dashboard (`SSL/TLS › Client Certificates` — the provider has no revoke attribute), which frees
# its quota slot immediately, AND delete the CSR here so the next apply drops its fingerprint from
# the admitted set. The zone allows 100 active certificates and no increase.
