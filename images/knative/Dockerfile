FROM --platform=$BUILDPLATFORM golang:1.27.5-alpine3.25@sha256:116c17d8c68fa18fe4d06e6701246279c4640780f2b45d91282fa33b3bc8e3b1 AS source
WORKDIR /src
ENV CGO_ENABLED=0 GOTOOLCHAIN=local
RUN mkdir -m 0555 /kodata

# Knative Serving 1.24.2
FROM source AS serving
ADD --checksum=sha256:9de8534305ef1414ec0821c6f489869752d68bb73af04f288f22a4b8c6df1975 https://codeload.github.com/knative/serving/tar.gz/70b75324d1d46d4efa28e31b9b5bd88eb0d8023e /tmp/source.tar.gz
RUN --mount=type=cache,id=dial-phase1-mod,target=/go/pkg/mod \
    tar -xzf /tmp/source.tar.gz --strip-components=1 && \
    go get golang.org/x/net@v0.62.0 github.com/klauspost/compress@v1.20.2 github.com/docker/cli@v29.2.0+incompatible

# Knative net-istio 1.24.1
FROM source AS net-istio
ADD --checksum=sha256:e71597513d4a2713c463031c4f390ee735b44f7e87fd0ce2bd495c390de04001 https://codeload.github.com/knative-extensions/net-istio/tar.gz/7459163a85270dbbc91b6325126cbcfc800521f8 /tmp/source.tar.gz
RUN --mount=type=cache,id=dial-phase1-mod,target=/go/pkg/mod \
    tar -xzf /tmp/source.tar.gz --strip-components=1 && \
    go get golang.org/x/net@v0.62.0

FROM serving AS test-serving
# Queue TestNoDeps starts a nested go list that also needs the patched module graph.
ENV GOFLAGS=-mod=readonly
RUN --mount=type=cache,id=dial-phase1-mod,target=/go/pkg/mod \
    --mount=type=cache,id=dial-phase1-build,target=/root/.cache/go-build \
    go test -p 2 ./pkg/activator/... ./pkg/autoscaler/... ./pkg/queue/... ./pkg/reconciler/revision/... ./pkg/webhook/...

FROM net-istio AS test-net-istio
RUN --mount=type=cache,id=dial-phase1-mod,target=/go/pkg/mod \
    --mount=type=cache,id=dial-phase1-build,target=/root/.cache/go-build \
    go test -p 2 -mod=readonly ./pkg/... ./cmd/...

FROM serving AS build-serving
ARG TARGETARCH
RUN --mount=type=cache,id=dial-phase1-mod,target=/go/pkg/mod \
    --mount=type=cache,id=dial-phase1-build,target=/root/.cache/go-build \
    GOOS=linux GOARCH=$TARGETARCH go build -p 2 -mod=readonly -trimpath -ldflags="-s -w" \
      -o /out/ ./cmd/activator ./cmd/autoscaler ./cmd/controller ./cmd/queue ./cmd/webhook

FROM net-istio AS build-net-istio
ARG TARGETARCH
RUN --mount=type=cache,id=dial-phase1-mod,target=/go/pkg/mod \
    --mount=type=cache,id=dial-phase1-build,target=/root/.cache/go-build \
    GOOS=linux GOARCH=$TARGETARCH go build -p 2 -mod=readonly -trimpath -ldflags="-s -w" \
      -o /out/ ./cmd/controller ./cmd/webhook

# Preserve the upstream ko image layout, static base and non-root identity.
FROM ghcr.io/wolfi-dev/static:alpine@sha256:5f38e4fb721e4b4fa64f73da63f3057797559a72108f9c9ba2f4d0f81f8a18b6 AS runtime
ENV PATH="${PATH}:/ko-app" KO_DATA_PATH=/var/run/ko
COPY --from=source /kodata /var/run/ko
USER 65532

FROM runtime AS knative-activator
COPY --from=build-serving /out/activator /ko-app/activator
ENTRYPOINT ["/ko-app/activator"]

FROM runtime AS knative-autoscaler
COPY --from=build-serving /out/autoscaler /ko-app/autoscaler
ENTRYPOINT ["/ko-app/autoscaler"]

FROM runtime AS knative-controller
COPY --from=build-serving /out/controller /ko-app/controller
ENTRYPOINT ["/ko-app/controller"]

FROM runtime AS knative-queue-proxy
COPY --from=build-serving /out/queue /ko-app/queue
ENTRYPOINT ["/ko-app/queue"]

FROM runtime AS knative-webhook
COPY --from=build-serving /out/webhook /ko-app/webhook
ENTRYPOINT ["/ko-app/webhook"]

FROM runtime AS net-istio-controller
COPY --from=build-net-istio /out/controller /ko-app/controller
ENTRYPOINT ["/ko-app/controller"]

FROM runtime AS net-istio-webhook
COPY --from=build-net-istio /out/webhook /ko-app/webhook
ENTRYPOINT ["/ko-app/webhook"]
