output "kubeconfig" {
  description = "kubeconfig for the new cluster (sensitive — write to ~/.kube/config)"
  value       = talos_cluster_kubeconfig.this.kubeconfig_raw
  sensitive   = true
}

output "node_ips" {
  value = var.nodes
}
