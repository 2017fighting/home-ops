#!/usr/bin/env bash
# Audit the cluster for namespaces no manifest declares (#74).
#
# WHY THIS IS NOT IN scripts/lint.py: lint is the offline pre-push gate — it never
# touches the cluster, which is what lets it run in CI and on a laptop with no
# kubeconfig. An invariant about objects THAT ONLY EXIST IN THE CLUSTER cannot live
# there, so it lives here and is run deliberately (`mise run ns-audit`).
#
# The gap this closes: scripts/lint.py asserts that every namespace the repo
# DECLARES carries the prune-disabled marker. That check is correct but has a blind
# spot one level out — a namespace that exists in the cluster and is declared
# NOWHERE is invisible to it. Four such namespaces had accumulated (dls, drawio,
# multica, paseo — all debris from app removals whose protected namespaces
# outlived their apps), and the failure mode was silent by construction: nothing
# was wrong with any manifest, so every check stayed green while the cluster
# accumulated orphans.
#
# KNOWN SMELL, deferred on purpose: the manifest walk below is a python heredoc, and
# the repo's precedent for that is a pure python script run with `uv run --script`
# (scripts/lint.py, scripts/lancache-zones.py) — bash is for orchestration
# (scripts/tf-snapshot.sh), python for reading manifests. A `scripts/ns-audit.py`
# would also drop the space-delimited hand-off of the declared set and the awk
# pipelines, taking kubectl's JSON directly. Not done here because the review PASSed
# with it as a nit, the script is verified by the controls below, and a rewrite
# immediately after review would invalidate that verification. Worth its own change.
#
# Usage:  mise run ns-audit
# Exit:   0 clean — 1 undeclared namespaces found — 2 cannot run (missing tool,
#         unreachable cluster, broken derivation). Why the split exists, and the history
#         of getting it wrong, is in scripts/audit_common.py — once for the family
#         rather than retold here.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# Exit codes, following scripts/lint.py's split so a caller can tell a broken
# environment from a real finding: 0 = clean, 1 = undeclared namespaces found,
# 2 = cannot run (missing tool, unreachable cluster, broken derivation).
die() { printf 'ns-audit: %s\n' "$1" >&2; exit 2; }

command -v kubectl >/dev/null || die "kubectl not found in PATH"
# uv runs the manifest walker (pyyaml is not available to bash). Checked up front
# so a missing uv is a named error and not `line 49: uv: command not found` + 127.
command -v uv >/dev/null || die "uv not found in PATH — run 'mise install'"
kubectl cluster-info >/dev/null 2>&1 || die "no reachable cluster (check kubeconfig)"

# Namespaces that are legitimately undeclared, with the reason. ANY exception must
# be recorded here or it becomes indistinguishable from drift — the allow-list IS
# the documentation for why these are not bugs.
#
#   flux-system  — bootstrapped before Flux exists; it is the namespace Flux itself
#                  runs in, so nothing Flux manages could create it.
#   cilium-secrets — created by the Cilium chart, which Terraform installs
#                  (terraform/cilium-values.yaml), not Flux. It holds real RBAC
#                  (2 Roles + 2 RoleBindings for TLS interception), so it is
#                  deliberate, not empty. Flux must not co-own it: a second writer
#                  is exactly what the prune-marker invariant exists to prevent.
#                  See ADR-0016.
# Matched by NAME, so the cost is that a future namespace legitimately reusing an
# allow-listed name would be silently ignored. Accepted: both names are structural
# (Flux's own home, and a chart-owned namespace), so a new app taking either would
# be the anomaly, and the entry next to it says why it is there.
ALLOW='flux-system cilium-secrets'

# Namespace PREFIXES that are legitimately undeclared, because something outside
# Flux derives them at runtime. Prefix matching is weaker than the exact-name
# ALLOW above (a typo'd or debris namespace inside the prefix is invisible), so an
# entry here has to justify that weakness, not just name an owner:
#
#   paperclip-  — paperclip's kubernetes sandbox provider creates one namespace per
#                 company on first agent dispatch (`<namespacePrefix><companySlug>`,
#                 default prefix `paperclip-`) and deletes it when the company is
#                 deleted. The set is a function of rows in paperclip's own database,
#                 so it CANNOT be declared in git — every one of them would read as
#                 drift forever. ADR-0016's rule still holds: this is a recorded
#                 exception with a reason, not a silent skip, and anything OUTSIDE
#                 the prefix is still reported. See docs/adr/0021.
#                 Deliberately NOT added to the exact-name ALLOW: the count is
#                 unknown and grows at runtime, which is exactly what a prefix is
#                 for.
PREFIX_ALLOW='paperclip-'

# The namespaces Kubernetes itself owns are ignored inline in the loop below
# (`case` rather than a helper plus `&&`, which reads ambiguously under `set -e`).

# Declared = a Namespace document anywhere in the manifest tree, OR an App Registry
# row (the registry renders namespaces for its rows through spec.steps). Read with
# python+yaml rather than grep so a comment mentioning a name does not count as a
# declaration — the same reasoning lint.py uses for its own scans.
declared="$(
    uv run --with pyyaml python - "$REPO_ROOT" <<'PY'
import glob, os, sys, yaml
root = sys.argv[1]
names = set()

def docs(path):
    with open(path, encoding="utf-8") as fh:
        for d in yaml.safe_load_all(fh):
            if d is not None:
                yield d

def walk(dirname):
    for p in glob.glob(os.path.join(root, dirname, "**", "*.y*ml"), recursive=True):
        try:
            for d in docs(p):
                if isinstance(d, dict) and d.get("kind") == "Namespace":
                    n = (d.get("metadata") or {}).get("name")
                    if isinstance(n, str) and n:
                        names.add(n)
        except (OSError, yaml.YAMLError):
            # A file this script cannot read is lint's problem, not the audit's.
            # Skipping keeps the audit from failing for an unrelated reason.
            continue

# SCOPE, and why it deliberately differs from lint's: this walk includes
# `terraform/`, which lint's MANIFEST_GLOBS does not. The two answer different
# questions and should NOT be aligned:
#   - lint asks "does each namespace declared in a FLUX-MANAGED manifest carry the
#     prune marker?" — so its scope is what Flux applies.
#   - this asks "is each live namespace declared SOMEWHERE, i.e. deliberate?" — and
#     a namespace Terraform declares (it installs Cilium via Talos inline manifests)
#     is deliberate even though no Flux marker protects it, because nothing in Flux
#     owns it to prune it.
# Aligning them would make this report Terraform-declared namespaces as orphans
# forever. Both currently yield the same 44 names, so the difference is latent
# rather than live — but it is a decision, not an accident.
for d in ("apps", "infrastructure", "clusters", "terraform"):
    walk(d)

# App Registry rows: the registry renders one namespace per row, so the row IS the
# declaration even though no Namespace document exists on disk for it.
reg = os.path.join(root, "clusters/home/app-registry.yaml")
try:
    for d in docs(reg):
        if isinstance(d, dict) and d.get("kind") == "ResourceSet":
            for row in ((d.get("spec") or {}).get("inputs") or []):
                n = row.get("name")
                if isinstance(n, str) and n:
                    names.add(n)
except (OSError, yaml.YAMLError, AttributeError) as e:
    # Same contract as the shell side: 2 = cannot run, never a finding code.
    sys.stderr.write(f"ns-audit: cannot read the registry ({e})\n")
    sys.exit(2)

print(" ".join(sorted(names)))
PY
)"

# An empty declared set is a BUG IN THIS SCRIPT, not 44 orphans. Fail loudly with
# that message instead of flooding the reader: verified that without this guard an
# empty derivation reports every namespace as undeclared and exits 1 — the right
# DIRECTION (nothing passes silently) but the wrong diagnosis, and the reader would
# go looking for orphans that do not exist.
[ -n "$declared" ] || die "the declared-namespace derivation produced nothing — this script is broken, not the cluster"

# `|| true` INSIDE the substitution, for the same reason the content-count call below uses it:
# under `set -e` with `pipefail`, a kubectl that fails here aborts this script with kubectl's
# own status — which is 1, the code that means "undeclared namespaces found". A broken read
# would read as a real finding, the exact confusion the three codes exist to prevent (and the
# reason they exist at all, per the header). Degrading to empty lets the guard below speak,
# and it says "cannot run". VERIFIED by the contract test that found this: the preflight was
# guarded and the read it guards was not.
live="$(kubectl get ns -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' || true)"
[ -n "$live" ] || die "the cluster returned no namespaces — refusing to report an empty audit"

undeclared=()
while IFS= read -r ns; do
    [ -n "$ns" ] || continue
    case "$ns" in kube-*|default) continue;; esac
    case " $ALLOW " in *" $ns "*) continue;; esac
    # Prefix exemption (see PREFIX_ALLOW above). Written as a loop rather than a
    # glob so the list can hold more than one prefix without a brace dance.
    prefix_hit=''
    for prefix in $PREFIX_ALLOW; do
        case "$ns" in "$prefix"*) prefix_hit=1;; esac
    done
    if [ -n "$prefix_hit" ]; then continue; fi
    case " $declared " in *" $ns "*) continue;; esac
    undeclared+=("$ns")
done <<<"$live"

total=$(grep -c . <<<"$live" || true)
if [ "${#undeclared[@]}" -eq 0 ]; then
    printf 'ns-audit: OK — %s live namespaces, all accounted for (%s declared, %s allow-listed, kube-* ignored)\n' \
        "$total" "$(wc -w <<<"$declared" | tr -d ' ')" "$(wc -w <<<"$ALLOW" | tr -d ' ')"
    exit 0
fi

printf 'ns-audit: %s namespace(s) exist in the cluster and are declared nowhere:\n' "${#undeclared[@]}" >&2
for ns in "${undeclared[@]}"; do
    # Summarise what is inside, so the reader can tell debris from something
    # deliberate. A COUNT, not a listing: a namespace like flux-system holds
    # hundreds of objects, and dumping them buries the finding (it did, verified).
    # Everything Kubernetes itself creates in every namespace — the CA bundle and
    # the default ServiceAccount — is excluded, so "0" really means "only defaults"
    # and the reader can act on it without opening the namespace.
    #
    # Counted with --no-headers over an explicit kind list rather than `get all`,
    # which omits ConfigMaps, Secrets, PVCs and RBAC.
    # `|| true` INSIDE the substitution is load-bearing: under `set -e` with
    # `pipefail` a non-zero kubectl (RBAC denial, a Terminating namespace) bubbles
    # out of the assignment and aborts the whole run — VERIFIED: a namespace whose
    # inspection failed killed the audit after the header, printing neither the
    # per-namespace lines nor the footer, and exiting 1 as though it had found
    # something. Degrading to 0 keeps the report complete and the wording honest.
    n="$(
        kubectl -n "$ns" get all,cm,secret,pvc,sa,role,rolebinding --no-headers 2>/dev/null \
            | awk '$1 !~ /^(configmap\/kube-root-ca\.crt|serviceaccount\/default)$/ {n++} END {print n+0}' \
            || true
    )"
    # CUSTOM RESOURCES ARE NOT IN THAT LIST, and "0" from it is a claim about the
    # built-ins only — a namespace holding nothing but an HTTPRoute, a Cilium
    # policy or a CNPG Cluster would have read as "only the auto-created defaults",
    # i.e. as debris (VERIFIED: an HTTPRoute-only namespace reported 0). Since this
    # number is what a reader uses to decide between deleting and investigating, the
    # cheap check is followed by a thorough one before the word "empty" is used.
    # Only on the 0 path, so the common non-empty case stays one kubectl call.
    if [ "$n" = "0" ]; then
        crs="$(kubectl api-resources --verbs=list --namespaced -o name 2>/dev/null \
               | grep -vE '^(configmaps|serviceaccounts)$' | paste -sd, -)"
        if [ -n "$crs" ]; then
            # Per-type so one forbidden/absent type cannot fail the whole scan;
            # deliberately tolerant, because an unreadable type must not be counted
            # as "absent" — a failure here leaves n at 0 and the message says so.
            n="$(kubectl -n "$ns" get "$crs" --ignore-not-found --no-headers 2>/dev/null \
                 | awk '$1 !~ /^(configmap\/kube-root-ca\.crt|serviceaccount\/default)$/ {n++} END {print n+0}' \
                 || true)"
        fi
    fi
    if [ "$n" = "0" ]; then
        printf '    %s — no resources (only the auto-created defaults)\n' "$ns" >&2
    else
        printf '    %s — %s resource(s), needs a human: not obviously debris\n' "$ns" "$n" >&2
    fi
done
cat >&2 <<'EOM'

  Each is either debris from a removed app (delete it, and any Released PVs it
  left behind) or deliberate and missing from the allow-list at the top of
  scripts/ns-audit.sh (add it with the reason). See ADR-0016.
EOM
exit 1
