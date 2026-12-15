# Runtime images

These Dockerfiles build the DIAL variants of upstream dependencies. The installer and charts select images separately. Building a local candidate does not update a deployment.

From the repository root, use a Linux amd64 builder with enough disk for Go and Rust compilation. The commands below create local tags only.

```sh
for component in alb-controller cluster-autoscaler grafana influxdb vector; do
  docker build --platform linux/amd64 --tag "dial-local/$component:test" "images/$component"
done

docker buildx build --platform linux/amd64 --target test --output type=cacheonly images/cluster-autoscaler
for suite in test-serving test-net-istio; do
  docker buildx build --platform linux/amd64 --target "$suite" --output type=cacheonly images/knative
done
for component in knative-activator knative-autoscaler knative-controller knative-queue-proxy knative-webhook net-istio-controller net-istio-webhook; do
  docker build --platform linux/amd64 --target "$component" --tag "dial-local/$component:test" images/knative
done

for mode in root rootless; do
  docker build --platform linux/amd64 --target "$mode" --tag "dial-local/buildkit-$mode:test" images/buildkit
done
```

| Image | Checks before promotion |
| --- | --- |
| ALB controller | Confirm the chart's controller version and arguments, then test ingress reconciliation in an isolated cluster. |
| BuildKit | Exercise both modes with Deployment Manager. Check buildctl, buildkitd, the CNI tools and runc. The rootless variant must run as UID 1000. |
| Cluster Autoscaler | The EKS image builds only the AWS provider. Keep its minor version aligned with Kubernetes. Check discovery tags, scale-up and scale-down on the dynamic group, and that core and system nodes remain untouched. |
| Knative Serving and net-istio | The test targets run on the builder architecture. Check all seven final Linux amd64 images, their entrypoints and queue proxy forwarding. In an isolated cluster, verify CRD compatibility, admission, route creation, private visibility, scale-to-zero and reactivation. Validate each intermediate minor version before upgrading an existing cluster. |
| Grafana | Check provisioned dashboards with InfluxDB. The bundled Tempo plugin is intentionally absent. Do not use this variant with Tempo data sources. |
| InfluxDB | Test schema upgrade on a disposable data copy, Flux queries, retention, restart and restore. The server uses a native amd64 Flux library. |
| Vector | Validate the target Vector configuration and test event delivery to the analytics service. |

Record the resulting image digest and scan it before promotion. Source and base image pins do not freeze Alpine package indexes. Repeat the scan on each distinct output.
