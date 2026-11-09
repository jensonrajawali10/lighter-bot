# Always-on hosts and outside alerting: options and prices (read 9 Nov 2026)

Source: a Sonnet research lane, 9 Nov 2026, from vendor pricing pages and APIs (URLs below). Prices are USD per
month before tax. Several vendor pages blocked automated reads; those cells are marked. A comparison, not a
recommendation to buy: the host choice and its cost are Jenson's.

Requirement: Python 3.12, two small bots (about 300-600 MB together, more with the dYdX client), 1 vCPU,
steady websockets, 10-20 GB disk, public IPv4. **Singapore region strongly preferred**: a server elsewhere
changes the IP location the venues see, and Jenson does not use VPNs or location masking.

## Hosts

| Host / plan | vCPU / RAM / disk | $/month | Singapore | Windows | Notes | Page |
|---|---|---|---|---|---|---|
| Vultr Regular vc2-1c-1gb | 1 / 1 GB / 25 GB | 5 | yes (API lists sgp) | licence billed extra, amount not found | 1 TB transfer | api.vultr.com/v2/plans (vultr.com/pricing returned 403) |
| Vultr Regular vc2-1c-2gb | 1 / 2 GB / 55 GB | 10 | yes | licence extra | 2 TB | same |
| Vultr High Frequency vhf-1c-2gb | 1 / 2 GB / 64 GB | 12 | yes | licence extra | 2 TB | api.vultr.com/v2/plans?type=vhf |
| DigitalOcean Basic 1 GiB | 1 / 1 GiB / 25 GiB | 6 | Singapore DC exists; per-plan availability not stated | no | IPv4 included | digitalocean.com/pricing/droplets |
| DigitalOcean Basic 2 GiB | 1 / 2 GiB / 50 GiB | 12 | as above | no | 2 TB | same |
| Akamai/Linode Nanode 1 GB | 1 / 1 GB / 25 GB | 5 (Global selector) | Singapore price unconfirmed | no | powered-off VMs still billed | akamai.com/cloud/pricing/cpu |
| Linode 2 GB | 1 / 2 GB / 50 GB | 12 | as above | no | | same |
| AWS Lightsail 1 GB | 2 / 1 GB / 40 GB | 7 (IPv4) / 5 (IPv6-only) | region ap-southeast-1 exists | Windows 14 | IPv6-only bundles risky if a venue is IPv4-only | aws.amazon.com/lightsail/pricing |
| AWS Lightsail 2 GB | 2 / 2 GB / 60 GB | 12 | yes | **Windows 22** | 3 TB | same |
| AWS Lightsail 4 GB | 2 / 4 GB / 80 GB | 24 | yes | **Windows 44** | 4 TB | same |
| Azure B2s, Southeast Asia | 2 / 4 GB | Linux ~38.5, Windows ~44.4 (730 h) | yes | licence included | disk and public IP billed extra | prices.azure.com retail API |
| Hetzner CPX12 Singapore | 1 / 2 GB / 40 GB | EUR 15.99 | yes | no | lower traffic allowance, reported 2026 price rises | hetzner.com/cloud-singapore |
| GCP e2-micro free tier | 2 shared / 1 GB | 0 | **no** (US regions only) | | fails the location requirement | cloud.google.com free tier docs |
| Oracle Always Free (A1 / E2.1.Micro) | up to 2 OCPU / 12 GB (A1) | 0 | only if Singapore is the home region | no | reclaimed when idle 7 days; capacity errors; not for unattended trading | docs.oracle.com Always Free |

Cheapest reasonable, Singapore, public IPv4:
- Linux 1 GB: Vultr $5, DigitalOcean $6, Lightsail $7. Tight once the dYdX client (grpc) is loaded.
- Linux 2 GB: Vultr $10, Lightsail / DigitalOcean / Linode $12.
- Windows 2 GB: Lightsail $22. Windows 4 GB: Lightsail $44 or Azure B2s about $44 plus disk and IP.

## Outside alerting

| Service | Free tier | Paid entry | Use here | Who can read |
|---|---|---|---|---|
| healthchecks.io | Hobbyist $0: 20 checks | Business $20/month | Dead-man switch: the bot pings `https://hc-ping.com/<uuid>`; silence past the grace time alerts by email / Telegram / ntfy; `<url>/fail` flags a failure at once; 5 pings/min/check | the operator, and anyone holding the UUID |
| Telegram Bot API | free | - | Push alerts to Jenson's phone (sendMessage; ~1 msg/s per chat) | Telegram (bot chats are not end-to-end encrypted) |
| ntfy.sh | free, no sign-up; topic name = password | $5-20/month reserved topics | Push alerts via the ntfy app | anyone who learns the topic |
| UptimeRobot | 50 monitors free; heartbeat on free not confirmed | $9-10/month | alternative dead-man switch | the operator |
| Better Stack | 10 monitors + heartbeats free, email/Slack | +$20/month | alternative | the operator |

## Caveats
- Unverified: Vultr's Windows licence fee, DigitalOcean's per-plan Singapore list, the GCP e2-small price.
- Lightsail's cheaper bundles are IPv6-only: confirm the venues accept IPv6 before using one.
- Oracle's free tier reclaims idle instances (two small websocket bots look idle) and is capacity-limited.
- Azure bills disk and public IP on top of the VM line.
- Alert URLs and topics act as passwords: keep them in `.env`, never in git or logs.
