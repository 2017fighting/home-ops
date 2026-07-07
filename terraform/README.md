# terraform/

Provisions the 3 Talos VMs on Proxmox VE and bootstraps the cluster.

## Layout
- `versions.tf` — provider pins (bpg/proxmox, siderolabs/talos).
- `variables.tf` — inputs (cluster, PVE, network, node map, sizing).
- `main.tf` — the resources: cluster secrets → machine config → 3 VMs → apply config → bootstrap → kubeconfig.
- `outputs.tf` — kubeconfig / talosconfig.
- `terraform.tfvars.example` — template; copy to `terraform.tfvars` (gitignored) and fill.

## Run
```bash
cp terraform.tfvars.example terraform.tfvars   # then edit (or the real .tfvars is already on disk)
terraform init
terraform plan                                 # sanity-check what gets created
terraform apply                                # creates VMs 110/111/112 + bootstraps Talos
```

## Notes
- PVE token lives in `terraform.tfvars` (gitignored). Never commit it.
- VMs boot from the Talos metal ISO (`local` storage), then `talos_machine_configuration_apply`
  installs Talos to `local` (dir-backed, fast for etcd) and reboots. GPU/nvidia arrives later via
  `talosctl upgrade` to an Image Factory schematic (see ADR-0001 area + plan).
- TODO before apply: confirm `control_plane_vip` (ARP'd on ens18), `gateway`, `dns_servers`, `install_disk`.
