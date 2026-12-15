# The DIAL EKS deployment uses the upstream AWS provider build.
FROM --platform=$BUILDPLATFORM golang:1.27.5-alpine3.25@sha256:116c17d8c68fa18fe4d06e6701246279c4640780f2b45d91282fa33b3bc8e3b1 AS source
WORKDIR /src
# Kubernetes Cluster Autoscaler 1.35.3
ADD --checksum=sha256:d153ebf9931113f2c322460f1a3ee8499521571ec9729f5164ab34c0facf3c98 https://codeload.github.com/kubernetes/autoscaler/tar.gz/59c62cc6d66b0125ab45746cc668b9a70896ff99 /tmp/source.tar.gz
RUN tar -xzf /tmp/source.tar.gz --strip-components=2 autoscaler-59c62cc6d66b0125ab45746cc668b9a70896ff99/cluster-autoscaler
ENV CGO_ENABLED=0 GOTOOLCHAIN=local
RUN --mount=type=cache,id=dial-phase1-mod,target=/go/pkg/mod \
    go get golang.org/x/net@v0.62.0 \
      google.golang.org/grpc@v1.83.2
# Go 1.27 vet checks the two upstream AddPrefix formatting calls in scale-down.
# The wrapper already appends the original error.
RUN sed -i \
    -e 's/custom resource usage")/custom resource usage: ", node.Name)/' \
    -e 's/failed to get node %v custom resources: %v"/failed to get node %v custom resources: "/' \
    core/scaledown/resource/limits.go

FROM source AS test
RUN --mount=type=cache,id=dial-phase1-mod,target=/go/pkg/mod \
    --mount=type=cache,id=dial-phase1-build,target=/root/.cache/go-build \
    go test -p 2 -tags aws -mod=readonly ./cloudprovider/aws/... ./cloudprovider/builder ./core/...
FROM source AS builder
ARG TARGETARCH
RUN --mount=type=cache,id=dial-phase1-mod,target=/go/pkg/mod \
    --mount=type=cache,id=dial-phase1-build,target=/root/.cache/go-build \
    GOOS=linux GOARCH=$TARGETARCH go build -p 2 -tags aws -mod=readonly -trimpath \
      -ldflags="-s -w" -o /out/cluster-autoscaler .
FROM gcr.io/distroless/static-debian13:nonroot@sha256:89e00a7e78df216bcbf495e7f43135f03ddbd3e98024a4104731872d6c8cf3c6
COPY --from=builder /out/cluster-autoscaler /cluster-autoscaler
WORKDIR /
USER 65532
CMD ["/cluster-autoscaler"]
