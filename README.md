# mikrotik-vedirect-exporter

Victron solar charger → USB port of a MikroTik router → Prometheus → Grafana.

If a remote site already has a MikroTik router with a USB port, you do not need a
Raspberry Pi, a Cerbo GX or an ESP32 next to the charger. The router serves the
charger's VE.Direct port over TCP and this exporter reads it from wherever your
Prometheus runs.

![Dashboard overview](docs/overview.png)

```
Victron MPPT ──VE.Direct──> USB cable ──> MikroTik (tcp/9999) ──network──> exporter ──> Prometheus ──> Grafana
```

- Live values every second: battery, panels, charge state, errors, yield.
- 30 days of daily history, all-time extremes, temperature and charge settings,
  read from the charger's own memory. You see the last month right after the
  first connection.
- One Python file, standard library only (Python 3.11+).
- Read-only: the only command it ever sends to the charger is *Get*. A test checks that.
- Ready-made Grafana dashboard.

The pictures show simulated data.

## Tested with

| | |
|---|---|
| Charger | BlueSolar MPPT 100/50 rev3, firmware 1.64 |
| Cable | VE.Direct to USB cable with a Prolific PL2303 chip (`067b:2303`) |
| RouterOS | 7.24.7 |

Other BlueSolar and SmartSolar MPPT chargers speak the same protocol and should
work, but I have not tried them. Battery monitors (BMV, SmartShunt) and inverters
have different fields and are not supported. Reports are welcome.

## Try it without hardware

```sh
docker compose -f demo/compose.yml up --build
```

Open <http://localhost:3000>. The demo has a simulated charger and two days of
made-up history. `docker compose -f demo/compose.yml down -v` removes it.

## Setup

### 1. Router

Plug the cable into the router and find its port with `/port print` (`usb2` below).
Replace `192.0.2.10` with the address of the machine that runs the exporter.

```routeros
# RouterOS puts a serial console on a new USB port, which blocks it
/system console set [find port=usb2] disabled=yes

/port set [find name=usb2] baud-rate=19200 data-bits=8 parity=none stop-bits=1 flow-control=none

/port remote-access add port=usb2 protocol=tcp-server ip-port=9999 remote-addresses=192.0.2.10
```

> [!WARNING]
> This TCP port has no password and no encryption, and VE.Direct also accepts
> commands that **change the charger's settings**. Whoever can reach the port can
> set a wrong charge voltage and ruin the battery. Always set `remote-addresses`,
> never expose the port to the internet, and use a VPN between sites.

> [!NOTE]
> Many cheap VE.Direct cables have no galvanic isolation. The router and the
> charger often share the battery, so check your grounding, or use an isolated
> cable or a USB isolator.

### 2. Exporter

Copy [`config.example.json`](config.example.json) to `/etc/vedirect-exporter.json` and edit it:

| Key | Default | Meaning |
|---|---|---|
| `listen` | `127.0.0.1` | address of the `/metrics` page |
| `port` | `9437` | its port |
| `devices[].host`, `port` | required | the router and its `ip-port` |
| `devices[].name` | `host` | label `name`, the site in the dashboard |
| `devices[].instance` | `host` | label `instance` |
| `devices[].dark_volts` | `20` | panel voltage below which it is night, see [Days](#days) |

With systemd:

```sh
sudo install -m 755 vedirect_exporter.py /usr/local/bin/
sudo install -m 644 systemd/vedirect-exporter.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now vedirect-exporter
curl -s localhost:9437/metrics | grep victron_up
```

Or with Docker (set `"listen": "0.0.0.0"` in the config, and `TZ` to your time zone):

```sh
docker build -t vedirect-exporter .
docker run -d --name vedirect-exporter --restart unless-stopped \
  -e TZ=Europe/Bratislava -p 127.0.0.1:9437:9437 \
  -v /etc/vedirect-exporter.json:/etc/vedirect-exporter.json:ro vedirect-exporter
```

### 3. Prometheus

```yaml
scrape_configs:
  - job_name: victron
    scrape_interval: 30s
    honor_labels: true
    static_configs:
      - targets: ["127.0.0.1:9437"]
```

### 4. Grafana

Import [`grafana/dashboard.json`](grafana/dashboard.json) (Dashboards → New → Import)
and pick your Prometheus data source. *Low battery* at the top draws a line in the
voltage chart: 23 V suits a 24 V lead-acid battery, so change it for 12 V, 48 V or lithium.

![Battery voltage and charge state](docs/battery.png)

![30 days of history from the charger](docs/history.png)

## Metrics

All of them carry the labels `instance` and `name`.

| Metric | Meaning |
|---|---|
| `victron_up` | 1 = a valid frame in the last 60 s; when 0, the values below are not exported |
| `victron_info` | labels `model`, `firmware`, `serial` |
| `victron_battery_voltage_volts`, `victron_battery_current_amperes` | battery |
| `victron_panel_voltage_volts`, `victron_panel_current_amperes`, `victron_panel_power_watts` | panels |
| `victron_load_on`, `victron_load_current_amperes` | load output, on models that have it |
| `victron_charge_state` | 0 off, 2 fault, 3 bulk, 4 absorption, 5 float, 7 equalisation |
| `victron_mppt_mode` | 0 off, 1 voltage or current limited, 2 tracking |
| `victron_error_code`, `victron_off_reason` | 0 = none |
| `victron_charger_temperature_celsius` | internal temperature |
| `victron_yield_total_kwh`, `victron_yield_today_kwh`, `victron_yield_yesterday_kwh` | yield as the charger counts it |
| `victron_power_max_today_watts`, `victron_power_max_yesterday_watts` | peak power as the charger counts it |
| `victron_day_*{day="0".."30"}` | daily history, `day="0"` is today: yield, peak power, voltages, current, minutes per charge stage, error |
| `victron_total_*` | extremes and the last four errors since the history was last cleared |
| `victron_setting_*` | absorption, float and equalisation voltage, maximum charge current |
| `victron_frames_total`, `victron_bad_frames_total`, `victron_connects_total`, `victron_register_errors_total` | health of the link |

### Days

The charger starts a new day after dark, not at midnight. In the evening its
"yesterday" is therefore still today. `victron_yield_today_kwh` and the other
`today`/`yesterday` metrics are passed on as they are. `victron_day_*` is mapped to
calendar days in the exporter's time zone: after noon, a running day whose panel
voltage has stayed below `dark_volts` counts as tomorrow's.

## Troubleshooting

- **`victron_up 0`**: the program logs the reason (`journalctl -u vedirect-exporter`).
- **Connection refused**: check `/port remote-access print` and that `remote-addresses` is the address the router really sees.
- **Connects, but `no valid frame`**: the serial console still holds the port, the baud rate is not 19200, or another client is connected. A second client can connect to the RouterOS port but gets no data, so stop the exporter before you test with `nc`.
- **Garbage right after connecting**: normal. RouterOS first sends hundreds of kilobytes of repeated old data and the exporter skips it.

## Development

```sh
python3 -m unittest discover -s tests
```

`demo/simulator.py` is a fake charger behind a fake RouterOS port. The tests and the demo both use it.

Protocol documents by Victron:
[VE.Direct text protocol](https://www.victronenergy.com/upload/documents/VE.Direct-Protocol-3.34.pdf),
[BlueSolar HEX protocol](https://www.victronenergy.com/upload/documents/BlueSolar-HEX-protocol.pdf).

## License

[MIT](LICENSE). This is an independent project, not affiliated with or endorsed by
Victron Energy or MikroTik. Their names are trademarks of their owners.
