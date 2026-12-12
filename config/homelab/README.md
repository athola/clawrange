# Homelab certificates and private settings

The directory is mounted read-only into the workflows container. Everything
in it except this README is gitignored.

- **Kuma CA.** Put the CA certificate that signs Uptime Kuma's TLS here (the
  Pi's root CA, a `.pem` or `.crt` file) and set
  `HOMELAB_CA_CERT=/config/homelab/<file>` in `.env`. Public certificates
  only: never put a private key here.
- **Private HA settings.** Real entity ids do not belong in the committed
  profile. Put them in `ha-local.yaml` and set
  `HOMELAB_HA_LOCAL=/config/homelab/ha-local.yaml`. The file may hold only
  `ignore_entities` and `actions` (same format as the profile's
  `homelab.home_assistant`), both added to the profile's lists, and
  `kev_reviewed`: CVE ids you have checked against the running RouterOS,
  which the report and `/net` count without listing and which never alert.
  Optionally `attention_entity`: an HA sensor whose `items` attribute lists
  `{text, level}` items, shown under "Needs attention" in `/home` and the
  daily report. Also optionally `todo_lists`: which `todo.*` entity the
  `/todo` and `/shop` chat commands use, for example
  `{todo: todo.<your_list>, shop: todo.shopping_list}`. Upgrade clawrange
  before you add either key, because an older build ignores the whole file.
  A file that is missing or invalid is ignored as a whole: none of its
  actions are allowed, and `/healthz/homelab` reports `ha_local_file`.
