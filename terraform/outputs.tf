output "kubeconfig" {
  description = "kubeconfig for the new cluster (sensitive — write to ~/.kube/config)"
  value       = talos_cluster_kubeconfig.this.kubeconfig_raw
  sensitive   = true
}

output "node_ips" {
  value = var.nodes
}

output "talosconfig" {
  description = "Client config for the Talos machine API (sensitive — write to ~/.talos/config for talosctl). Built from talos_machine_secrets; wrap ca/crt/key into a TalosConfig context with the node IPs as endpoints."
  value       = talos_machine_secrets.this.client_configuration
  sensitive   = true
}

output "talos_schematic_id" {
  description = "Image Factory schematic id for Talos + the siderolabs/iscsi-tools system extension (used by pg-cluster iSCSI storage). Installer image: harbor.example.com:8443/talos/installer/<id>:v1.13.5"
  value       = "c9078f9419961640c712a8bf2bb9174933dfcf1da383fd8ea2b7dc21493f8bac"
}
