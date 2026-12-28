# TL-SG1024DE v2, build 20151221

This opt-in variant of the [Easy Smart backend](tplink.md) reads the old split statistics
tables. It rejects other hardware and firmware signatures. The standard driver stays the default.
Use a separate, persistent, private state directory for each switch. The web interface uses
plain HTTP and a single login. Isolate management traffic and avoid concurrent web sessions.
Use a Linux agent with a reliable path to the switch. Read the recovery notes below before enabling writes.

## Start with monitoring

Set `DEVICE_BACKEND=tplink`, `TPLINK_DRIVER=sg1024de-v2`, `TPLINK_HOST` and
`TPLINK_UPLINK` (the measured switch's physical port number, 1 through 24).
Choose a controller model with enough ports as in [deployment](deploy.md).
Set `TPLINK_READ_ONLY=1` and leave `TPLINK_APPLY=0`. Use the usual login variables or
point `TPLINK_LOGIN_FILE` at a private, read-only file containing the username and password on
separate lines. Use only one login method. Never add that file to a build context.

The agent polls every 30 seconds. UniFi gets link, speed, duplex, packet and error counters.
There is no per-port client discovery. Local samples include PVIDs, packet rates and error deltas.
The latest snapshot also records VLAN membership, IGMP snooping, loop prevention, mirror
settings and bandwidth limits. History rotates once at about 4 MB. Treat the entire
`STATE_DIR/sg1024de-v2` directory as sensitive, including backups and history.

## Optional traffic counters

The switch reports packets without lengths. To get real uplink octets, configure a directly
connected peer with read-only SNMPv3 access to IF-MIB. The peer must support authPriv,
64-bit octet counters, ifName, ifAlias, operational state, speed, errors and discards.
Install Net-SNMP's `snmpget` in the agent environment. For example, extend an existing local
agent image with this separate Dockerfile, using an empty build context apart from the Dockerfile.

```dockerfile
FROM dragoman:local
USER root
RUN apt-get update && apt-get install -y --no-install-recommends snmp && rm -rf /var/lib/apt/lists/*
USER 1000:1000
```

Mount a private directory containing Net-SNMP's `snmp.conf` read-only, readable by the agent.
Set `SNMPCONFPATH` to that directory. Configure the SNMPv3 user, protocols and passphrases there.
Set `TPLINK_PEER` to the peer's DNS name or IPv4 address, `TPLINK_PEER_INDEX` to its ifIndex
and `TPLINK_PEER_NAME` to its exact ifName. Optionally require `TPLINK_PEER_ALIAS`.
Check identity and speed before trusting counters. Peer transmit is switch receive and vice versa.
Peer errors and discards are kept separately in local samples.

To estimate access-port octets, also set `TPLINK_TRAFFIC_ESTIMATE=1`.
The only `TPLINK_TRAFFIC_METHOD` is `uplink`. The rolling window defaults to 300 seconds
(`TPLINK_TRAFFIC_WINDOW`, 60 to 1800). Each direction uses the corresponding ratio of
uplink byte and packet deltas. For example, access RX uses uplink TX. The agent bounds
increments by link speed, persists totals, and skips gaps, resets and speed transitions.
Missing peer samples suspend accumulation. The uplink never gets estimated counters.

UniFi displays estimates in the same fields as measured bytes. Traffic between access ports,
multicast replication and differences in packet size can skew both totals and rates.
Leave estimation off for accounting or where estimated values could be misleading.

## Write limits and recovery

Set `TPLINK_READ_ONLY=0` with `TPLINK_APPLY=0` to check configuration without sending changes.
Only enable `TPLINK_APPLY=1` after reviewing both configurations, taking a separate backup
and arranging independent local access. Recheck the controller's saved settings before restarting.
The first accepted configuration establishes a baseline without writing the switch.
Match PVIDs, enabled states, limits and manually forced switch speeds. Where the switch uses
autonegotiation, an initial fixed speed in a controller profile is recorded but not applied.
A subsequent explicit speed change is needed. Remove any mirror before establishing the baseline.

* Requires 802.1Q without aggregation. VLAN 1 must be untagged everywhere and native on the
  uplink. Every other VLAN must already exist, tagged only on the uplink, with untagged
  members matching its PVIDs. Use simple VLAN names of up to 16 letters, digits, underscores
  or hyphens. The driver preserves default VLAN membership. Changing PVID alone does not
  guarantee isolation. Verify forwarding independently.
* UniFi can change one access port at a time. Move the native VLAN separately from enable,
  speed, duplex and egress limits. Access profiles use the native network only, even when
  the controller offers all tagged networks. Custom trunks and VLAN creation are unsupported.
  The uplink and `TPLINK_PROTECT` ports are excluded from edits and mirror sessions.
* A mirror needs one enabled source and one enabled, disconnected destination. Remove the
  session before editing either port. Keep a monitor disconnected until setup completes.
* The agent checks the adopted controller and live configuration before editing. It saves a
  local binary backup, checks length and local read-back, verifies the change, then saves
  the **whole running configuration** to flash and reads it again. Keep other administrators
  out during this process. A backup length check cannot prove restorability.
* Recovery is best effort. Lost connectivity can prevent rollback. A failed transaction
  leaves `pending.json` and blocks further writes. Creating `pause` also blocks new edits.
  Forgetting or re-adopting a previously managed switch can set this flag. Stop writes,
  inspect the hardware and saved state, restore through the switch UI if necessary, then
  realign both sides. Archive the old baseline and pending marker privately before starting
  a fresh baseline. Remove the pause only after verification. Manage backup retention locally.

## Local operator

Run `python tplink_operator.py status` in the agent directory for the last sample.
Other commands preview a change against live settings. Place `--apply` before the command to
commit it with the same write gates and backup. Local edits are tracked separately from the
last controller intent. Avoid mixing local and controller edits of the same field.

| Command | Scope |
| --- | --- |
| `limit PORT RX TX` | Ingress and egress in kbit/s, zero clears a limit |
| `loop on` or `loop off` | Switch-wide loop prevention, including the uplink |
| `mirror SOURCE DEST` | Copy both directions to a free port |
| `clear-mirror` | Remove a single bidirectional local mirror |

Loop prevention is global and can affect protected ports. It is independent of UniFi STP.
Mirroring, loop prevention changes and ingress shaping still need hardware verification.

## Hardware coverage

The original implementation ran against a TL-SG1024DE v2, firmware 1.0.1 Build 20151221,
with UniFi Network. All 24 ports and traffic statistics appeared in the controller. Access
VLAN and PVID, administrative state, speed, duplex and egress limit changes were exercised
and restored on an idle port. The generalized driver in this tree was checked against the
hardware in read-only mode. Its write path and optional SNMP integration still need a full
hardware run. The controller version is omitted for privacy.
