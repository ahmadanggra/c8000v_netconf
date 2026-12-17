#!/usr/bin/env python3
"""Configure IOS-XE devices from hosts.yml over NETCONF using the candidate datastore.

Workflow per device:
    lock running > lock candidate > edit-config candidate > commit confirmed (5 min)
    > verify (OSPF neighbor FULL + expected routes) > commit (confirm) > unlock candidate & running

If verification fails, the confirmed commit is cancelled and the device rolls back.
"""
import ipaddress
import sys
import time
from pathlib import Path

import yaml
from ncclient import manager
from netmiko import ConnectHandler

HOSTS_FILE = Path(__file__).parent / "hosts.yml"
RENDERED_DIR = Path(__file__).parent / "rendered_config"  # <device>_conf.xml for review

CONFIRM_TIMEOUT = 300  # seconds: confirmed-commit rollback timer (5 minutes)
VERIFY_WAIT = 180      # seconds to wait for OSPF/routes; must be < CONFIRM_TIMEOUT
VERIFY_INTERVAL = 10

NATIVE_NS = "http://cisco.com/ns/yang/Cisco-IOS-XE-native"
OSPF_NS = "http://cisco.com/ns/yang/Cisco-IOS-XE-ospf"

def interfaces_xml(interfaces: list[dict]) -> str:
    """Build Cisco native-model XML for the interfaces: IPv4 address/netmask and 'no shutdown'.

    Names in hosts.yml must be '<type> <number>' with a space, e.g. 'GigabitEthernet 2',
    'Loopback 0': the native model keys interfaces by type, then number.
    'no shutdown' is sent as nc:operation="remove" on <shutdown/>, which does not fail
    if the interface is already up.
    """
    entries = ""
    for iface in interfaces:
        parts = iface["name"].split()
        if len(parts) != 2:
            raise ValueError(f"interface name {iface['name']!r} must be '<type> <number>', e.g. 'GigabitEthernet 2'")
        itype, number = parts
        net = ipaddress.ip_interface(iface["ip_address"])
        entries += f"""
      <{itype}>
        <name>{number}</name>
        <ip>
          <address>
            <primary>
              <address>{net.ip}</address>
              <mask>{net.netmask}</mask>
            </primary>
          </address>
        </ip>
        <shutdown xmlns:nc="urn:ietf:params:xml:ns:netconf:base:1.0" nc:operation="remove"/>
      </{itype}>"""
    return f"""
    <interface>{entries}
    </interface>"""


def ospf_xml(ospf: dict) -> str:
    """Build the OSPF router XML: process ID, network statements (prefix -> wildcard) and passive interfaces."""
    networks = ""
    for n in ospf.get("networks", []):
        net = ipaddress.ip_network(n["network"])
        networks += f"""
            <network>
              <ip>{net.network_address}</ip>
              <wildcard>{net.hostmask}</wildcard>
              <area>{n['area']}</area>
            </network>"""
    passive = ""
    for p in ospf.get("passive_interfaces", []):
        passive += f"<interface>{p.replace(' ', '')}</interface>"  # native leaf is 'Loopback0'
    if passive:
        passive = f"<passive-interface>{passive}</passive-interface>"
    return f"""
    <router>
      <router-ospf xmlns="{OSPF_NS}">
        <ospf>
          <process-id>
            <id>{ospf['process_id']}</id>{networks}
            {passive}
          </process-id>
        </ospf>
      </router-ospf>
    </router>"""


def build_config(host: dict) -> str:
    """Build the full <config> payload for edit-config from one host entry in hosts.yml.

    Interfaces and OSPF both use the Cisco native model, so they go in one edit and one
    commit (OSPF passive-interface must reference interfaces in the same model).
    """
    interfaces = interfaces_xml(host["interfaces"]) if host.get("interfaces") else ""
    ospf = ospf_xml(host["ospf"]) if host.get("ospf") else ""
    return f"""
<config>
  <native xmlns="{NATIVE_NS}">{interfaces}{ospf}
  </native>
</config>"""


def ssh_connect(host: dict) -> ConnectHandler:
    """Open an SSH (CLI) session to the device with netmiko, used for verification."""
    return ConnectHandler(
        device_type="cisco_xe",
        host=host["ip_address"],
        username=host["username"],
        password=host["password"],
    )


def verify(name: str, host: dict) -> None:
    """Run the CLAUDE.md checks over SSH; raise if no FULL neighbor or an expected route is missing.

    Polls until VERIFY_WAIT seconds, which must stay below CONFIRM_TIMEOUT.
    """
    expected = {str(ipaddress.ip_network(r)) for r in host.get("verify", {}).get("routes", [])}
    log(name, f"verify: waiting for FULL OSPF neighbor and routes {sorted(expected)}")
    with ssh_connect(host) as conn:
        deadline = time.monotonic() + VERIFY_WAIT
        while True:
            neighbors = conn.send_command("show ip ospf neighbor", use_textfsm=True)
            routes = conn.send_command("show ip route ospf", use_textfsm=True)
            neighbors = neighbors if isinstance(neighbors, list) else []
            routes = routes if isinstance(routes, list) else []
            full = [n for n in neighbors if n["state"].startswith("FULL")]
            have = {f"{r['network']}/{r['prefix_length']}" for r in routes}
            missing = expected - have
            if full and not missing:
                break
            if time.monotonic() > deadline:
                raise RuntimeError(
                    f"verification failed: FULL neighbors={[n['neighbor_id'] for n in full]}, "
                    f"missing routes={sorted(missing)}"
                )
            time.sleep(VERIFY_INTERVAL)

        print(conn.send_command("show ip ospf neighbor"))
        print(conn.send_command("show ip route ospf | begin Gateway"))
        log(name, "verify: OK")


def log(name: str, message: str) -> None:
    """Print a progress line prefixed with the device name, e.g. '[c8000v] lock running'."""
    print(f"[{name}] {message}")


def connect_netconf(host: dict) -> manager.Manager:
    """Open a NETCONF session (SSH, port 830) and check the device supports candidate + confirmed-commit."""
    m = manager.connect(
        host=host["ip_address"],
        port=host.get("port", 830),
        username=host["username"],
        password=host["password"],
        hostkey_verify=False,
        device_params={"name": "iosxe"},
        timeout=120,
    )
    capabilities = " ".join(m.server_capabilities)
    if ":candidate" not in capabilities:
        m.close_session()
        raise RuntimeError("candidate datastore not enabled (netconf-yang feature candidate-datastore)")
    if ":confirmed-commit" not in capabilities:
        m.close_session()
        raise RuntimeError("device does not support confirmed-commit")
    return m


def apply_change(name: str, host: dict, m: manager.Manager, config: str) -> None:
    """Edit the candidate, commit confirmed, verify, then confirm. Datastores must already be locked.

    - edit or commit confirmed fails -> discard the candidate (running is untouched)
    - verify or the confirming commit fails -> cancel-commit (device rolls back immediately)
    """
    log(name, "discard-changes (start from a clean candidate)")
    m.discard_changes()

    try:
        log(name, "edit-config candidate")
        m.edit_config(target="candidate", config=config)

        log(name, f"commit confirmed (rollback in {CONFIRM_TIMEOUT}s unless confirmed)")
        m.commit(confirmed=True, timeout=str(CONFIRM_TIMEOUT))
    except Exception:
        log(name, "failed before commit: discard-changes")
        m.discard_changes()
        raise

    try:
        verify(name, host)

        log(name, "commit (confirm)")
        m.commit()
    except Exception:
        log(name, "failed after commit confirmed: cancel-commit (rolling back)")
        m.cancel_commit()
        raise


def configure(name: str, host: dict) -> None:
    """Apply the hosts.yml config to one device.

    lock running > lock candidate > apply_change() > unlock candidate > unlock running.
    The locks are released even if apply_change() fails.
    """
    config = build_config(host)
    rendered = RENDERED_DIR / f"{name}_conf.xml"
    RENDERED_DIR.mkdir(exist_ok=True)
    rendered.write_text(config.strip() + "\n")
    log(name, f"edit-config payload written to {rendered.relative_to(HOSTS_FILE.parent)}")

    log(name, f"connecting to {host['ip_address']}:830")
    with connect_netconf(host) as m:
        log(name, "lock running, lock candidate")
        with m.locked(target="running"), m.locked(target="candidate"):
            apply_change(name, host, m, config)
        log(name, "unlock candidate, unlock running")

    log(name, "done")


def load_devices(path: Path) -> list[tuple[str, dict]]:
    """Read hosts.yml and return [(device name, device settings), ...].

    Expected format:
        devices:
          - c8000v:
              ip_address: ...
    """
    data = yaml.safe_load(path.read_text())
    devices = []
    for entry in data["devices"]:
        for name, host in entry.items():
            devices.append((name, host))
    return devices


def main() -> int:
    """Configure every device in hosts.yml; return exit code 1 if any device failed."""
    failed = []
    for name, host in load_devices(HOSTS_FILE):
        try:
            configure(name, host)
        except Exception as e:  # keep going with other hosts
            print(f"[{name}] FAILED: {e}", file=sys.stderr)
            failed.append(name)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
