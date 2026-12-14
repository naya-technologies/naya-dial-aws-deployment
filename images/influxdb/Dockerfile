FROM golang:1.27.5-alpine3.25@sha256:8880bf9b77fb0f31eaf36b526f5a11eeaa808318e3d54468af6ec8771f2229fb AS go
WORKDIR /src

# Preserve the InfluxDB 2 API and the matching CLI. Update the libraries linked
# into each executable, including the configuration editor used by the entrypoint.
FROM go AS cli
ADD --checksum=sha256:5a16c3866640518339a31fe03a25c341f6f9ae5c2fbd149c5bc47e95e6e9e8b9 https://codeload.github.com/influxdata/influx-cli/tar.gz/refs/tags/v2.9.1 /tmp/cli.tar.gz
RUN tar -xzf /tmp/cli.tar.gz --strip-components=1 && \
    go get golang.org/x/text@v0.43.0 && \
    CGO_ENABLED=0 go build -mod=readonly -trimpath -ldflags '-s -w -X main.version=2.9.1' -o /out/influx ./cmd/influx

FROM go AS dasel
ADD --checksum=sha256:7241a92414991211b5e58130bd4613c960d610f0255279ee5993654fd026e3cb https://codeload.github.com/TomWright/dasel/tar.gz/refs/tags/v3.10.1 /tmp/dasel.tar.gz
RUN tar -xzf /tmp/dasel.tar.gz --strip-components=1 && \
    go get golang.org/x/text@v0.43.0 && \
    CGO_ENABLED=0 go build -mod=readonly -trimpath -ldflags '-s -w -X github.com/tomwright/dasel/v3/internal.Version=v3.10.1' -o /out/dasel ./cmd/dasel

FROM go AS source
ADD --checksum=sha256:d0b98470c0cb0465defb30ded2f7e1883dbc10fb080f0ab3af9f33089da2f449 https://codeload.github.com/influxdata/influxdb/tar.gz/refs/tags/v2.10.3 /tmp/influxdb.tar.gz
RUN tar -xzf /tmp/influxdb.tar.gz --strip-components=1 && \
    go get github.com/klauspost/compress@v1.20.2 golang.org/x/net@v0.62.0 && \
    go mod download github.com/influxdata/flux && \
    cp -R "$(go list -m -f '{{.Dir}}' github.com/influxdata/flux)" /flux

# Build the same Flux library and embedded UI used by the upstream server.
FROM rust:1.91.1-alpine@sha256:d9f4b83fd097eaae5f9ace6d939e5a955dbbaa92804f9af4925f646cf9e46636 AS flux
RUN apk add --no-cache build-base
COPY --from=source /flux/ /flux/
WORKDIR /flux/libflux
RUN cargo build --locked --release --target x86_64-unknown-linux-musl && \
    cp target/x86_64-unknown-linux-musl/release/libflux.a /usr/local/lib/ && \
    cp "$(rustc --print target-libdir)/self-contained/libunwind.a" /usr/local/lib/

FROM source AS server
RUN apk add --no-cache build-base pkgconf
COPY --from=flux /usr/local/lib/libflux.a /usr/local/lib/libunwind.a /usr/local/lib/
RUN mkdir -p /usr/local/lib/pkgconfig && \
    printf '%s\n' 'Name: flux' 'Description: Flux C bindings' 'Version: 0.201.0' \
      'Cflags: -I/flux/libflux/include' 'Libs: -L/usr/local/lib -lflux -ldl -lpthread -lm' \
      > /usr/local/lib/pkgconfig/flux.pc
ADD --checksum=sha256:47f91c7d44de1ce56c02390fde14d13ca82060b3e74d018de8c1e4b86b27e264 https://raw.githubusercontent.com/influxdata/openapi/8b5f1bbb2cd388eb454dc9da19e3d2c4061cdf5f/contracts/oss.json static/data/swagger.json
ADD --checksum=sha256:5f713c66800ff818a15ab450b0004ae0c74e170c638d9001916e8324d57d17a9 https://github.com/influxdata/ui/releases/download/OSS-v2.10.0/build.tar.gz /tmp/ui.tar.gz
RUN tar -xzf /tmp/ui.tar.gz -C static/data && go generate ./static && \
    CGO_ENABLED=1 CGO_CFLAGS="-O2 -g -D_LARGEFILE64_SOURCE" go build -mod=readonly -trimpath \
    -tags assets,sqlite_foreign_keys,sqlite_json,flux_nosqlite,static_build,noasm \
    -ldflags "-s -w -X main.version=v2.10.3 -X main.commit=1f52cb7148ec -linkmode=external -extldflags '-static -Wl,-z,stack-size=8388608 -L/usr/local/lib -lunwind'" \
    -o /out/influxd ./cmd/influxd

FROM influxdb:2.10.3-alpine@sha256:3909a94bf3f243b0cd442f0bd716a702c453691f8e1232e47eb827c30c88dcae
RUN apk upgrade --no-cache
COPY --from=server /out/influxd /usr/local/bin/
COPY --from=cli /out/influx /usr/local/bin/
COPY --from=dasel /out/dasel /usr/local/bin/
