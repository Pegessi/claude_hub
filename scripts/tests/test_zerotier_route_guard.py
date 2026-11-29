"""Execute the complete guard with private state and stubbed network commands.

No sudo, live route mutation, daemon signals or production state is accessible.
Run: python3 -m unittest discover -s scripts/tests -p test_zerotier_route_guard.py -v
"""

import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

SOURCE = Path(os.environ.get("GUARD_SOURCE", Path(__file__).parents[1] / "ops/zerotier-route-guard"))

STUB = r'''#!/usr/bin/env python3
import json, os, signal, subprocess, sys, time
from pathlib import Path
root=Path(__file__).resolve().parent
name=Path(sys.argv[0]).name
args=sys.argv[1:]
p=root/'fixture.json'
d=json.loads(p.read_text())
def save(): p.write_text(json.dumps(d))
def write():
    with (root/'writes.jsonl').open('a') as f: f.write(json.dumps([name,args,content] if name=='scutil' else [name,args])+"\n")
def hanging():
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child=subprocess.Popen(['/bin/sleep','60'])
    (root/'hanging-child.pid').write_text(str(child.pid))
    while True: time.sleep(1)
if d.get('hang') == name: hanging()
if d.get('fail') == name: sys.exit(1)
if name == 'logger':
    with (root/'logs.jsonl').open('a') as f: f.write(json.dumps(args)+"\n")
    sys.exit(0)
if name == 'chown': sys.exit(0)
if name == 'networksetup':
    print('(Hardware Port: Wi-Fi, Device: en1)')
    if d.get('two_physical'): print('(Hardware Port: Ethernet, Device: en0)')
    if d.get('absent_service'): print('(Hardware Port: USB LAN, Device: en6)')
elif name == 'ifconfig':
    if args == ['-l']: print('en0 en1 lo0 feth1924')
    elif args == ['en6']: sys.exit(1)
    else: print('inet6 240e::1\nstatus: active')
elif name == 'ipconfig': print(d.get('address','192.168.1.7') if args[0]=='getifaddr' else '192.168.1.1')
elif name == 'netstat':
    print('default 192.168.1.1 UGSc en1')
    for key,dst in [('low','0/1'),('high','128.0/1')]:
        if not d.get(key+'_missing'):
            print(dst,d.get(key+'_gateway','192.168.1.1'),'UGSc',d.get(key+'_iface','en1'))
    if d.get('duplicate'): print('0/1 192.168.1.1 UGSc en1')
    if d.get('vpn'): print('default 10.2.3.1 UGSc utun6')
    if d.get('vpn_specific'): print('64/2 10.2.3.1 UGSc utun6')
    if d.get('unknown_default'): print('default 10.8.1.1 UGSc feth777')
    if d.get('foreign_physical_specific'): print('64/2 192.168.1.254 UGSc en1')
    print('10.170.51/24 link#17 UC feth1924')
elif name == 'route':
    if 'change' in args or 'add' in args:
        write()
        if d.get('mutation_fail'): sys.exit(3)
        key='low' if '0.0.0.0/1' in args else 'high'
        assert '-net' in args and '-ifa' in args, args
        d[key+'_ifa']=args[args.index('-ifa')+1]
        d[key+'_gateway']='192.168.1.1';d[key+'_iface']='en1'
        d[key+'_missing']=False
        save();sys.exit(0)
    if '-inet6' in args:
        if d.get('ipv6_missing'): sys.exit(1)
        print('interface: en1');sys.exit(0)
    if '-ifscope' in args:
        print('gateway: 192.168.1.1\ninterface:',args[args.index('-ifscope')+1]);sys.exit(0)
    dst=args[-1]
    if dst=='10.170.51.1': print('destination:',d.get('zt_network','10.170.51.0'));print('mask:',d.get('zt_mask','255.255.255.0'));print('interface:',d.get('zt_iface','feth1924'));sys.exit(0)
    key='low' if dst in ('1.1.1.1','0.0.0.0/1') else 'high'
    prefix=key if '-v' in args else key+'_sentinel'
    print('gateway:',d.get(prefix+'_gateway',d.get(key+'_gateway','192.168.1.1')))
    print('interface:',d.get(prefix+'_iface',d.get(key+'_iface','en1')))
    if '-v' in args:
        if not d.get('unknown_ifa'):
            print('sockaddrs: <DST,GATEWAY,NETMASK,IFP,IFA>')
            print(' default 192.168.1.1 128.0.0.0 index: 12 en1:aa.bb',d.get(key+'_ifa','192.168.1.7'))
elif name == 'scutil':
    if args==['--dns']:
        d['dns_reads']=d.get('dns_reads',0)+1
        if d['dns_reads']==d.get('change_dns_on_read'): d.update(d.get('dns_read_change',{}))
        if d['dns_reads']==d.get('recover_dns_on_read'):
            d['dns_bad']=False;d.pop('dns_shape',None)
        save()
        if d.get('dns_stderr'): print('synthetic read warning',file=sys.stderr)
        shape=d.get('dns_shape')
        if shape=='empty': pass
        elif shape=='unknown': print('unrecognized DNS output')
        elif shape=='bare_header': print('DNS configuration')
        elif shape=='unknown_section': print('DNS configuration\nDNS configuration (unexpected format)\ntruncated garbage')
        elif shape=='invalid_ipv4': print('DNS configuration\nresolver #1\n nameserver[0] : 999.999.999.999\n flags : Request A records\n reach : Reachable')
        elif shape=='mdns': print('DNS configuration\nresolver #1\n options : MDNS\n nameserver[0] : 192.0.2.53\n flags : Request A records\n reach : Reachable')
        elif shape=='truncated': print('DNS configuration\nresolver #1\n nameserver[0] :')
        elif shape=='domain_only': print('DNS configuration\nresolver #1\n domain : corp.example.invalid\n nameserver[0] : 192.0.2.53\n flags : Request A records\n reach : 0x00000002 (Reachable)')
        elif shape=='scoped_only': print('DNS configuration\nDNS configuration (for scoped queries)\nresolver #1\n nameserver[0] : 192.0.2.53\n flags : Request A records\n reach : 0x00000002 (Reachable)')
        elif shape=='supplemental': print('DNS configuration\nresolver #1\n nameserver[0] : 192.0.2.53\n flags : Supplemental, Request A records\n reach : 0x00000002 (Reachable)')
        elif shape=='service_specific': print('DNS configuration\nDNS configuration (for service-specific queries)\nresolver #1\n nameserver[0] : 192.0.2.53\n flags : Request A records\n reach : 0x00000002 (Reachable)')
        elif shape=='unreachable': print('DNS configuration\nresolver #1\n nameserver[0] : 127.0.0.1\n flags : Request A records\n reach : 0x00000000 (Not Reachable)')
        elif shape=='search_domain': print('DNS configuration\nresolver #1\n search domain[0] : corp.example.invalid\n nameserver[0] : fe80::1%en1\n flags : Request A records, Request AAAA records\n reach : 0x00020002 (Reachable,Directly Reachable Address)')
        elif shape=='mixed': print('DNS configuration\nresolver #1\n domain : corp.example.invalid\n nameserver[0] : 192.0.2.53\n flags : Supplemental, Request A records\n reach : 0x00000002 (Reachable)\nresolver #2\n nameserver[0] : 192.168.1.1\n flags : Request A records\n reach : 0x00000002 (Reachable)\nDNS configuration (for scoped queries)\nresolver #1\n nameserver[0] : 192.0.2.54\n flags : Scoped, Request A records\n reach : Reachable')
        elif d.get('dns_bad'): print('No DNS configuration available')
        else: print('DNS configuration\nresolver #1\n nameserver[0] : 192.168.1.1\n flags : Request A records\n reach : 0x00000002 (Reachable)')
    else:
        content=sys.stdin.read()
        if 'd.remove' in content:
            if d.get('last_hop_change'): d['service_address']='10.170.51.31'
            write();d['strip_writes']=d.get('strip_writes',0)+1
            d['zt_clean']=True
            if not d.get('dns_stays_bad'):
                d['dns_bad']=False;d.pop('dns_shape',None)
            if d.get('republish') and d['strip_writes']==1: d['zt_clean']=False
            for k,v in d.get('after_first_strip',{}).items(): d[k]=v
            save()
        else:
            if 'show State:/Network/Service/a581878f7dfdb5ca/IPv4' not in content:
                print('  No such key');sys.exit(0)
            d['service_reads']=d.get('service_reads',0)+1
            if d['service_reads']==d.get('hang_on_service_read'): hanging()
            if d['service_reads']==d.get('change_on_service_read'):
                d.update(d.get('service_read_change',{}))
            save()
            if d.get('service_absent'): print('  No such key');sys.exit(0)
            if d.get('service_stderr'): print('synthetic service warning',file=sys.stderr)
            print(('<array> {' if d.get('service_wrong_type') else '<dictionary> {')+'\n  Addresses : <array> {\n    0 : '+d.get('service_address','10.170.51.30')+'\n  }')
            print('  InterfaceName : '+d.get('service_iface','feth1924'))
            if not d.get('zt_clean'):
                print('  Router : '+d.get('service_router','127.0.0.1'))
                if not d.get('server_missing'): print('  ServerAddress : '+d.get('service_server','127.0.0.1'))
                if d.get('duplicate_router'): print('  Router : 127.0.0.1')
            if d.get('service_extra_field'): print('  Unknown : <dictionary> {\n    Router : 127.0.0.1\n  }')
            if not d.get('service_truncated'): print('}')
            if d.get('service_multi_root'): print('<dictionary> {\n}')
elif name == 'dscacheutil': print('ip_address: 192.0.2.8')
elif name == 'curl': print('204' if 'https://www.gstatic.com/generate_204' in args else '200',end='')
elif name == 'ndp': print('fe80::1%en1 aa:bb:cc:dd:ee:ff en1 23h S R')
elif name == 'killall': raise AssertionError('unexpected live-style action '+name)
else: raise AssertionError(name)
'''


class GuardFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="zt-guard-fixture-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        stub = self.root / "stub"
        stub.write_text(STUB)
        stub.chmod(0o755)
        script = SOURCE.read_text()
        for command in ["/usr/sbin/chown", "/usr/bin/logger", "/sbin/route", "/usr/sbin/scutil", "/usr/sbin/netstat", "/usr/sbin/networksetup", "/sbin/ifconfig", "/usr/sbin/ipconfig", "/usr/sbin/ndp", "/usr/bin/dscacheutil", "/usr/bin/curl", "/usr/bin/killall"]:
            target = self.root / Path(command).name
            target.symlink_to(stub)
            script = script.replace(command, str(target))
        script = script.replace("/etc/zerotier-route-guard.conf", str(self.root / "config"))
        script = script.replace("/var/db/zerotier-route-guard", str(self.root / "state"))
        script = script.replace("/var/run/zerotier-route-guard.lock", str(self.root / "lock"))
        script = script.replace("/Library/Application Support/ZeroTier/One/networks.d/$TARGET_SERVICE_ID.local.conf", str(self.root / "zt.conf"))
        # No network-capable production command may survive this fixture rewrite.
        for command in ["route", "scutil", "netstat", "ifconfig", "ipconfig", "dscacheutil", "curl", "killall", "networksetup", "ndp"]:
            self.assertNotRegex(script, r"/(?:usr/)?s?bin/" + command + r"\b")
        self.script = self.root / "guard.sh"
        self.script.write_text(script)
        (self.root / "config").write_text("MODE=repair\n")
        (self.root / "zt.conf").write_text("allowDefault=0\n")
        (self.root / "state").mkdir()
        (self.root / "state/state").write_text("owned_routes=1\nowned_interface=en1\nowned_gateway=192.168.1.1\n")
        self.data = {}

    def run_guard(self, **updates):
        self.data.update(updates)
        (self.root / "fixture.json").write_text(json.dumps(self.data))
        start = time.monotonic()
        p = subprocess.run(["/bin/bash", str(self.script)], capture_output=True, text=True, timeout=25)
        self.elapsed = time.monotonic() - start
        self.assertEqual(p.returncode, 0, p.stderr)
        self.data = json.loads((self.root / "fixture.json").read_text())
        state = dict(line.split("=", 1) for line in (self.root / "state/state").read_text().splitlines())
        self.assertFalse((self.root / "lock").exists(), "cycle must release its lock")
        return state

    def writes(self):
        path = self.root / "writes.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def test_domain_only_resolver_no_longer_masks_default_absence(self):
        state = self.run_guard(dns_shape="domain_only")
        self.assertEqual(state["decision"], "repaired_dns_stripped")
        self.assertEqual(len(self.writes()), 1)

    def test_supplemental_flag_is_not_default(self):
        self.assertEqual(self.run_guard(dns_shape="supplemental")["decision"], "repaired_dns_stripped")

    def test_scoped_only_is_not_default(self):
        self.assertEqual(self.run_guard(dns_shape="scoped_only")["decision"], "repaired_dns_stripped")

    def test_mdns_options_are_not_default(self):
        self.assertEqual(self.run_guard(dns_shape="mdns")["decision"], "repaired_dns_stripped")

    def test_service_specific_is_not_default(self):
        self.assertEqual(self.run_guard(dns_shape="service_specific")["decision"], "repaired_dns_stripped")

    def test_unreachable_default_is_present_not_extra_reactive_write_authority(self):
        self.assertEqual(self.run_guard(dns_shape="unreachable")["dns_status"], "default_present")
        self.assertEqual(self.writes(), [])

    def test_default_search_domain_and_ipv6_zone_are_valid(self):
        self.assertEqual(self.run_guard(dns_shape="search_domain")["dns_status"], "default_present")
        self.assertEqual(self.writes(), [])

    def test_mixed_default_and_supplemental_blocks(self):
        self.assertEqual(self.run_guard(dns_shape="mixed")["dns_status"], "default_present")
        self.assertEqual(self.writes(), [])

    def test_unknown_empty_truncated_dns_output_closes_gate(self):
        for shape in ["unknown", "empty", "truncated", "bare_header", "unknown_section", "invalid_ipv4"]:
            with self.subTest(shape=shape):
                self.data = {}
                (self.root / "writes.jsonl").write_text("")
                self.assertEqual(self.run_guard(dns_shape=shape)["decision"], "probe_failed")
                self.assertEqual(self.writes(), [])

    def test_service_warning_closes_gate(self):
        self.assertEqual(self.run_guard(dns_bad=True, service_stderr=True)["decision"], "probe_failed")
        self.assertEqual(self.writes(), [])

    def test_dns_warning_with_zero_exit_closes_gate(self):
        self.assertEqual(self.run_guard(dns_stderr=True)["decision"], "probe_failed")
        self.assertEqual(self.writes(), [])

    def test_bad_service_shape_never_authorizes_dns_write(self):
        for change in [{"service_absent": True}, {"service_iface": "feth777"},
                       {"service_router": "192.0.2.1"}, {"service_server": "192.0.2.1"},
                       {"server_missing": True}, {"duplicate_router": True},
                       {"service_truncated": True}, {"service_wrong_type": True},
                       {"service_multi_root": True}, {"service_extra_field": True}]:
            with self.subTest(change=change):
                self.data = {}
                (self.root / "writes.jsonl").write_text("")
                self.run_guard(dns_bad=True, **change)
                self.assertEqual(self.writes(), [])

    def test_wrong_configured_service_never_touches_another_key(self):
        (self.root / "config").write_text("MODE=repair\nTARGET_SERVICE_ID=unrecognized-service\n")
        self.run_guard(dns_bad=True)
        self.assertEqual(self.writes(), [])

    def test_wrong_configured_interface_closes_remote_entry_gate(self):
        (self.root / "config").write_text("MODE=repair\nTARGET_INTERFACE=feth777\n")
        self.assertEqual(self.run_guard(dns_bad=True)["decision"], "zt_route_not_target_interface")
        self.assertEqual(self.writes(), [])

    def test_prior_ownership_cannot_be_granted_by_same_cycle_adoption(self):
        (self.root / "state/state").write_text("owned_routes=0\n")
        self.assertEqual(self.run_guard(dns_bad=True)["dns_status"], "refused_safety")
        self.assertEqual(self.writes(), [])

    def test_competing_specific_vpn_and_unknown_default_close_dns_gate(self):
        for flag in ["vpn_specific", "unknown_default", "foreign_physical_specific"]:
            with self.subTest(flag=flag):
                self.data = {}
                self.assertEqual(self.run_guard(dns_bad=True, **{flag: True})["dns_status"], "refused_safety")
                self.assertEqual(self.writes(), [])

    def test_remote_route_requires_actual_target_24(self):
        for change in [{"zt_network": "10.170.0.0"}, {"zt_mask": "255.255.0.0"}]:
            with self.subTest(change=change):
                self.data = {}
                self.assertEqual(self.run_guard(dns_bad=True, **change)["dns_status"], "refused_safety")
                self.assertEqual(self.writes(), [])

    def test_missing_exact_split_routes_do_not_authorize_dns_write(self):
        self.assertEqual(self.run_guard(dns_bad=True, low_missing=True)["dns_status"], "refused_safety")
        self.assertEqual(self.writes(), [])

    def test_allow_default_missing_never_authorizes_any_write(self):
        (self.root / "zt.conf").write_text("allowDefault=1\n")
        self.assertEqual(self.run_guard(dns_bad=True)["decision"], "precondition_allow_default_not_false")
        self.assertEqual(self.writes(), [])

    def test_default_recovery_before_dispatch_cancels_stale_reactive_intent(self):
        state = self.run_guard(dns_bad=True, recover_dns_on_read=2)
        self.assertEqual(state["dns_status"], "refused_default_changed")
        self.assertEqual(self.writes(), [])

    def test_visible_service_change_before_dispatch_is_refused(self):
        state = self.run_guard(dns_bad=True, change_on_service_read=3,
                               service_read_change={"service_address": "10.170.51.31"})
        self.assertEqual(state["dns_status"], "refused_service_changed")
        self.assertEqual(self.writes(), [])

    def test_consistent_physical_change_still_invalidates_initial_authority(self):
        state = self.run_guard(dns_bad=True, change_on_service_read=2,
                               service_read_change={"address": "192.168.1.12", "low_ifa": "192.168.1.12", "high_ifa": "192.168.1.12"})
        self.assertEqual(state["dns_status"], "refused_safety")
        self.assertEqual(self.writes(), [])

    def test_retry_revalidates_competing_routes(self):
        state = self.run_guard(dns_bad=True, dns_stays_bad=True, republish=True,
                               after_first_strip={"vpn_specific": True})
        self.assertEqual(state["dns_status"], "refused_safety_changed")
        self.assertEqual(len(self.writes()), 1)

    def test_retry_revalidates_current_ifa(self):
        state = self.run_guard(dns_bad=True, dns_stays_bad=True, republish=True,
                               after_first_strip={"address": "192.168.1.12", "low_ifa": "192.168.1.12", "high_ifa": "192.168.1.12"})
        self.assertEqual(state["dns_status"], "refused_safety_changed")
        self.assertEqual(len(self.writes()), 1)

    def test_last_hop_race_is_detected_after_write_without_claiming_cas(self):
        state = self.run_guard(dns_bad=True, last_hop_change=True)
        self.assertEqual(state["dns_action_outcome"], "concurrent_state_changed")
        self.assertEqual(state["dns_status"], "refused_postwrite_change")
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(self.data["service_address"], "10.170.51.31")

    def test_pre_dispatch_timeout_releases_lock_and_next_cycle_runs(self):
        state = self.run_guard(dns_bad=True, hang_on_service_read=3)
        self.assertEqual(state["decision"], "probe_failed")
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.run_guard(hang_on_service_read=None)["decision"], "repaired_dns_stripped")

    def test_dns_action_audit_uses_real_monotonic_brackets(self):
        state = self.run_guard(dns_bad=True)
        self.assertEqual(state["dns_action_outcome"], "stripped")
        self.assertGreater(float(state["dns_action_dispatch_mono"]), 0)
        self.assertGreaterEqual(float(state["dns_action_result_mono"]), float(state["dns_action_dispatch_mono"]))
        self.assertGreater(state["last_dns_repair_at"], state["checked_at"])
        content = self.writes()[0][2]
        self.assertEqual([line for line in content.splitlines() if line.startswith("d.remove")],
                         ["d.remove Router", "d.remove ServerAddress"])
        self.assertNotIn("Global", content)
        self.assertNotIn("Setup", content)
        self.assertEqual(self.data.get("service_address", "10.170.51.30"), "10.170.51.30")
        logs = (self.root / "logs.jsonl").read_text()
        self.assertIn("dispatch_mono=", logs)

    def enable_prevention(self, mode="repair"):
        (self.root / "config").write_text("MODE=" + mode + "\nDNS_PREVENTIVE_STRIP=1\n")

    def test_prevention_is_disabled_by_default_and_invalid_values(self):
        self.assertEqual(self.run_guard()["dns_status"], "default_present")
        self.assertEqual(self.writes(), [])
        for value in ["2", "yes"]:
            (self.root / "config").write_text("MODE=repair\nDNS_PREVENTIVE_STRIP=" + value + "\n")
            self.assertEqual(self.run_guard()["dns_status"], "default_present")
            self.assertEqual(self.writes(), [])

    def test_opt_in_strips_bad_keys_with_default_present_then_is_idempotent(self):
        self.enable_prevention()
        state = self.run_guard()
        self.assertEqual(state["decision"], "stripped_preventive_dns")
        self.assertEqual(state["dns_trigger"], "preventive")
        self.assertEqual(state["dns_action_outcome"], "stripped")
        self.assertEqual(state["dns_preventive_count"], "1")
        self.assertEqual(state["dns_repair_count"], "0")
        self.assertEqual(state["last_dns_repair_at"], "never")
        self.assertEqual(len(self.writes()), 1)
        self.assertTrue(self.data["zt_clean"])
        self.assertEqual(self.data.get("service_address", "10.170.51.30"), "10.170.51.30")
        state = self.run_guard()
        self.assertEqual(state["dns_preventive_count"], "1")
        self.assertEqual(len(self.writes()), 1)

    def test_opt_in_missing_dns_remains_reactive_and_separately_counted(self):
        self.enable_prevention()
        state = self.run_guard(dns_bad=True)
        self.assertEqual(state["decision"], "repaired_dns_stripped")
        self.assertEqual(state["dns_trigger"], "reactive")
        self.assertEqual(state["dns_preventive_count"], "0")
        self.assertEqual(state["dns_repair_count"], "1")

    def test_opt_in_still_requires_expected_service_and_all_route_gates(self):
        cases = [{"service_absent": True}, {"service_iface": "feth777"},
                 {"service_router": "192.0.2.1"}, {"service_server": "192.0.2.1"},
                 {"service_truncated": True}, {"zt_iface": "en1"},
                 {"zt_mask": "255.255.0.0"}, {"vpn": True}, {"vpn_specific": True},
                 {"unknown_default": True}, {"foreign_physical_specific": True},
                 {"two_physical": True}, {"low_missing": True}, {"unknown_ifa": True}]
        self.enable_prevention()
        for change in cases:
            with self.subTest(change=change):
                self.data = {}
                (self.root / "writes.jsonl").write_text("")
                (self.root / "state/state").write_text("owned_routes=1\nowned_interface=en1\nowned_gateway=192.168.1.1\n")
                self.run_guard(**change)
                self.assertEqual(self.writes(), [])

    def test_opt_in_requires_prior_ownership_and_allow_default_false(self):
        self.enable_prevention()
        (self.root / "state/state").write_text("owned_routes=0\n")
        self.assertEqual(self.run_guard()["dns_status"], "refused_safety")
        self.assertEqual(self.writes(), [])
        (self.root / "zt.conf").write_text("allowDefault=1\n")
        self.assertEqual(self.run_guard()["decision"], "precondition_allow_default_not_false")
        self.assertEqual(self.writes(), [])

    def test_opt_in_observe_has_no_network_write(self):
        self.enable_prevention(mode="observe")
        self.assertEqual(self.run_guard()["dns_status"], "would_strip")
        self.assertEqual(self.writes(), [])

    def test_opt_in_visible_service_and_physical_changes_refuse_dispatch(self):
        self.enable_prevention()
        for change in [
            {"change_on_service_read": 3, "service_read_change": {"service_address": "10.170.51.31"}},
            {"change_on_service_read": 2, "service_read_change": {"address": "192.168.1.12", "low_ifa": "192.168.1.12", "high_ifa": "192.168.1.12"}},
            {"change_dns_on_read": 2, "dns_read_change": {"dns_bad": True}},
        ]:
            with self.subTest(change=change):
                self.data = {}
                (self.root / "writes.jsonl").write_text("")
                self.run_guard(**change)
                self.assertEqual(self.writes(), [])

    def test_opt_in_republication_is_not_counted_as_avoided_outage(self):
        self.enable_prevention()
        state = self.run_guard(republish=True)
        self.assertEqual(state["dns_action_outcome"], "republished_or_unchanged")
        self.assertEqual(state["dns_status"], "strip_failed_or_republished")
        self.assertEqual(state["dns_preventive_count"], "0")
        self.assertEqual(len(self.writes()), 1)

    def test_opt_in_timeout_and_next_cycle(self):
        self.enable_prevention()
        self.assertEqual(self.run_guard(hang_on_service_read=3)["decision"], "probe_failed")
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.run_guard(hang_on_service_read=None)["decision"], "stripped_preventive_dns")

    def test_opt_in_preserves_existing_owned_ifa_repair_path(self):
        self.enable_prevention()
        state = self.run_guard(low_ifa="192.168.1.9")
        self.assertEqual(state["decision"], "repaired_low")
        self.assertEqual([x[0] for x in self.writes()], ["route"])
        self.assertEqual(state["zt_route_interface"], "feth1924")

    def test_owned_stale_ifa_same_gateway_interface_and_idempotence(self):
        state = self.run_guard(low_ifa="192.168.1.9", high_ifa="192.168.1.9")
        self.assertEqual(state["decision"], "repaired_both")
        self.assertEqual(state["low_ifa"], "192.168.1.7")
        self.assertEqual(state["high_ifa"], "192.168.1.7")
        self.assertEqual(state["zt_route_interface"], "feth1924")
        self.assertEqual(len(self.writes()), 2)
        state = self.run_guard()
        self.assertEqual(state["decision"], "protected_by_physical_split_routes")
        self.assertEqual(len(self.writes()), 2)

    def test_ifa_refresh_independent_of_zt_bad_keys(self):
        self.assertEqual(self.run_guard(low_ifa="192.168.1.9", zt_clean=True)["decision"], "repaired_low")
        self.assertEqual(len(self.writes()), 1)

    def test_clean_zt_does_not_authorize_generic_repair(self):
        state = self.run_guard(zt_clean=True, low_missing=True, high_missing=True,
                               low_sentinel_gateway="127.0.0.1", low_sentinel_iface="lo0",
                               high_sentinel_gateway="127.0.0.1", high_sentinel_iface="lo0")
        self.assertEqual(state["decision"], "zt_state_not_bad")
        self.assertEqual(self.writes(), [])

    def test_foreign_sentinel_is_not_overridden_by_owned_stale_split(self):
        state = self.run_guard(low_ifa="192.168.1.9", low_sentinel_gateway="10.2.3.1",
                               low_sentinel_iface="utun6")
        self.assertEqual(state["decision"], "observe_nonphysical_route_active")
        self.assertEqual(self.writes(), [])

    def test_dynamic_physical_address(self):
        state = self.run_guard(address="192.168.1.12", low_ifa="192.168.1.7", high_ifa="192.168.1.7")
        self.assertEqual(state["decision"], "repaired_both")
        self.assertTrue(all(row[1][-1] == "192.168.1.12" for row in self.writes()))

    def test_healthy_idempotent(self):
        self.assertEqual(self.run_guard()["decision"], "protected_by_physical_split_routes")
        self.assertEqual(self.writes(), [])

    def test_unowned_stale_not_adopted(self):
        (self.root / "state/state").write_text("owned_routes=0\n")
        self.assertEqual(self.run_guard(low_ifa="192.168.1.9")["decision"], "observe_unowned_stale_ifa")
        self.assertEqual(self.writes(), [])

    def test_vpn_conflict_no_mutation(self):
        self.assertEqual(self.run_guard(low_ifa="192.168.1.9", vpn=True, dns_bad=True)["decision"], "observe_vpn_or_split_route_conflict")
        self.assertEqual(self.writes(), [])

    def test_remote_entry_gate(self):
        self.assertEqual(self.run_guard(zt_iface="en1", low_ifa="192.168.1.9")["decision"], "zt_route_not_target_interface")
        self.assertEqual(self.writes(), [])

    def test_registered_unplugged_adapter_is_not_a_probe_failure(self):
        self.assertEqual(self.run_guard(absent_service=True)["decision"], "protected_by_physical_split_routes")
        self.assertEqual(self.writes(), [])

    def test_registered_unplugged_adapter_does_not_block_dns_heal(self):
        state = self.run_guard(absent_service=True, dns_bad=True)
        self.assertEqual(state["decision"], "repaired_dns_stripped")
        self.assertEqual([x[0] for x in self.writes()], ["scutil"])

    def test_interface_inventory_failure_closes_gate(self):
        self.assertEqual(self.run_guard(fail="ifconfig")["decision"], "probe_failed")
        self.assertEqual(self.writes(), [])

    def test_ambiguous_physical_gate(self):
        self.assertEqual(self.run_guard(two_physical=True, low_ifa="192.168.1.9")["decision"], "observe_physical_route_ambiguous")
        self.assertEqual(self.writes(), [])

    def test_observe_does_not_strip_dns(self):
        (self.root / "config").write_text("MODE=observe\n")
        self.assertEqual(self.run_guard(dns_bad=True)["dns_status"], "would_strip")
        self.assertEqual(self.writes(), [])

    def test_observe_does_not_change_stale_routes(self):
        (self.root / "config").write_text("MODE=observe\n")
        self.assertEqual(self.run_guard(low_ifa="192.168.1.9")["decision"], "observe_would_repair_low")
        self.assertEqual(self.writes(), [])

    def test_observe_preserves_ipv6_fallback_without_writing(self):
        (self.root / "config").write_text("MODE=observe\nIPV6_REPAIR_INTERFACE=en1\nIPV6_REPAIR_GATEWAY=fe80::1\nIPV6_REPAIR_IPV4_GATEWAY=192.168.1.1\n")
        self.assertEqual(self.run_guard(ipv6_missing=True)["ipv6_repair_status"], "would_restore")
        self.assertEqual(self.writes(), [])

    def test_existing_ipv6_default_is_preserved(self):
        (self.root / "config").write_text("MODE=repair\nIPV6_REPAIR_INTERFACE=en1\nIPV6_REPAIR_GATEWAY=fe80::1\nIPV6_REPAIR_IPV4_GATEWAY=192.168.1.1\n")
        self.assertEqual(self.run_guard()["ipv6_repair_status"], "default_present")
        self.assertEqual(self.writes(), [])

    def test_route_timeout_is_bounded_and_next_cycle_runs(self):
        self.assertEqual(self.run_guard(hang="route")["decision"], "probe_failed")
        self.assertLess(self.elapsed, 7)
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.run_guard(hang=None)["decision"], "protected_by_physical_split_routes")

    def test_dns_acceptance_timeout(self):
        self.assertEqual(self.run_guard(dns_bad=True, hang="dscacheutil")["decision"], "probe_failed")
        self.assertLess(self.elapsed, 15)
        self.assertEqual([x[0] for x in self.writes()], ["scutil"])
        self.assertEqual(self.run_guard(hang=None)["decision"], "protected_by_physical_split_routes")

    def test_netstat_error_is_not_an_empty_table(self):
        self.assertEqual(self.run_guard(fail="netstat", low_ifa="192.168.1.9")["decision"], "probe_failed")
        self.assertEqual(self.writes(), [])

    def test_duplicate_split_is_not_owned(self):
        self.assertEqual(self.run_guard(duplicate=True, low_ifa="192.168.1.9")["decision"], "probe_failed")
        self.assertEqual(self.writes(), [])

    def test_unknown_ifa_is_not_repaired(self):
        self.assertEqual(self.run_guard(unknown_ifa=True)["decision"], "probe_failed")
        self.assertEqual(self.writes(), [])

    def test_mutation_nonstandard_exit_is_a_failure(self):
        self.assertEqual(self.run_guard(low_ifa="192.168.1.9", mutation_fail=True)["decision"], "repair_route_command_failed")


if __name__ == "__main__":
    unittest.main()
