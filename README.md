# Configure Cisco C8000v over NETCONF (candidate datastore + confirmed commit)

A Containerlab demo. `configure_netconf.py` reads the devices in `hosts.yml` and
configures each one over NETCONF: interfaces (IPv4 address, `no shutdown`) and OSPF
(networks, passive interfaces). The change is committed with a 5-minute confirmed commit,
checked over SSH, and only then made permanent. If the check fails, the device rolls back.

## Lab topology

Defined in `c8000v.clab.yml`:

```
 c8000v (IOS-XE 17.16)                     iol1 (IOS 17.12)
 mgmt 172.20.20.2                          mgmt 172.20.20.3
 Gi2  10.0.0.1/30  ───────────────────────  Et0/1 10.0.0.2/30
 Lo0  1.1.1.1/32                           Lo0   1.1.1.2/32
 Lo1  192.168.0.1/24                       Lo1   192.168.1.1/24
              └──────────── OSPF area 0 ────────────┘
```

The script configures only **c8000v**. iol1 is pre-configured as the OSPF neighbor and
advertises `192.168.1.1/32`.

## Requirements

- Containerlab lab running (`sudo containerlab deploy -t c8000v.clab.yml`)
- NETCONF enabled on the c8000v with the candidate datastore
  (`netconf-yang` and `netconf-yang feature candidate-datastore`)
- Python 3.12, virtual environment in `.venv`

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt   # ncclient, netmiko, pyyaml
```

## Usage

1. Edit `hosts.yml` (format below).
2. Run from the virtual environment:

   ```bash
   .venv/bin/python configure_netconf.py
   ```

3. Review the rendered payload in `rendered_config/<device>_conf.xml`
   (written before the script connects, so it's there even if the run fails).

Exit code is `0` when every device succeeded, `1` if any device failed.

### Example output

```
[c8000v] edit-config payload written to rendered_config/c8000v_conf.xml
[c8000v] connecting to 172.20.20.2:830
[c8000v] lock running, lock candidate
[c8000v] discard-changes (start from a clean candidate)
[c8000v] edit-config candidate
[c8000v] commit confirmed (rollback in 300s unless confirmed)
[c8000v] verify: waiting for FULL OSPF neighbor and routes ['192.168.1.1/32']

Neighbor ID     Pri   State           Dead Time   Address         Interface
1.1.1.2           1   FULL/DR         00:00:38    10.0.0.2        GigabitEthernet2
...
O        192.168.1.1 [110/2] via 10.0.0.2, 00:00:07, GigabitEthernet2
[c8000v] verify: OK
[c8000v] commit (confirm)
[c8000v] unlock candidate, unlock running
[c8000v] done
```

## hosts.yml format

```yaml
---
devices:
  - c8000v:                         # device name, used in logs and the rendered file name
      ip_address: 172.20.20.2       # management IP (NETCONF port 830, SSH port 22)
      username: admin
      password: admin
      interfaces:
        - name: GigabitEthernet 2   # '<type> <number>' with a space
          ip_address: 10.0.0.1/30
        - name: Loopback 0
          ip_address: 1.1.1.1/32
      ospf:
        process_id: 1
        passive_interfaces:
          - Loopback 0              # with or without the space
        networks:
          - network: 10.0.0.0/30    # converted to wildcard 0.0.0.3
            area: 0
      verify:
        routes:                     # must appear in 'show ip route ospf'
          - 192.168.1.1/32
```

Add more devices as more `- <name>:` items under `devices:`. They are configured one after
another; a failure on one does not stop the others.

## NETCONF workflow

For each device:

| # | Step | NETCONF operation | If it fails |
|---|------|-------------------|-------------|
| 1 | Render payload | (none) writes `rendered_config/<device>_conf.xml` | Nothing sent to the device |
| 2 | Connect | SSH port 830, check `:candidate` and `:confirmed-commit` | Stop |
| 3 | Lock running, then candidate | `<lock>` | Stop, any lock already taken is released |
| 4 | Clean candidate | `<discard-changes>` | Unlock, stop |
| 5 | Edit candidate | `<edit-config target=candidate>` | `<discard-changes>`, unlock |
| 6 | Commit confirmed, 5 min | `<commit><confirmed/><confirm-timeout>300</confirm-timeout></commit>` | `<discard-changes>`, unlock |
| 7 | Verify | SSH: `show ip ospf neighbor`, `show ip route ospf` (up to 180 s) | `<cancel-commit>` (immediate rollback), unlock |
| 8 | Confirm | `<commit>` | `<cancel-commit>`, unlock |
| 9 | Unlock candidate, then running | `<unlock>` | (always runs) |

Steps 6 to 8 are the confirmed-commit pattern: the first commit puts the change live with a
rollback timer, and the second, plain commit makes it permanent. If the NETCONF session
drops before step 8, the device rolls back on its own.

## Function relationship

```mermaid
flowchart TD
    main --> load_devices
    main --> configure

    configure --> build_config
    configure --> connect_netconf
    configure --> apply_change
    configure --> log

    build_config --> interfaces_xml
    build_config --> ospf_xml

    apply_change --> verify
    apply_change --> log

    verify --> ssh_connect
    verify --> log
```

Same tree as text, in call order:

```
main()
├── load_devices(hosts.yml)          -> [(name, host), ...]
└── configure(name, host)            # once per device
    ├── build_config(host)           -> <config> XML string
    │   ├── interfaces_xml(...)      # native <interface> block
    │   └── ospf_xml(...)            # native <router><router-ospf> block
    ├── (write rendered_config/<name>_conf.xml)
    ├── connect_netconf(host)        -> ncclient Manager (NETCONF session)
    └── with lock running + candidate:
        └── apply_change(name, host, m, config)
            ├── discard-changes, edit-config, commit confirmed
            ├── verify(name, host)
            │   └── ssh_connect(host) -> netmiko session (show commands)
            └── commit (confirm) | cancel-commit on failure
log(name, message) is used throughout for the "[device] ..." progress lines.
```

### Functions

| Function | Purpose |
|----------|---------|
| `main()` | Loops over all devices, catches per-device errors, returns the exit code |
| `load_devices(path)` | Reads `hosts.yml` and returns `(name, settings)` pairs |
| `configure(name, host)` | One device: render and save payload, connect, lock, `apply_change()`, unlock |
| `build_config(host)` | Builds the full `<config>` payload in the Cisco native model |
| `interfaces_xml(interfaces)` | Interface XML: IPv4 address/netmask and `no shutdown` |
| `ospf_xml(ospf)` | OSPF XML: process ID, network/wildcard/area, passive interfaces |
| `connect_netconf(host)` | Opens the NETCONF session and checks the needed capabilities |
| `apply_change(name, host, m, config)` | Edit, commit confirmed, verify, confirm, with rollback on failure |
| `verify(name, host)` | Polls OSPF neighbors and routes over SSH until they match `verify.routes` |
| `ssh_connect(host)` | Opens a netmiko SSH session for the show commands |
| `log(name, message)` | Prints a `[device] message` progress line |

### Settings (top of the script)

| Constant | Default | Meaning |
|----------|---------|---------|
| `CONFIRM_TIMEOUT` | `300` | Confirmed-commit rollback timer, in seconds |
| `VERIFY_WAIT` | `180` | How long to wait for OSPF and routes; must stay below `CONFIRM_TIMEOUT` |
| `VERIFY_INTERVAL` | `10` | Seconds between verification checks |
| `RENDERED_DIR` | `rendered_config/` | Where the rendered payloads are written |

## Notes on IOS-XE behaviour

- **Interface names need a space.** The native model keys interfaces by type and number
  (`<GigabitEthernet><name>2</name>`), so `hosts.yml` uses `GigabitEthernet 2`. A name
  without the space stops the script before anything is sent.
- **Interfaces and OSPF must use the same model.** OSPF `passive-interface` in the native
  model can only reference interfaces in the native model. Interfaces created through
  `ietf-interfaces` are not visible to it until committed, so the edit is rejected with
  `illegal reference ... passive-interface`.
- **Loopback routes are /32.** OSPF advertises loopbacks as host routes, so iol1's
  `Loopback1 192.168.1.1/24` appears on the c8000v as `192.168.1.1/32`.
- **Credentials are in plain text** in `hosts.yml` and `hostkey_verify` is off. That is
  fine for a lab; don't reuse this as-is for production devices.

## Reference

[Cisco IOS-XE 17.13 Programmability Configuration Guide: NETCONF Protocol](https://www.cisco.com/c/en/us/td/docs/ios-xml/ios/prog/configuration/1713/b_1713_programmability_cg/m_1713_prog_yang_netconf.html)
