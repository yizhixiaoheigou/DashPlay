"""mu300_boot.py: the F50 system's boot script changes, on copies shaped like the originals."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/onecloud"))
import mu300_boot

PREINIT = "pi_suppress_stderr=\"y\"\nfs_failsafe_wait_timeout=4\npi_init_path=\"/usr/sbin:/usr/bin:/sbin:/bin\"\n"
HW = """#!/bin/sh /etc/rc.common
START=12

hw_bringup() {
\t/opt/mu300/bin/extra-modules >/tmp/mu300-extra-modules.log 2>&1
\t/opt/mu300/bin/zram-start >/dev/null 2>&1
\t/opt/mu300/bin/wifi-start >/tmp/mu300-wifi-start.log 2>&1
\tcountry=$(uci -q get wireless.radio0.country)
\t# a reload does not restart a hostapd interface that went AP-DISABLED while the world regulatory domain
\t# was still active; one down/up right after the country is live does
\twifi down >>/tmp/mu300-wifi-start.log 2>&1
\twifi up >>/tmp/mu300-wifi-start.log 2>&1
}
"""

HW_WITH_EARLY_RETURN = """#!/bin/sh /etc/rc.common
START=12

hw_bringup() {
\t/opt/mu300/bin/wifi-start >>/tmp/mu300-wifi-start.log 2>&1
\t/opt/mu300/bin/extra-modules >/tmp/mu300-extra-modules.log 2>&1
\t/opt/mu300/bin/zram-start >/dev/null 2>&1
\tcfg=$(md5sum /etc/config/wireless 2>/dev/null)
\treg_ready=1
\tif [ "$reg_ready" = 1 ] && [ -n "$cfg" ] && [ "$(md5sum /etc/config/wireless 2>/dev/null)" = "$cfg" ] &&
\t   ap_enabled_soon; then
\t\techo "access point up under the configured rules, no restart" >>/tmp/mu300-wifi-start.log
\t\treturn 0
\tfi
\t# a reload does not restart a hostapd interface that went AP-DISABLED while the world regulatory domain
\t# was still active; one down/up right after the country is live does
\twifi down >>/tmp/mu300-wifi-start.log 2>&1
\twifi up >>/tmp/mu300-wifi-start.log 2>&1
}
"""


class Mu300BootTests(unittest.TestCase):
    def files(self):
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup)
        pre, hw = Path(d.name) / "00_preinit.conf", Path(d.name) / "mu300-hw"
        pre.write_text(PREINIT); hw.write_text(HW); hw.chmod(0o755)
        self.originals = Path(d.name) / "state" / "mu300-originals"
        return pre, hw

    def test_wifi_first_and_the_down_up_only_when_the_access_point_is_not_enabled(self):
        new = mu300_boot.hw(HW)
        lines = [l.strip() for l in new.splitlines()]
        wifi, modules = lines.index("/opt/mu300/bin/wifi-start >/tmp/mu300-wifi-start.log 2>&1"), \
            lines.index("/opt/mu300/bin/extra-modules >/tmp/mu300-extra-modules.log 2>&1")
        self.assertLess(wifi, modules)
        self.assertLess(lines.index('if [ "$ap" = ENABLED ]; then'), lines.index("wifi down >>/tmp/mu300-wifi-start.log 2>&1"))
        self.assertEqual(new.count("zram-start"), 1)
        self.assertEqual(subprocess.run(["sh", "-n"], input=new, text=True).returncode, 0)
        self.assertEqual(mu300_boot.preinit(PREINIT), PREINIT.replace("=4\n", "=1\n"))

    def test_apply_once_keeps_the_original_and_revert_puts_it_back(self):
        pre, hw = self.files()
        said = []
        for path, change in ((pre, mu300_boot.preinit), (hw, mu300_boot.hw)):
            mu300_boot.apply(path, change, said.append, self.originals)
            changed = path.read_text()
            mu300_boot.apply(path, change, said.append, self.originals)   # a second install or upgrade changes nothing
            self.assertEqual(path.read_text(), changed)
        self.assertEqual([s.split(": ", 1)[1].split(" (")[0] for s in said], ["changed", "already changed"] * 2)
        self.assertEqual(hw.stat().st_mode & 0o777, 0o755)
        self.assertEqual(sorted(p.name for p in self.originals.iterdir()), ["00_preinit.conf", "mu300-hw"])
        for path, original in ((pre, PREINIT), (hw, HW)):
            mu300_boot.revert(path, said.append, self.originals)
            self.assertEqual(path.read_text(), original)
        self.assertEqual(hw.stat().st_mode & 0o777, 0o755)

    def test_a_file_it_was_not_made_for_is_left_alone(self):
        pre, hw = self.files()
        hw.write_text(HW.replace("\twifi down", "\t/sbin/wifi down"))
        pre.write_text(PREINIT.replace("=4", "=2"))
        said = []
        mu300_boot.apply(hw, mu300_boot.hw, said.append, self.originals)
        mu300_boot.apply(pre, mu300_boot.preinit, said.append, self.originals)
        self.assertTrue(all("left alone" in s for s in said))
        self.assertFalse(self.originals.exists())

    def test_early_return_shortcut_still_runs_extra_modules_and_zram(self):
        new = mu300_boot.hw(HW_WITH_EARLY_RETURN)
        self.assertIsNotNone(new)
        self.assertNotIn("\t\treturn 0\n", new)
        self.assertIn("\telse\n", new)
        self.assertEqual(new.count("/opt/mu300/bin/extra-modules"), 1)
        self.assertEqual(new.count("/opt/mu300/bin/zram-start"), 1)
        self.assertEqual(subprocess.run(["sh", "-n"], input=new, text=True).returncode, 0)

        # Execute hw_bringup() on both paths to prove extra-modules & zram-start always run.
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        tmp = Path(d.name)
        tmp_posix = tmp.as_posix()
        calls = tmp / "calls.log"
        calls_posix = calls.as_posix()
        script = new.replace("/tmp/", f"{tmp_posix}/").replace("/opt/mu300/bin/", f"{tmp_posix}/")
        for name in ("wifi-start", "extra-modules", "zram-start"):
            stub = tmp / name
            stub.write_text(f'#!/bin/sh\necho "{name}" >> "{calls_posix}"\n', newline="\n")
            stub.chmod(0o755)
        fn_body = script[script.index("hw_bringup() {"):]

        # Fast no-restart path: ap_enabled_soon succeeds -> no wifi down/up, but extra-modules & zram-start run.
        fast_harness = (
            "md5sum() { echo 'abc  /etc/config/wireless'; }\n"
            "ap_enabled_soon() { return 0; }\n"
            f'wifi() {{ echo "wifi $1" >> "{calls_posix}"; }}\n'
            + fn_body
            + "\nhw_bringup\n"
        )
        res = subprocess.run(["sh", "-c", fast_harness], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(calls.read_text().splitlines(), ["wifi-start", "extra-modules", "zram-start"])

        # Fallback path: ap_enabled_soon fails and hostapd is DISABLED -> wifi down/up AND extra-modules & zram-start run.
        calls.unlink()
        fallback_harness = (
            "md5sum() { echo 'abc  /etc/config/wireless'; }\n"
            "ap_enabled_soon() { return 1; }\n"
            "ubus() { echo '{\"status\":\"DISABLED\"}'; }\n"
            "jsonfilter() { echo DISABLED; }\n"
            "sleep() { :; }\n"
            f'wifi() {{ echo "wifi $1" >> "{calls_posix}"; }}\n'
            + fn_body
            + "\nhw_bringup\n"
        )
        res = subprocess.run(["sh", "-c", fallback_harness], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(
            calls.read_text().splitlines(),
            ["wifi-start", "wifi down", "wifi up", "extra-modules", "zram-start"],
        )

    def test_unrecognized_early_return_is_left_alone(self):
        custom = HW_WITH_EARLY_RETURN.replace(
            'echo "access point up under the configured rules, no restart"',
            'echo "different shortcut message"',
        )
        self.assertIsNone(mu300_boot.hw(custom))

    def test_upgrade_repairs_previously_patched_hw_with_early_return(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        hw_path = Path(d.name) / "mu300-hw"
        originals = Path(d.name) / "state" / "mu300-originals"
        originals.mkdir(parents=True)
        (originals / "mu300-hw").write_text(HW_WITH_EARLY_RETURN)
        # Simulate an older DashPlay release that moved MODULES below `return 0`
        broken = (
            HW_WITH_EARLY_RETURN
            .replace(mu300_boot.MODULES, mu300_boot.WIFI_FIRST)
            .replace(mu300_boot.DOWN_UP, mu300_boot.DOWN_UP_IF_NEEDED)
        )
        hw_path.write_text(broken)
        hw_path.chmod(0o755)

        said = []
        mu300_boot.apply(hw_path, mu300_boot.hw, said.append, originals)
        repaired = hw_path.read_text()
        self.assertIn("changed", said[-1])
        self.assertNotIn("\t\treturn 0\n", repaired)
        self.assertEqual(subprocess.run(["sh", "-n"], input=repaired, text=True).returncode, 0)
        # Original backup must stay untouched so revert still restores stock MU300 script
        self.assertEqual((originals / "mu300-hw").read_text(), HW_WITH_EARLY_RETURN)
        # A subsequent apply is a no-op
        mu300_boot.apply(hw_path, mu300_boot.hw, said.append, originals)
        self.assertIn("already changed", said[-1])


if __name__ == "__main__":
    unittest.main()
