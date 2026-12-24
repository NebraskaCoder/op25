#!/usr/bin/env python3
# Scripted scenarios for tk_capplus.py. No radio or GNU Radio needed: python3 tk_capplus_test.py
import tk_capplus as tk

class Clock:
    now = 1000.0
    def time(self):
        return self.now
clock = Clock()
tk.time = clock

class Msg:
    def __init__(self, m_type, slot, buf):
        self.t, self.s, self.b = m_type, slot, bytes(buf)
    def type(self):      return (1 << 16) + (self.t & 0xffff) if self.t >= 0 else 0xffff
    def arg1(self):      return self.s
    def to_string(self): return self.b

class Radio:
    def __init__(self, **cfg):
        self.tuned, self.slots = [], []
        chan = {'sysname': 'T', 'cc': 5, 'repeaters': {'1': 451.7, '2': 462.4}}
        chan.update(cfg)
        self.ctl = tk.rx_ctl(0, self.freq, None, self.fa, [chan])
        self.ctl.add_receiver(0, {'name': 'x', 'trunking_sysname': 'T'})
        self.rx = self.ctl.receivers[0]
        self.ctl.post_init()
        self.wait(1)
    def freq(self, p):   self.tuned.append(p['chan']); return True
    def fa(self, p):     self.slots.append(p['slotid'])
    def send(self, m, dt=0.06):
        clock.now += dt; self.ctl.process_qmsg(m)
    def wait(self, sec):
        for i in range(int(sec)): self.send(Msg(-1, 0, b''), 1.0)
    def status(self, rest, busy={}, cc=5, n=2):
        bits = sum(0x100 >> s for s in busy)
        b = [0x3e, 0x10, 0xc0 | rest, bits] + [busy[s] for s in sorted(busy)]
        for i in range(n): self.send(Msg(5, 0, (b + [0] * 10)[:10] + [cc]))
    def voice(self, slot, tg, src, svc=0x20, cc=5):
        self.send(Msg(3, slot, [4, 0x10, svc, 0, 0, tg, 1, src >> 8, src & 255, 0, 0, 0, cc]))
    def end(self, slot):
        self.send(Msg(4, slot, [0, 0x10, 0x20, 0, 0, 0, 0, 0, 0]))
    def at(self):        return self.rx.current_chan
    def tg(self):        return self.rx.call['tgid'] if self.rx.call else None

def test_follows_rest_channel():
    r = Radio(); assert r.at() == 1
    r.status(3); assert r.at() == 2
    clock.now += 1; r.status(1); assert r.at() == 1
def test_ignores_single_report_and_other_color_codes():
    r = Radio(); r.status(1); r.status(3, n=1); assert r.at() == 1
    clock.now += 1; r.status(3, cc=9); assert r.at() == 1
def test_stays_for_the_call_then_returns_to_rest():
    r = Radio(); r.status(1); r.voice(0, 10, 2055); assert r.tg() == 10 and r.slots[-1] == 1
    r.status(3, {1: 10}); assert r.at() == 1, "left during the call"
    r.end(0); r.status(3); assert r.at() == 1, "did not wait for a reply"
    r.voice(0, 10, 2074); assert r.tg() == 10 and r.rx.call['srcaddr'] == 2074
    r.end(0); r.wait(3); r.status(3); assert r.tg() is None and r.at() == 2
def test_second_call_does_not_interrupt():
    r = Radio(); r.status(1); r.voice(0, 10, 1); r.voice(1, 20, 2); assert r.tg() == 10 and r.slots[-1] == 1
def test_late_entry_from_status():
    r = Radio(); r.status(3); assert r.at() == 2; clock.now += 1
    r.status(1, {3: 30}); assert r.at() == 2 and r.tg() == 30
def test_blacklist_whitelist_and_encryption():
    r = Radio(); r.rx.system.blacklist = {10: None}; r.status(1); r.voice(0, 10, 1); assert r.tg() is None
    r.rx.system.blacklist = {}; r.rx.system.whitelist = {20: None}; r.voice(0, 10, 1); assert r.tg() is None
    r.voice(0, 20, 1); assert r.tg() == 20
    r = Radio(crypt_behavior=2); assert r.slots[-1] == tk.SLOTS_NONE; r.status(1); r.voice(0, 10, 1, 0x60); assert r.tg() is None
    r.status(3, {1: 10}); assert r.tg() is None and r.at() == 2, "followed an encrypted call"
    r = Radio(); r.status(1); r.voice(0, 10, 1, 0x60); assert r.rx.call['encrypted']
def test_flco_20_is_not_always_encrypted():
    r = Radio(crypt_behavior=2, cc=8); r.status(1, cc=8)
    r.send(Msg(7, 0, bytes.fromhex('20103000000e00001b') + b'\x08')); assert r.tg() == 14      # clear call heard on the air
    r = Radio(crypt_behavior=2, cc=6); r.status(1, cc=6)
    r.send(Msg(7, 0, bytes.fromhex('2010600000960036d0') + b'\x06')); assert r.tg() is None    # encrypted one
def test_searches_when_silent():
    r = Radio(); r.status(1); n = len(r.tuned); r.wait(4); assert len(r.tuned) == n; r.wait(1); assert r.at() == 2
    r.wait(5); assert r.at() == 1
def test_single_repeater_and_unknown_repeater():
    r = Radio(repeaters={'1': 464.8875}); r.wait(20); assert r.tuned == [1]
    r.status(5); assert r.at() == 1 and r.rx.unknown == {3}
def test_status_layout_from_the_air():
    assert tk.parse_status(bytes.fromhex('3e10c540960000000000')) == (5, [(2, 150)])    # talkgroup 150 on lsn 2
    assert tk.parse_status(bytes.fromhex('3e10c300008080000a00')) == (3, [])            # data call on lsn 1
def test_terminal_output():
    import json
    r = Radio(); r.status(1); r.voice(0, 10, 7)
    assert json.loads(r.ctl.to_json())['0']['frequency_data']['451700000']['tgids'] == [10, None]
    s = json.loads(r.ctl.get_chan_status()); assert s['0']['tgid'] == 10 and s['channels'] == ['0']
    assert json.loads(r.ctl.get_call_log())['log'][0]['rid'] == 7
    r.ctl.dump_tgids()

if __name__ == '__main__':
    tests = [(k, v) for k, v in list(globals().items()) if k.startswith('test_')]
    for name, fn in tests:
        fn(); print("PASS", name)
    print("%d passed" % len(tests))
