"""Synthetic Easy Smart tables. No device dumps or network access."""

import json
import os
import tempfile
import unittest
from argparse import Namespace
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

import tests.util  # noqa: F401  # isort: skip

import tplink
import tplink_operator as operator
import tplink_traffic as traffic
import tplink_v2 as v

from tests.test_portcfg import cfg


def pages():
    data = [f"0 6 {i} 0 {2 * i} 1" for i in v.PORTS]
    return {
        "SystemInfoRpm.htm": "TL-SG1024DE 2.0 Build 20151221 02:00:00:00:00:01",
        "PortSettingRpm.htm": 'var tmp_info="' + ("0 1 1 0 0 0 " * 24) + '"',
        "PortStatisticsRpm.htm": 'var tmp_info="'
        + " ".join(data[:16])
        + '"; var tmp_info2="'
        + " ".join(data[16:])
        + '"',
        "Vlan8021QRpm.htm": """var portNum=24;var qEnable=1;var qVIDs=[1,20,30];var qVNames=['Default','A','B'];
        var pTrukIDs=[0];var qVTagMems_str=['--','3','3'];var qVTagMems_map=[0,4,4];
        var qVUnTagMems_str=['1-24','--','--'];var qVUnTagMems_map=[0,0,0];""",
        "Vlan8021QPvidRpm.htm": f"var PVIDs={[0] + [1] * 24};var pTrukIDs=[0];",
        "PortMirrorRpm.htm": "var mirroringport=0;mirror_enabled_set.state.value=0;var ingEnable =0;var egrEnable =0;",
        "LoopPreventionRpm.htm": "loopfunction.value=0",
        "IgmpSnoopingRpm.htm": "function igmpSnoopingEnableInit(){if(1)",
        "QosBandWidthControlRpm.htm": 'var tmp_info="' + ",".join(["0"] * 72) + '"',
    }


class LegacyTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.rows, self.live = v.snapshot(pages().__getitem__)
        self.text = cfg({i: {"opmode": "switch"} for i in v.PORTS})
        self.base = {"switch": self.live, "intent": v.intent(self.text, self.live, 3)}
        self.want = deepcopy(self.base["intent"])
        self.protected = {3, 9}

    def backend(self, read_only=False):
        with (
            patch.dict(
                os.environ,
                TPLINK_DRIVER="sg1024de-v2",
                TPLINK_HOST="switch.example",
                TPLINK_UPLINK="3",
                TPLINK_APPLY="1",
                TPLINK_READ_ONLY=str(int(read_only)),
            ),
            patch.object(tplink, "login", return_value=("", "")),
        ):
            return tplink.create_backend(str(self.root))

    def test_tables(self):
        v.layout(self.live, 3)
        self.assertEqual(len(self.rows), 24)
        self.assertEqual(self.rows[16]["rx_packets"], 34)
        self.assertEqual(self.rows[-1]["rx_errors"], 1)
        self.assertEqual(self.rows[0]["speed"], 1000)
        for key in ("PortStatisticsRpm.htm", "SystemInfoRpm.htm", "Vlan8021QRpm.htm"):
            data = pages()
            data[key] = ""
            with self.assertRaises(ValueError):
                v.snapshot(data.__getitem__)

    def test_mask_mismatch(self):
        data = pages()
        key = "Vlan8021QRpm.htm"
        data[key] = data[key].replace("[0,4,4]", "[0,4,8]")
        with self.assertRaises(ValueError):
            v.vlan_table(data.__getitem__)

    def test_read_only(self):
        switch = self.backend(True)
        self.assertTrue(switch.apply(self.text))
        self.assertFalse(switch.apply_enabled)
        with self.assertRaises(ValueError):
            switch.web.change("/savingconfig.cgi")
        with self.assertRaises(ValueError):
            switch.web._request("GET", "/PortSettingRpm.htm?change=1")

    def test_baseline(self):
        switch = self.backend()
        switch.live, switch._rows = self.live, self.rows
        with patch.object(switch, "controller", return_value="test"), patch.object(switch.web, "change") as change:
            switch.reconcile_access(self.text)
            self.assertTrue(switch.base.exists())
            switch.adopted()
            self.assertTrue(switch.pause.exists())
            change.assert_not_called()

    def test_vlan(self):
        self.want[6][0] = 30
        i, target = v.plan(self.base, self.want, self.rows, self.protected)
        self.assertEqual((i, target["plain"]["30"], target["pvid"][6]), (7, [7], 30))
        self.assertEqual(target["tag"], self.live["tag"])
        v.layout(target, 3)
        self.want[7][0] = 20
        with self.assertRaises(ValueError):
            v.plan(self.base, self.want, self.rows, self.protected)

    def test_protected(self):
        for i in self.protected:
            request = deepcopy(self.want)
            request[i - 1][1] = 0
            with self.assertRaises(ValueError):
                v.plan(self.base, request, self.rows, self.protected)
        with self.assertRaises(ValueError):
            v.intent(self.text.replace("switch.port.3.opmode=switch", ""), self.live, 3)

    def test_mirror(self):
        self.want[6][4] = 4
        with self.assertRaises(ValueError):
            v.plan(self.base, self.want, self.rows, self.protected)
        self.rows[6]["up"] = False
        _, target = v.plan(self.base, self.want, self.rows, self.protected)
        self.assertEqual(target["mirror"], {"dest": 7, "rx": [4], "tx": [4]})
        self.want[6][4] = 3
        with self.assertRaises(ValueError):
            v.plan(self.base, self.want, self.rows, self.protected)

    def test_operator(self):
        args = Namespace(command="limit", port=7, rx=1024, tx=2048)
        _, target = operator.edit(args, self.live, self.rows, self.protected)
        self.assertEqual(target["limits"][6], [1024, 2048])
        args.port = 3
        with self.assertRaises(ValueError):
            operator.edit(args, self.live, self.rows, self.protected)
        port, target = operator.edit(Namespace(command="loop", mode="on"), self.live, self.rows, self.protected)
        self.assertIsNone(port)
        self.assertTrue(target["loop"])

    def test_save(self):
        switch = self.backend()
        self.want[6][1:4] = [0, 2, 2048]
        i, target = v.plan(self.base, self.want, self.rows, self.protected)
        with (
            patch.object(
                switch.web, "change", side_effect=["x" * 4664, "", "", 'tip="Operation successful."']
            ) as change,
            patch.object(v, "snapshot", side_effect=[(self.rows, x) for x in (self.live, target, target)]),
        ):
            switch.transaction(None, self.base, i, target, self.want)
        self.assertEqual(change.call_count, 4)
        self.assertFalse(switch.pending.exists())
        self.assertEqual(json.loads(switch.base.read_text())["switch"], target)
        self.assertEqual(next(switch.root.glob("*.cfg")).stat().st_mode & 0o777, 0o600)

    def test_failed_write(self):
        switch = self.backend()
        self.want[6][1] = 0
        i, target = v.plan(self.base, self.want, self.rows, self.protected)
        with (
            patch.object(switch.web, "change", return_value="x" * 4664),
            patch.object(v, "snapshot", return_value=(self.rows, self.live)),
            patch.object(v, "write", side_effect=[ValueError(), None]) as write,
        ):
            with self.assertRaises(ValueError):
                switch.transaction(None, self.base, i, target, self.want)
            self.assertEqual(write.call_count, 2)
            self.assertTrue(switch.pending.exists())
            with self.assertRaises(ValueError):
                switch.transaction(None, self.base, i, target, self.want)
            self.assertEqual(write.call_count, 2)

    def test_invalid_backup(self):
        switch = self.backend()
        with patch.object(switch.web, "change", return_value="<html>") as change, self.assertRaises(ValueError):
            switch.transaction(None, self.base, 7, self.live, self.want)
        change.assert_called_once()

    def test_snmp(self):
        response = Mock(returncode=0, stdout=b"wire\nexample\n1\n1000\n100\n200\n0\n0\n0\n0\n")
        with (
            patch.dict(os.environ, TPLINK_PEER="peer.example", TPLINK_PEER_INDEX="6", TPLINK_PEER_NAME="wire"),
            patch("subprocess.run", return_value=response) as run,
        ):
            self.assertEqual(traffic.peer(1000)["rx_bytes"], 100)
            self.assertIn("authPriv", run.call_args.args[0])
            with self.assertRaises(ValueError):
                traffic.peer(100)

    def test_estimates(self):
        path = self.root / "sample"
        self.rows[2].update(rx_bytes=100, tx_bytes=200)
        traffic.update(self.rows, {"time": 1, "rx_bytes": 100, "tx_bytes": 200}, path, v.save, 3)
        for row in self.rows:
            row["rx_packets"] += 10
            row["tx_packets"] += 20
        traffic.update(self.rows, {"time": 31, "rx_bytes": 1100, "tx_bytes": 4200}, path, v.save, 3)
        self.assertEqual(self.rows[2]["rx_bytes"], 100)
        self.assertEqual(self.rows[-1]["rx_bytes"], 2000)
        self.assertEqual(self.rows[-1]["tx_bytes"], 2000)
        traffic.update(self.rows, None, path, v.save, 3)
        self.assertIsNone(json.loads(path.read_text())["last"])
        self.assertEqual(self.rows[-1]["rx_bytes"], 2000)

    def test_bad_samples(self):
        self.assertIsNone(traffic.packets(123, 1, 100, 10))
        self.assertEqual(traffic.packets(2**32 - 2, 1, 100, 10), 3)
        self.assertIsNone(traffic.packets(1, 10**9, 10, 1))

    def test_auto_is_preserved(self):
        switch = self.backend()
        switch.live, switch._rows = self.live, self.rows
        text = self.text + "\nswitch.port.7.autoneg=disabled\nswitch.port.7.speed=100"
        with patch.object(switch, "controller", return_value="test"), self.assertLogs(v.log):
            switch.reconcile_access(text)
        base = json.loads(switch.base.read_text())
        request = deepcopy(base["intent"])
        request[6][3] = 1024
        _, target = v.plan(base, request, self.rows, self.protected)
        self.assertEqual(target["ports"][6][1], 1)

    def test_other_port_drift_blocks_rollback(self):
        current = deepcopy(self.live)
        current["ports"][2][0] = 0
        web = Mock()
        with self.assertRaises(ValueError):
            v.write(web, None, current, self.live, 7, 3, self.protected)
        web.change.assert_not_called()

    def test_move_sequence(self):
        self.live["plain"]["20"] = [7]
        self.live["pvid"][6] = 20
        self.base["intent"][6][0] = 20
        self.want[6][0] = 30
        i, target = v.plan(self.base, self.want, self.rows, self.protected)
        during = deepcopy(self.live)
        during["plain"]["30"] = [7]
        after = deepcopy(target)
        after["pvid"][6] = 1
        web = Mock()
        with patch.object(v, "vlan_table", side_effect=[self.live, during, during, after, after]):
            v.move_vlan(web, None, self.live, target, i, 3)
        add, remove, pvid = [call.args[0] for call in web.change.call_args_list]
        self.assertIn("qvlanid=30&", add)
        self.assertIn("tag_7=0&", add)
        self.assertIn("qvlanid=20&", remove)
        self.assertIn("tag_7=2&", remove)
        for url in (add, remove):
            self.assertIn("tag_3=1&", url)
        self.assertTrue(pvid.endswith("Pvid=30&portSelect_7=7"))

    def test_dry_run(self):
        switch = self.backend()
        switch.apply_enabled = False
        switch.live, switch._rows = self.live, self.rows
        with patch.object(switch, "controller", return_value="test"), patch.object(switch.web, "change") as change:
            self.assertTrue(switch.apply(self.text))
            self.assertFalse(switch.base.exists())
            change.assert_not_called()

    def test_login_file(self):
        path = self.root / "input"
        with patch.dict(os.environ, TPLINK_LOGIN_FILE=str(path)):
            path.write_text("first\nsecond\n")
            self.assertEqual(tplink.login(), ["first", "second"])
            path.write_text("first\n")
            with self.assertRaises(ValueError):
                tplink.login()
