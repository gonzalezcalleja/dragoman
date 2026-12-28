"""Opt-in Easy Smart driver for the split tables on the TL-SG1024DE v2."""

import ast
import contextlib
import json
import logging
import os
import re
import subprocess
import tempfile
import time
from copy import deepcopy
from pathlib import Path
from urllib.parse import urlencode

import portcfg
import tplink
import tplink_traffic as traffic

log = logging.getLogger("dragoman.tplink_v2")
PORTS = range(1, 25)
SPEEDS = {None: 1, (10, False): 2, (10, True): 3, (100, False): 4, (100, True): 5, (1000, True): 6}
PAGES = tplink.READING | {
    ("GET", "/" + name + "Rpm.htm")
    for name in ("SystemInfo", "IgmpSnooping", "LoopPrevention", "PortMirror", "QosBandWidthControl")
}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


class LegacyWeb(tplink.Web):
    def _request(self, method, path, form=None):
        require((method, path) in PAGES, "unexpected request")
        if method == "POST":
            form = {key: form[key] for key in ("username", "password", "logon")}
        else:
            require(form is None, "unexpected form")
        return super()._request(method, path, form)

    def change(self, path, fields=None):
        require(self.writable, "writes disabled")
        return super()._request("GET" if fields is None else "POST", path, fields)

    writable = False


def save(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        try:
            f.write(data if isinstance(data, bytes) else json.dumps(data).encode())
            f.flush()
            os.fsync(f.fileno())
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def extract(page, pattern):
    m = re.search(pattern, page)
    require(m is not None, "missing switch field")
    return m[1]


def array(page, key):
    try:
        return ast.literal_eval(extract(page, r"var\s+" + key + r"\s*=\s*(\[[^\]]+\])"))
    except SyntaxError:
        raise ValueError("invalid switch array") from None


def members(text):
    ports = set()
    if text != "--":
        for part in text.split(","):
            start, *rest = map(int, part.split("-"))
            end = (rest or [start])[0]
            require(len(rest) <= 1 and 1 <= start <= end <= 24, "invalid membership")
            ports.update(range(start, end + 1))
    return sorted(ports)


def vlan_table(get):
    page, pv = get("Vlan8021QRpm.htm"), get("Vlan8021QPvidRpm.htm")
    require(re.search(r"portNum\s*=\s*24;", page), "unexpected port count")
    ids, names = array(page, "qVIDs"), array(page, "qVNames")
    pvid = array(pv, "PVIDs")
    require(len(pvid) == 25 and pvid[0] == 0 and len(ids) == len(names) == len(set(ids)), "invalid VLAN table")
    table = {
        "pvid": pvid[1:],
        "names": dict(zip(map(str, ids), names)),
        "dot1q": bool(re.search(r"qEnable\s*=\s*1;", page)),
        "lag": any(array(page, "pTrukIDs")) or any(array(pv, "pTrukIDs")),
    }
    for kind, key in (("tag", "qVTagMems"), ("plain", "qVUnTagMems")):
        groups = [members(x) for x in array(page, key + "_str")]
        masks = array(page, key + "_map")
        # Build 20151221 reports zero in the default untagged mask, but lists all ports.
        if (
            kind == "plain"
            and ids
            and ids[0] == 1
            and groups
            and groups[0] == list(PORTS)
            and masks
            and masks[0] == 0
        ):
            masks[0] = (1 << 24) - 1
        require(
            len(groups) == len(ids) and [sum(1 << (i - 1) for i in g) for g in groups] == masks,
            "VLAN masks disagree",
        )
        table[kind] = dict(zip(map(str, ids), groups))
    return table


def read_ports(get):
    page = get("PortStatisticsRpm.htm")
    blocks = [list(map(int, b.split())) for b in re.findall(r'var\s+tmp_info2?\s*=\s*"([0-9 ]+)"', page)]
    require(list(map(len, blocks)) == [96, 48], "invalid split statistics")
    data = blocks[0] + blocks[1]
    info = list(map(int, extract(get("PortSettingRpm.htm"), r'var\s+tmp_info\s*=\s*"([0-9 ]+)"').split()))
    require(len(info) == 144 and set(data[1::6]) <= {0, *tplink.SPEEDS}, "invalid port settings")
    settings = []
    for i in range(0, 144, 6):
        lag, on, speed, _, flow, _ = info[i : i + 6]
        require(on in (0, 1) and speed in SPEEDS.values() and flow in (0, 1), "invalid port")
        settings.append([on, speed, flow, lag])
    port = f"state:{info[1::6]} spd_act:{data[1::6]} spd_cfg:{info[2::6]}"
    counters = [n for i, n in enumerate(data) if i % 6 >= 2]
    return tplink.table(port, f"pkts:{counters}", 24), settings


def extra(get):
    page = get("PortMirrorRpm.htm")

    def num(pattern):
        return int(extract(page, pattern + r"\s*(\d+)"))

    def mask(pattern):
        value = num(pattern)
        return [i for i in PORTS if value & (1 << (i - 1))]

    dest = num(r"var mirroringport\s*=")
    active = bool(num(r"mirror_enabled_set.state.value\s*=(?!=)"))
    rates = list(
        map(int, extract(get("QosBandWidthControlRpm.htm"), r'var tmp_info\s*=\s*"([0-9,]+)"').split(","))
    )
    require(len(rates) == 72, "invalid bandwidth table")
    return {
        "loop": bool(int(extract(get("LoopPreventionRpm.htm"), r"loopfunction.value\s*=\s*([01])"))),
        "igmp": bool(
            int(
                extract(get("IgmpSnoopingRpm.htm"), r"function igmpSnoopingEnableInit\(\)\s*\{\s*if\s*\(\s*([01])")
            )
        ),
        "mirror": {"dest": dest if active else None, "rx": mask("var ingEnable ="), "tx": mask("var egrEnable =")},
        "limits": [rates[n : n + 2] for n in range(0, 72, 3)],
    }


def snapshot(get):
    info = get("SystemInfoRpm.htm").lower()
    require("tl-sg1024de 2.0" in info and "20151221" in info, "unexpected hardware or firmware")
    mac = extract(info, r"\b((?:[0-9a-f]{2}:){5}[0-9a-f]{2})\b")
    rows, ports = read_ports(get)
    return rows, dict(mac=mac, ports=ports, **vlan_table(get), **extra(get))


def layout(state, up):
    require(
        state["dot1q"] and not state["lag"] and not any(p[3] for p in state["ports"]),
        "requires 802.1Q without LAG",
    )
    require(
        state["plain"].get("1") == list(PORTS) and state["pvid"][up - 1] == 1, "unsupported native VLAN layout"
    )
    for vid, name in state["names"].items():
        require(
            1 <= int(vid) <= 4094 and re.fullmatch(r"[a-zA-Z0-9_-]{1,16}", name), "unsupported VLAN id or name"
        )
        require(state["tag"][vid] == ([] if vid == "1" else [up]), "unsupported tagged membership")
        if vid != "1":
            require(
                state["plain"][vid] == [i for i in PORTS if state["pvid"][i - 1] == int(vid)],
                "ambiguous access VLAN",
            )
    require(all(str(n) in state["names"] for n in state["pvid"]), "unknown PVID")


def intent(text, live, up):
    config, _ = portcfg.parse(text, 24)
    result = []
    fields = {}
    for line in text.split("\n"):
        k, sep, v = line.partition("=")
        k, v = k.strip(), v.strip()
        if sep and k.startswith(("switch.port.", "switch.vlan.")):
            require(k not in fields, "duplicate port field")
            fields[k] = v
    declared = {
        v
        for k, v in fields.items()
        if re.fullmatch(r"switch\.vlan\.[0-9]+\.id", k) and fields.get(k[:-2] + "status", "enabled") == "enabled"
    }
    require(set(live["names"]) <= declared, "missing VLAN definitions")
    for i in PORTS:
        p = config.ports[i]
        prefix = f"switch.port.{i}."
        mode = fields.get(prefix + "opmode")
        require(
            mode in ("switch", "mirror") and fields.get(prefix + "status", "enabled") in ("enabled", "disabled"),
            "incomplete port or unsupported mode",
        )
        require(
            fields.get(prefix + "autoneg", "enabled") in ("enabled", "disabled")
            and fields.get(prefix + "duplex", "enabled") in ("enabled", "disabled")
            and (fields.get(prefix + "autoneg") != "disabled" or p.speed)
            and p.speed in SPEEDS,
            "invalid speed",
        )
        require(
            fields.get(prefix + "egress_rate_limit_kbps", "0") == str(p.egress) and 0 <= p.egress <= 1000000,
            "invalid limit",
        )
        if mode == "mirror":
            require(
                p.mirror in PORTS and p.mirror != i and p.enabled and config.ports[p.mirror].enabled,
                "invalid mirror",
            )
        if i == up:
            require(
                p.enabled
                and p.native == 1
                and p.tagged == set(map(int, live["names"])) - {1}
                and p.mirror is None,
                "protected uplink",
            )
        elif p.enabled and mode == "switch":
            require(
                str(p.native) in live["names"] and (not p.tagged or p.tagged == config.vlans - {p.native}),
                "access ports only",
            )
        native = live["pvid"][i - 1] if not p.enabled or mode == "mirror" else p.native
        result.append([native, int(p.enabled), SPEEDS[p.speed], p.egress, p.mirror])
    require(sum(p[4] is not None for p in result) <= 1, "only one mirror")
    return result


def plan(base, request, rows, protected):
    previous = base["intent"]
    changed = [i for i in PORTS if previous[i - 1] != request[i - 1]]
    require(len(changed) == 1 and changed[0] not in protected, "edit one unprotected access port")
    i = changed[0]
    n = i - 1
    old, new = previous[n], request[n]
    target = deepcopy(base["switch"])
    mirror = target["mirror"]
    if old[4] != new[4]:
        require(old[:4] == new[:4], "edit mirror separately")
        if new[4] is None:
            require(
                old[4] not in protected and mirror == {"dest": i, "rx": [old[4]], "tx": [old[4]]},
                "unmanaged mirror",
            )
            target["mirror"] = {"dest": None, "rx": [], "tx": []}
        else:
            require(
                new[4] not in protected and not rows[n]["up"] and mirror == {"dest": None, "rx": [], "tx": []},
                "need a free destination and an unprotected source",
            )
            target["mirror"] = {"dest": i, "rx": [new[4]], "tx": [new[4]]}
    else:
        require(i not in [mirror["dest"], *mirror["rx"], *mirror["tx"]], "remove mirror first")
        if old[0] != new[0]:
            require(old[1:] == new[1:] and new[1], "edit VLAN separately")
            for vid, group in target["plain"].items():
                if vid != "1":
                    target["plain"][vid] = sorted((set(group) - {i}) | ({i} if int(vid) == new[0] else set()))
            target["pvid"][n] = new[0]
        if old[1] != new[1]:
            target["ports"][n][0] = new[1]
        if old[2] != new[2]:
            target["ports"][n][1] = new[2]
        if old[3] != new[3]:
            target["limits"][n][1] = new[3]
    return i, target


def move_vlan(web, get, before, target, i, up):
    # Add before removing. Removing an untagged member can reset its PVID.
    def check():
        view = vlan_table(get)
        for key in ("names", "tag", "lag", "dot1q"):
            require(view[key] == before[key], "VLAN topology changed")
        for vid, group in view["plain"].items():
            require((set(group) ^ set(before["plain"][vid])) <= {i}, "unexpected membership change")
        require(all(view["pvid"][j - 1] == before["pvid"][j - 1] for j in PORTS if j != i), "another PVID changed")
        return view

    for adding in (True, False):
        for vid, group in target["plain"].items():
            if vid == "1" or (i in group) != adding:
                continue
            if check()["plain"][vid] == group:
                continue
            fields = {"qvlanid": vid, "qvlanname": target["names"][vid]}
            fields.update({f"tag_{j}": 1 if j == up else 0 if j in group else 2 for j in PORTS})
            web.change("/vlan_8021q_based_set.cgi?" + urlencode(fields))
            require(check()["plain"][vid] == group, "membership not confirmed")
    vid = target["pvid"][i - 1]
    if check()["pvid"][i - 1] != vid:
        web.change(f"/vlan_port_pvid_set.cgi?Pvid={vid}&portSelect_{i}={i}")


def write(web, get, old, new, i, up, protected):
    # This guard also applies to recovery after a partial change.
    if i is None:
        require(dict(old, loop=new["loop"]) == new, "unexpected change during loop edit")
    else:
        require(i in PORTS and i != up and i not in protected, "protected port")
        for key in old:
            if key in ("ports", "limits", "pvid"):
                require(all(old[key][j - 1] == new[key][j - 1] for j in PORTS if i != j), "other port changed")
            elif key == "plain":
                require(
                    old[key].keys() == new[key].keys()
                    and all(
                        (set(g) ^ set(new[key][v])) <= ({i} if v != "1" else set()) for v, g in old[key].items()
                    ),
                    "other membership changed",
                )
            elif key != "mirror":
                require(old[key] == new[key], "unexpected switch change")
    n = i - 1 if i else 0
    if old["plain"] != new["plain"] or old["pvid"] != new["pvid"]:
        move_vlan(web, get, old, new, i, up)
    if old["ports"][n] != new["ports"][n]:
        on, speed, flow, _ = new["ports"][n]
        web.change(
            "/port_setting.cgi", {"portid": i, "state": on, "speed": speed, "flowcontrol": flow, "apply": "Apply"}
        )
    if old["limits"][n] != new["limits"][n]:
        rx, tx = new["limits"][n]
        web.change("/qos_bandwidth_set.cgi", {"igrRate": rx, "egrRate": tx, "portid": i, "applay": "Apply"})
    if old["loop"] != new["loop"]:
        web.change("/loop_prevention_set.cgi", {"loopfunction": int(new["loop"]), "apply": "Apply"})
    a, b = old["mirror"], new["mirror"]
    if a != b:
        for m in (a, b):
            require(
                all(j in PORTS and j not in protected and j != up for j in m["rx"] + m["tx"])
                and m["dest"] in (None, i),
                "protected mirror",
            )
        for j in set(a["rx"] + a["tx"]):
            web.change("/mirrored_enabled_set.cgi", {"mirroredport": j, "ingressState": 0, "egressState": 0})
        if b["dest"]:
            web.change("/mirror_enabled_set.cgi", {"state": 1, "mirroringport": i})
            web.change(
                "/mirrored_enabled_set.cgi", {"mirroredport": b["rx"][0], "ingressState": 1, "egressState": 1}
            )
        else:
            web.change("/mirror_enabled_set.cgi", {"state": 0})
    for _ in range(3):
        rows, actual = snapshot(get)
        if actual == new and rows[up - 1]["up"]:
            return
        time.sleep(0.5)
    raise ValueError("read-back mismatch")


def persist(web):
    reply = web.change("/savingconfig.cgi", {"action_op": "save"})
    require(re.search(r"""\btip\s*=\s*["']Operation successful\.["']""", reply), "save not confirmed")


@contextlib.contextmanager
def locked(directory):
    import fcntl

    with (directory / "session.lock").open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


class LegacySwitch(tplink.TplinkBackend):
    features = frozenset(
        {"device-ssh", "vlan-access", "vlan-tagging", "port-speed", "egress-rate-limit", "mirror"}
    )
    read_every = 30

    def __init__(self, state_dir, mac=None):
        super().__init__(state_dir, mac)
        self._found(24)
        self.protect = set(self.protect) | {self.uplink}
        self.root = Path(state_dir) / "sg1024de-v2"
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.web = LegacyWeb(self.host, self.web.port, *tplink.login())
        self.web.writable = self.apply_enabled
        self.limits["max_mirror_sessions"] = 1
        self.base = self.root / "baseline.json"
        self.pending = self.root / "pending.json"
        self.pause = self.root / "pause"

    def blocked(self, *args, **kwargs):
        raise PermissionError("standard write path unavailable on legacy firmware")

    push = _save = _send = _undo = blocked

    def read_state(self):
        with locked(self.root), self.web.visit() as get:
            rows, live = snapshot(get)
        self.live = live
        self.telemetry(rows, live)
        return rows, {}, [], {}

    def telemetry(self, rows, live):
        up = rows[self.uplink - 1]
        snmp = None
        if os.environ.get("TPLINK_PEER") and up["up"]:
            try:
                snmp = traffic.peer(up["speed"])
                up.update(rx_bytes=snmp["rx_bytes"], tx_bytes=snmp["tx_bytes"])
            except (OSError, KeyError, ValueError, subprocess.TimeoutExpired):
                log.warning("uplink counters unavailable")
        try:
            if traffic.enabled():
                traffic.update(rows, snmp, self.root / "estimates.json", save, self.uplink)
            self.record_sample(rows, live, snmp)
        except (ValueError, KeyError, IndexError, TypeError, OSError):
            log.warning("legacy telemetry unavailable")

    def record_sample(self, rows, live, snmp):
        path = self.root / "latest.json"
        last = json.loads(path.read_text()) if path.exists() else {}
        now = time.time()
        dt = now - last.get("time", now)
        data = {}
        for r in rows:
            i = str(r["port_idx"])
            old = last.get("ports", {}).get(i, {})
            item = {k: r[k] for k in ("speed", "up", "rx_packets", "tx_packets", "rx_errors", "tx_errors")}
            item["pvid"] = live["pvid"][int(i) - 1]
            if 0 < dt < 300 and r["up"] and old.get("speed") == r["speed"]:
                for k in ("rx", "tx"):
                    delta = traffic.packets(old[k + "_packets"], r[k + "_packets"], r["speed"], dt)
                    item[k + "_pps"] = round(delta / dt, 3) if delta is not None else None
                    errors = r[k + "_errors"] - old[k + "_errors"]
                    item[k + "_errors_delta"] = errors if errors >= 0 else None
            data[i] = item
        if snmp and last.get("peer") and 0 < dt <= 150:
            for k in ("rx", "tx"):
                d = snmp[k + "_bytes"] - last["peer"][k + "_bytes"]
                snmp[k + "_mbps"] = round(d * 8 / dt / 1e6, 6) if 0 <= d <= dt * 126000000 else None
        sample = {"time": now, "ports": data, "peer": snmp}
        history = self.root / "history.jsonl"
        if history.exists() and history.stat().st_size > 4_000_000:
            history.replace(self.root / "previous.jsonl")
        with history.open("a") as f:
            f.write(json.dumps(sample) + "\n")
        save(path, dict(sample, switch=live))

    def read_config(self):
        if not hasattr(self, "live"):
            self.read_state()
        return portcfg.Config(
            {
                i: portcfg.Port(
                    enabled=bool(self.live["ports"][i - 1][0]),
                    native=self.live["pvid"][i - 1],
                    tagged=frozenset(int(v) for v, g in self.live["tag"].items() if i in g),
                )
                for i in PORTS
            }
        )

    def adopted(self):
        super().adopted()
        if self.base.exists():
            self.pause.touch()

    def forgotten(self):
        self.pause.touch()
        super().forgotten()

    def problem(self):
        if self.pending.exists():
            return "legacy switch transaction requires review"
        return super().problem()

    def controller(self, text):
        state = json.loads((self.root.parent / "state.json").read_text())
        require(
            state.get("adopted")
            and state.get("inform_url")
            and (self.root.parent / "system_cfg.txt").read_text() == text,
            "not the current adopted configuration",
        )
        return state["inform_url"]

    def apply(self, system_cfg):
        if self.read_only:
            return True
        try:
            if not self._rows:
                self.tick()
            with locked(self.root):
                self.reconcile_access(system_cfg)
            return True
        except (ValueError, OSError, KeyError, TypeError, IndexError) as exc:
            log.warning("legacy switch refused configuration (%s)", type(exc).__name__)
            return not self.apply_enabled

    def reconcile_access(self, text):
        require(not self.pause.exists() and not self.pending.exists(), "paused or pending")
        require(self._rows and not self._stale_since, "waiting for first live sample")
        controller = self.controller(text)
        if not self.base.exists():
            layout(self.live, self.uplink)
            request = intent(text, self.live, self.uplink)
            for i, (vid, on, speed, limit, mirror) in enumerate(request):
                # A profile can carry a fixed speed even when the device is on auto.
                # Preserve auto until the controller explicitly changes this field.
                enabled, actual_speed = self.live["ports"][i][:2]
                if actual_speed == 1 and speed != actual_speed:
                    log.warning("port %d: retaining physical autonegotiation until a speed edit", i + 1)
                require(
                    actual_speed in (1, speed)
                    and [vid, on, limit, mirror]
                    == [self.live["pvid"][i], enabled, self.live["limits"][i][1], None],
                    "align controller settings before enabling writes",
                )
            require(
                self.live["mirror"] == {"dest": None, "rx": [], "tx": []}, "remove mirror before first adoption"
            )
            if not self.apply_enabled:
                log.info("legacy dry run: initial settings accepted")
            else:
                require(self._rows[self.uplink - 1]["up"], "uplink down")
                save(self.base, {"controller": controller, "switch": self.live, "intent": request})
            return
        base = json.loads(self.base.read_text())
        require(base["controller"] == controller, "controller changed")
        request = intent(text, base["switch"], self.uplink)
        if request == base["intent"]:
            return
        with self.web.visit() as get:
            rows, live = snapshot(get)
            require(live == base["switch"] and rows[self.uplink - 1]["up"], "switch drift or uplink down")
            i, target = plan(base, request, rows, self.protect)
            layout(target, self.uplink)
            if not self.apply_enabled:
                log.info("legacy dry run: would update port %d", i)
            else:
                self.transaction(get, base, i, target, request)

    def transaction(self, get, base, i, target, request):
        require(
            self.apply_enabled and not self.read_only and not self.pause.exists() and not self.pending.exists(),
            "locked",
        )
        old = base["switch"]
        raw = self.web.change("/Config.cfg?btnBackup=Backup+Config").encode("latin-1")
        require(len(raw) == 4664 and b"<html" not in raw.lower(), "invalid backup")
        path = self.root / f"{time.time_ns()}.cfg"
        save(path, raw)
        require(path.read_bytes() == raw, "backup mismatch")
        rows, live = snapshot(get)
        require(live == old and rows[self.uplink - 1]["up"], "configuration changed")
        if target["mirror"]["dest"] and target["mirror"] != old["mirror"]:
            require(not rows[i - 1]["up"], "mirror destination in use")
        save(self.pending, {"port": i, "backup": path.name})
        saving = False
        try:
            write(self.web, get, old, target, i, self.uplink, self.protect)
            saving = True
            persist(self.web)
            rows, actual = snapshot(get)
            require(actual == target and rows[self.uplink - 1]["up"], "post-save mismatch")
        except Exception:
            _, current = snapshot(get)
            require(current["mac"] == old["mac"], "switch changed")
            write(self.web, get, current, old, i, self.uplink, self.protect)
            if saving:
                persist(self.web)
                rows, actual = snapshot(get)
                require(actual == old and rows[self.uplink - 1]["up"], "rollback not confirmed")
            raise
        save(self.base, dict(base, switch=target, intent=request))
        self.pending.replace(path.with_suffix(".json"))
