# Runtime images

These Dockerfiles build the DIAL variants of upstream dependencies. The installer and charts select images separately. Building a local candidate does not update a deployment.

From the repository root, use a Linux amd64 builder with enough disk for Go and Rust compilation. The commands below create local tags only.

```sh
for component in alb-controller grafana influxdb vector; do
  docker build --platform linux/amd64 --tag "dial-local/$component:test" "images/$component"
done

for mode in root rootless; do
  docker build --platform linux/amd64 --target "$mode" --tag "dial-local/buildkit-$mode:test" images/buildkit
done
```

| Image | Checks before promotion |
| --- | --- |
| ALB controller | Confirm the chart's controller version and arguments, then test ingress reconciliation in an isolated cluster. |
| BuildKit | Exercise both modes with Deployment Manager. Check buildctl, buildkitd, the CNI tools and runc. The rootless variant must run as UID 1000. |
| Grafana | Check provisioned dashboards with InfluxDB. The bundled Tempo plugin is intentionally absent. Do not use this variant with Tempo data sources. |
| InfluxDB | Test schema upgrade on a disposable data copy, Flux queries, retention, restart and restore. The server uses a native amd64 Flux library. |
| Vector | Validate the target Vector configuration and test event delivery to the analytics service. |

Record the resulting image digest and scan it before promotion. Source and base image pins do not freeze Alpine package indexes. Repeat the scan on each distinct output.
