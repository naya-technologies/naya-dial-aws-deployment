FROM grafana/grafana:13.4.0@sha256:39ea0b320e028714b493a24fe8b3fc6223bbced72c3af22016fa485e74c0d2f5
USER root
# DIAL provisions InfluxDB. Exclude the unused bundled Tempo data source.
RUN apk upgrade --no-cache && \
    test -f /usr/share/grafana/data/plugins-bundled/influxdb/plugin.json && \
    rm -r /usr/share/grafana/data/plugins-bundled/tempo
USER 472
