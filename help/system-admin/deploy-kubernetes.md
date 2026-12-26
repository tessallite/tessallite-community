---
title: "Deploy on Kubernetes"
audience: system-admin
area: system-admin
updated: 2026-12-21
---

# Deploy on Kubernetes (Helm)

Both Community and Enterprise include an optional Helm chart. Kubernetes is not currently a supported runtime.

Use this guide to evaluate the chart in a test cluster. For offline installation on a single server with Docker Compose, see [Deploy Locally](deploy-local.md).

## What the chart deploys

The chart `tessallite-community` runs the **pre-built Community images** (it never builds
from source). It creates:

- Seven service **Deployments**: model-service, query-router, optimizer, scheduler,
  agent-service, gateway, and the frontend.
- A Postgres **StatefulSet** with a **PersistentVolumeClaim** (your data survives pod
  restarts; it uses the cluster's default StorageClass unless you set one).
- **Services**: most are internal (ClusterIP). The gateway is a **LoadBalancer** because
  BI/SQL clients need raw TCP on 5433 (JDBC) in addition to HTTP/XMLA on 8080.
- An optional **Ingress** for the UI and a default-deny **NetworkPolicy**.

## What you must provide

The chart has no insecure defaults — it refuses to render if a required value is missing.

| Value | Meaning |
|---|---|
| `secrets.postgresPassword` | Database password |
| `secrets.credentialEncryptionKey` | Fernet key (44-character urlsafe base64) that encrypts stored source credentials |
| `secrets.jwtSecretKey` | Session signing secret — must be **at least 32 characters** |
| `secrets.systemAdminPassword` | The first system administrator's password |
| `license.signedDocument` | Your signed Community licence JSON (the chart mounts it as a Secret) |

## Prepare the release images

On the administration host, use Bash, standard Unix utilities, Helm 3 and kubectl. Docker loads the offline archive. Secret generation requires OpenSSL and Python 3. Full verification requires host curl even when the cluster has its own curl image. Before loading images, provisioning or installing, run this check in Bash. Stop on any error.

```bash
(
  for tool in curl bash docker helm kubectl openssl python3 awk base64 cat chmod cut date dirname grep head sed seq sleep tr; do
    command -v "$tool" >/dev/null || { echo "Missing host command: $tool" >&2; exit 1; }
  done
)
```

Start in the root of a verified offline bundle. Read the actual image prefix and version from its `.env.example` and compare them with `registry`, `version` and the nine `images[].tag` entries in `MANIFEST.json`. Stop if they differ. Keep this shell open through cleanup.

```bash
export REGISTRY="$(sed -n 's/^TESSALLITE_REGISTRY=//p' .env.example)"
export TAG="$(sed -n 's/^TESSALLITE_VERSION=//p' .env.example)"
printf '%s\n' "${REGISTRY:?}" "${TAG:?}"
docker load < images/images.tar
```

For a remote cluster, push the restored images to a registry the nodes can pull from. If you mirror them, retain the service names and version, then set `export REGISTRY=registry.example.test/team` with your mirror prefix. The script passes `REGISTRY` and `TAG` to Helm as `global.registry` and `global.tag` for the seven applications. Its registry default is `ghcr.io/tessallite` even for a bundle built with another prefix.

Before installing from a mirror, work in a deployment copy of the extracted bundle. In `helm/tessallite-community/values.yaml`, replace the existing `image` under `postgres` with the complete reference printed by `printf '%s/postgres:%s\n' "$REGISTRY" "$TAG"`. Use the literal output in YAML. This sets both the PostgreSQL StatefulSet and the model-service runtime bootstrap container. The script has no PostgreSQL image flag. For the original registry, keep the bundled value.

The chart also needs the separate `curlimages/curl` image used by its startup checks and jobs. The offline archive includes a copy tagged with the bundle's registry prefix and version as `curl`. Allow the nodes to pull the exact version named in the chart, or push that copy to your registry and run the script with `HELPER_IMAGE` set to its full reference, including the `@sha256:` digest your registry reports.

## Choose one test cluster

For an existing test cluster, select its kubectl context and skip both GKE commands. For a local kind cluster, install kind and use the next example instead of pushing images. Run it immediately after loading the archive, with the original registry and unchanged PostgreSQL reference. In the deployment copy of `values.yaml`, set `global.imagePullPolicy` to `Never` and `services.gateway.serviceType` to `NodePort`. The pull policy applies only to application images.

```bash
kind create cluster --name tessallite-test
for service in model-service query-router optimizer scheduler agent-service gateway frontend postgres; do
  kind load docker-image --name tessallite-test "$REGISTRY/$service:$TAG"
done
```

Only for a new, chargeable Google Kubernetes Engine cluster, install and authenticate gcloud. Choose an unused cluster name, replace the example values below and record all three for cleanup. Confirm the project, zone and name before creating the cluster. The script enables the Container API and selects the new cluster.

```bash
export GKE_PROJECT=my-evaluation-project GKE_ZONE=us-west1-a GKE_CLUSTER=tessallite-eval
bash helm/deploy-kubernetes.sh gke-create
```

## Install and verify

Use a new namespace dedicated to this evaluation. Confirm the current context and check that the namespace is unused before proceeding. Place your signed `license.json` in the bundle root. The shipped `helm/deploy-kubernetes.sh` reads its generated `helm/k8s-secrets.env` and refuses to overwrite it.

```bash
export NAMESPACE=tessallite-eval
kubectl config current-context
kubectl get namespaces
bash helm/deploy-kubernetes.sh secrets
```

Stop on any error. Review the private file (mode 600) and confirm every value is present, including the 44-character encryption key. Then install and run the full check.

```bash
bash helm/deploy-kubernetes.sh install
SKIP_FUNCTIONAL_SMOKE=false bash helm/deploy-kubernetes.sh verify
```

Require a successful exit and `FUNCTIONAL GATE: PASS`. The script waits up to five minutes for pod readiness and normally runs `functional-smoke.sh`. With `SKIP_FUNCTIONAL_SMOKE=true`, a skip message and a successful exit establish readiness only. Functional verification remains outstanding until you run the full check above and see the pass message.

Use the printed port-forward command and open `http://localhost:3000` with the default chart settings. The frontend Service speaks HTTP on port 3000. For trusted external HTTPS, configure a TLS terminator. For chart ingress, set `ingress.enabled=true`, `ingress.host`, `ingress.tls.enabled=true` and `ingress.tls.secretName` in the deployment values before installation. Supply a matching certificate Secret in the namespace and an ingress controller that forwards the original protocol. Use the HTTPS hostname through that controller.

## Clean up only this evaluation

Confirm `kubectl config current-context` and the dedicated namespace again. Teardown deletes the entire namespace, including unrelated resources in it. Run only after confirming that everything there can be removed.

```bash
NAMESPACE="${NAMESPACE:?}" bash helm/deploy-kubernetes.sh teardown
```

On an existing cluster, stop here. For a kind cluster you created above, confirm the name and run `kind delete cluster --name tessallite-test`.

Only if you created the GKE cluster above, delete it to stop cluster charges. The script retains no creation history and deletes without prompting. Restore all three recorded exports if you changed shells. Inspect the following result and confirm the project, zone and name against your creation record before proceeding.

```bash
gcloud container clusters describe "${GKE_CLUSTER:?}" --project "${GKE_PROJECT:?}" --zone "${GKE_ZONE:?}"
```

After confirmation, delete only that cluster.

```bash
GKE_PROJECT="${GKE_PROJECT:?}" GKE_ZONE="${GKE_ZONE:?}" GKE_CLUSTER="${GKE_CLUSTER:?}" bash helm/deploy-kubernetes.sh gke-delete
```

## Common issues

- **A pod is `CrashLoopBackOff` right after install.** Check its logs with
  `kubectl -n "$NAMESPACE" logs <pod>`. The most common cause is a too-short
  `jwtSecretKey` (it must be at least 32 characters) or a missing required value.
- **The gateway Service stays `Pending`.** That is expected on a cluster with no load
  balancer (such as `kind`). Use a NodePort, or run on a managed cluster.
- **Pods can't pull images.** Check the seven application references, the separate PostgreSQL reference and the curl image against the registry or local node inventory.

## Related

- [Deploy on GCP](deploy-gcp.md)
- [Deploy Locally](deploy-local.md)
- [Configure Environment Variables](configure-environment-variables.md)
- [Teardown](teardown.md)

---

← [Deploy on GCP](deploy-gcp.md) | [Home](../index.md) | [Create a Tenant →](create-a-tenant.md)
