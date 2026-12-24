# Gary's Network Map (plain-language cheat sheet)

Last updated: Dec 25, 2026. No passwords or login links are in this file, on purpose.

## 1. The three computers

| Name | What it is | Home address | Tailscale address | What lives on it |
|---|---|---|---|---|
| **QNAP NAS** ("garysnas") | The storage box that is always on | 192.168.1.176 | 100.109.104.49 | EPG dashboard, HughsGolf (live + sandbox), Nginx Proxy Manager, Health Monitor, Grafana, the guide database, the Plex files share |
| **Mac mini** ("garys-mac-mini") | The recorder and helper machine | 192.168.1.208 | 100.94.51.75 | Recorder, GarysHomeMon ("Home Control"), the DuckDNS updater, auto-deploy, ffmpeg checks |
| **MacBook** | Browser only | 192.168.1.189 | not on Tailscale | nothing |
| **iPhone** | Phone | (changes) | 100.64.9.83 | Tailscale app (must be switched ON when away from home) |

## 2. How do I open the EPG dashboard?

| Where you are | Address to use |
|---|---|
| At home, any device | `http://192.168.1.176:5001/epg-web` |
| Anywhere (home or away), Tailscale ON | `http://100.109.104.49:5001/epg-web` |
| Away from home, no Tailscale | `https://epg.garysepg.duckdns.org/epg-web` (asks for the "Family" login) |
| At home on Wi-Fi, using the .duckdns.org name | **does not work** (the Orbi router cannot loop a public name back inside). Use one of the first two rows. |

Use the **Tailscale or home address for Apple TV / AirPlay and VOD**. The Apple TV cannot get through the proxy login.

## 3. What is Tailscale and what is it not?

- A private tunnel between YOUR devices only (Mac mini, QNAP, iPhone), signed in with your Google account (Tailscale has no password of its own).
- It does **not** change the router, the proxy, or the public websites.
- Other people (the HughsGolf golfers) cannot use it. They use the public names below.

## 3a. The public websites (through the router and the proxy)

All of these start at the DuckDNS name `garysepg` (the Mac mini keeps it current). The router sends outside traffic to the QNAP, where **Nginx Proxy Manager** (the "front door") passes it to the right place.

| Public name | Goes to | Login at the front door |
|---|---|---|
| `epg.garysepg.duckdns.org` | QNAP :5001 (the dashboard, at /epg-web) | Family |
| `health.garysepg.duckdns.org` | Health Monitor (inside the QNAP) | Family |
| `grafana.garysepg.duckdns.org` | Grafana (inside the QNAP) | Family (Grafana also has its own login) |
| `homemon.garysepg.duckdns.org` | Mac mini :8442 (Home Control) | HomeMon (must match the app's own login) |
| `hughsgolf.garysepg.duckdns.org` | QNAP :8445 (live golf site) | none here (every golfer has their own login) |
| `sandbox.garysepg.duckdns.org` | QNAP :8446 (golf test site) | none here |

The older golf names (`hughsgolf.duckdns.org:8445`, `hughsgolf-sandbox`) still work through old router rules until those are cleaned up (see "Still to do").

## 4. Router (Orbi) forwards

| Outside port | Goes to | For |
|---|---|---|
| 80 | QNAP 80 | the front door (website certificates and web traffic) |
| 443 | QNAP 8450 | the front door, secure web traffic |
| 51820 | QNAP | WireGuard VPN |
| 500, 4500, 1701 | QNAP | L2TP VPN |
| 8445, 8443, 8446 | QNAP | OLD HughsGolf rules, still to be deleted |

The front door's admin page is `http://192.168.1.176:81`, home only. It is never forwarded.

## 5. If something stops working

| Problem | First thing to try |
|---|---|
| Dashboard will not open at home | Use `http://192.168.1.176:5001/epg-web`. If that fails too, the dashboard on the QNAP is down (the QNAP restarts it on boot; the Mac mini's deploy restarts it for a minute). |
| The .duckdns.org name will not open on Wi-Fi | Expected. Use the home or Tailscale address. |
| The .duckdns.org name will not open on cellular | Front door or router problem. Check that the QNAP is on, then the proxy container. A 502 means the thing behind the front door moved or stopped. |
| Tailscale address will not open | Is the Tailscale app on and connected on that device? `tailscale status` on the Mac mini should list garysnas. |
| Away from home and nothing works | Check Tailscale on the iPhone first. |
| Recorder not connected bar (red) | Mac mini: is it unlocked after a restart? FileVault waits for a password at the keyboard. |

## 6. Still to do (from the notes)

- Tell the HughsGolf golfers the new address (`hughsgolf.garysepg.duckdns.org`).
- Then delete the old Orbi rules for 8445, 8443 and 8446.
- Clear the DuckDNS domain in the HughsGolf site's settings.
- Last, delete the old DuckDNS entries `garyshomemon`, `hughsgolf` and `hughsgolf-sandbox`.
- Optional: an Orbi address reservation so the Mac mini always keeps 192.168.1.208.

## 7. Logins (names only)

- **Family**: front-door login shared by EPG, Health and Grafana.
- **HomeMon**: front-door login for Home Control, kept the same as the app's own login.
- **Front door admin**: its own account at `http://192.168.1.176:81`.
- **HughsGolf**: each golfer has their own.
- **Tailscale**: your Google account.
- **Adult password**: set inside the dashboard only.
