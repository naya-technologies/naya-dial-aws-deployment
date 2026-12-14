FROM --platform=$BUILDPLATFORM golang:1.27.5-alpine3.25@sha256:116c17d8c68fa18fe4d06e6701246279c4640780f2b45d91282fa33b3bc8e3b1 AS builder
WORKDIR /src
# Keep the controller API version used by the chart. Refresh the Go dependencies in the binary.
ADD --checksum=sha256:6804edf9bb3fc4a53fa5328346836ea60a1e54da9f23a6b6a842be15829918b5 https://codeload.github.com/kubernetes-sigs/aws-load-balancer-controller/tar.gz/refs/tags/v2.14.1 /tmp/source.tar.gz
RUN tar -xzf /tmp/source.tar.gz --strip-components=1
ARG TARGETARCH
ENV GOOS=linux GOARCH=$TARGETARCH CGO_ENABLED=0
RUN go get golang.org/x/net@v0.62.0 golang.org/x/text@v0.43.0 && \
    go build -mod=readonly -buildmode=pie -trimpath -tags 'osusergo,netgo,static_build' \
    -ldflags '-s -w -X sigs.k8s.io/aws-load-balancer-controller/pkg/version.GitVersion=v2.14.1 -X sigs.k8s.io/aws-load-balancer-controller/pkg/version.GitCommit=584e3fbbd09d567f6bca1053d2d41f08574f64ba' \
    -o /out/controller main.go

FROM gcr.io/distroless/base-debian13:nonroot@sha256:b3ad66008b92865440cee1e6b792346619808497651ae660567e41b99a59514e
COPY --from=builder /out/controller /controller
USER 65532
ENTRYPOINT ["/controller"]
