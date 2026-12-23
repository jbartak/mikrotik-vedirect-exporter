#!/bin/sh
# Waits until the demo's Grafana returns live and backfilled data.
url="http://localhost:${GRAFANA_PORT:-3000}/api/datasources/proxy/uid/demo-prometheus/api/v1/query"
for _ in $(seq 60); do
    live=$(curl -sG "$url" --data-urlencode 'query=victron_up == 1 and on() count(victron_day_yield_kwh) == 31')
    old=$(curl -sG "$url" --data-urlencode 'query=victron_battery_voltage_volts offset 1d')
    case "$live$old" in *'"value"'*'"value"'*) echo "live and historical data are there"; exit 0 ;; esac
    sleep 2
done
echo "no data: $live $old" >&2
exit 1
