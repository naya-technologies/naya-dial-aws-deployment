FROM --platform=$BUILDPLATFORM golang:1.27.5-alpine3.25@sha256:116c17d8c68fa18fe4d06e6701246279c4640780f2b45d91282fa33b3bc8e3b1 AS build
WORKDIR /src
ARG TARGETARCH
ENV GOOS=linux GOARCH=$TARGETARCH CGO_ENABLED=0

# Rebuild the daemon with the patched archive dependency.
FROM build AS daemon
ADD --checksum=sha256:7912de3a25c79658ce09e48fdc54da27b46d4c118b7d1290b90c0b2e6b932c45 https://codeload.github.com/moby/buildkit/tar.gz/refs/tags/v0.35.2 /tmp/buildkit.tar.gz
RUN tar -xzf /tmp/buildkit.tar.gz --strip-components=1 && \
    go mod edit -require=github.com/moby/go-archive@v0.3.0 && \
    go build -mod=mod -trimpath -tags 'osusergo netgo static_build seccomp grpcnotrace' \
    -ldflags '-s -w -X github.com/moby/buildkit/version.Version=v0.35.2 -X github.com/moby/buildkit/version.Revision=44bd8481ac316b532d5514834d7796cfcd1f4ec6 -X github.com/moby/buildkit/version.Package=github.com/moby/buildkit' \
    -o /out/buildkitd ./cmd/buildkitd

# BuildKit runs these four CNI tools as separate executables.
FROM build AS network
ADD --checksum=sha256:15a36f0a88e90704126d2d523a9704c4cab2439a4a19c9ac23961b31c2a311c6 https://codeload.github.com/containernetworking/plugins/tar.gz/refs/tags/v1.10.0 /tmp/plugins.tar.gz
RUN tar -xzf /tmp/plugins.tar.gz --strip-components=1 && \
    go mod edit -require=golang.org/x/net@v0.62.0 && \
    for plugin in main/bridge meta/firewall ipam/host-local main/loopback; do \
        go build -mod=mod -trimpath \
            -ldflags '-s -w -X github.com/containernetworking/plugins/pkg/utils/buildversion.BuildVersion=v1.10.0' \
            -o "/out/buildkit-cni-${plugin##*/}" "./plugins/$plugin" || exit 1; \
    done

FROM build AS tools
ADD --chmod=755 --checksum=sha256:84da88622bbfa6dcccf52262ef52e81847ff5831190be71fdc7db1358bd199a4 https://github.com/opencontainers/runc/releases/download/v1.6.0/runc.amd64 /out/buildkit-runc
COPY --from=daemon /out/ /out/
COPY --from=network /out/ /out/

FROM build AS rootlesskit
ADD --checksum=sha256:1a0a0f65c557f0a4af408e2843b9d6ffbef7a14b31b97e8a0d1c42a8339a736a https://github.com/rootless-containers/rootlesskit/releases/download/v3.4.0/rootlesskit-x86_64.tar.gz /tmp/rootless.tar.gz
RUN tar -xzf /tmp/rootless.tar.gz rootlesskit

FROM moby/buildkit:v0.35.2@sha256:8733a13224e377fe2559853a728b8fe73f07aa810a159bfd8120b0e83750c483 AS root
RUN apk upgrade --no-cache
COPY --from=tools /out/ /usr/bin/

FROM moby/buildkit:v0.35.2-rootless@sha256:83f3a1e84f8265f38f0713eaabf30c5b1426a47a6a259fa67ef6eda60e6b0f90 AS rootless
USER root
RUN apk upgrade --no-cache
COPY --from=tools /out/ /usr/bin/
COPY --from=rootlesskit /src/rootlesskit /usr/bin/rootlesskit
USER 1000:1000
