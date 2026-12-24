# MotoTRBO Capacity Plus trunking module
#
# This file is part of OP25
# 
# OP25 is free software; you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 3, or (at your option)
# any later version.
# 
# OP25 is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY
# or FITNESS FOR A PARTICULAR PURPOSE. See the GNU General Public
# License for more details.
# 
# You should have received a copy of the GNU General Public License
# along with OP25; see the file COPYING. If not, write to the Free
# Software Foundation, Inc., 51 Franklin Street, Boston, MA
# 02110-1301, USA.
#
# Capacity Plus has no control channel. Idle radios wait on the "rest channel", which
# is one timeslot of one repeater. A call starts right there and the rest channel then
# moves to another free slot. Every repeater that is transmitting announces where the
# rest channel is. A receiver which goes wherever the rest channel goes is therefore
# already in place when a call begins, so one tuner per system is enough.
#
# Slots are numbered across the whole system (LSN), two per repeater:
# repeater 1 has LSN 1 and 2, repeater 2 has LSN 3 and 4, and so on.

import sys
import ctypes
import time
import json
from collections import deque
from helper_funcs import *
from log_ts import log_ts

SEARCH_TIME   = 4.0  # seconds without hearing the system before trying the next repeater
HOLD_TIME     = 2.0  # seconds to wait for a reply after a transmission ends
CONFIRM_TIME  = 3.0  # a status report must be repeated within this many seconds to be believed
SETTLE_TIME   = 0.1  # seconds after tuning during which data may still be from the previous frequency
ACTIVE_TIME   = 1.5  # seconds a slot is shown as busy after it was last reported so
CALL_LOG_SIZE = 100  # calls held until the terminal collects them

SLOTS_NONE = 0       # values for set_slotid
SLOTS_BOTH = 3

def lsn_to_repeater(lsn):
    return (lsn + 1) // 2

def lsn_to_slot(lsn):   # 0 or 1
    return (lsn + 1) % 2

def parse_status(m_buf):
    """Capacity Plus system status, CSBK opcode 62. Returns (rest_lsn, [(lsn, tgid), ...]).
    Only the group voice calls are returned, not data and private calls."""
    rest  = get_ordinals(m_buf[2]) & 0x1f
    calls = []
    if get_ordinals(m_buf[2]) & 0x80:               # otherwise it continues an earlier block
        bitmap = get_ordinals(m_buf[3])
        pos = 4
        for lsn in range(1, 9):
            if bitmap & (0x100 >> lsn):
                if pos > 9:
                    break
                calls.append((lsn, get_ordinals(m_buf[pos])))
                pos += 1
    return rest, calls

class capplus_system(object):
    def __init__(self, config, debug=0):
        self.debug     = debug
        self.sysname   = str(from_dict(config, 'sysname', "Capacity Plus"))
        self.cc        = from_dict(config, 'cc', None)          # color code, all are accepted if not given
        self.cc        = int(self.cc) if self.cc is not None else None
        self.search_time    = float(from_dict(config, 'search_time', SEARCH_TIME))
        self.hold_time      = float(from_dict(config, 'hold_time', HOLD_TIME))
        self.crypt_behavior = int(from_dict(config, 'crypt_behavior', 1))   # 2 = do not follow encrypted calls
        self.blacklist = get_int_dict(config['blacklist'], self.sysname) if from_dict(config, 'blacklist', None) else {}
        self.whitelist = get_int_dict(config['whitelist'], self.sysname) if from_dict(config, 'whitelist', None) else None
        self.tgid_tags = get_tag_dict(config['tgid_tags_file'], self.sysname) if from_dict(config, 'tgid_tags_file', None) else {}
        self.rid_tags  = get_tag_dict(config['rid_tags_file'], self.sysname) if from_dict(config, 'rid_tags_file', None) else {}
        self.repeaters = {}
        for num, freq in from_dict(config, 'repeaters', {}).items():
            self.repeaters[int(num)] = get_frequency(freq)
            sys.stderr.write("%s [%s] Configuring repeater %d (lsn %d, %d), freq(%f)\n" % (log_ts.get(), self.sysname, int(num), int(num) * 2 - 1, int(num) * 2, self.repeaters[int(num)] / 1e6))
        self.lsn_info = {}      # lsn: {'tgid', 'srcaddr', 'time', 'count'}

    def is_wanted(self, tgid):
        if tgid in self.blacklist:
            return False
        return self.whitelist is None or tgid in self.whitelist

    def is_filtered(self):      # does anything have to be kept from the speaker?
        return bool(self.blacklist) or self.whitelist is not None or self.crypt_behavior > 1

    def get_tgid_tag(self, tgid):
        return self.tgid_tags.get(tgid, "")

    def get_rid_tag(self, rid):
        return self.rid_tags.get(rid, "")

class capplus_receiver(object):
    def __init__(self, msgq_id, system, ctl, name=""):
        self.msgq_id   = msgq_id
        self.system    = system
        self.ctl       = ctl
        self.name      = name
        self.debug     = ctl.debug
        self.current_chan  = None       # repeater number. This and the next three are also set by multi_rx.py
        self.current_state = 0
        self.current_type  = -1
        self.tune_time     = 0
        self.rest_lsn  = None
        self.last_pdu  = 0              # time this system was last heard
        self.pdu_count = 0
        self.call      = None           # {'lsn', 'tgid', 'srcaddr', 'encrypted', 'last', 'ended'}
        self.crypt_tgid = {}            # slot: time an encrypted call was last heard there
        self.reports   = {}             # unconfirmed status reports
        self.unknown   = set()          # repeaters we were told of but have no frequency for
        self.slots     = None

    def set_debug(self, dbglvl):
        self.debug = dbglvl

    def log(self, level, text):
        if self.debug >= level:
            sys.stderr.write("%s [%d] %s: %s\n" % (log_ts.get(), self.msgq_id, self.system.sysname, text))

    def post_init(self):
        self.tune(min(self.system.repeaters))

    def set_slots(self, slots):
        if slots != self.slots:
            self.slots = slots
            self.ctl.fa_ctrl({'tuner': self.msgq_id, 'cmd': 'set_slotid', 'slotid': slots})

    def idle_slots(self):
        self.set_slots(SLOTS_NONE if self.system.is_filtered() else SLOTS_BOTH)

    def tune(self, repeater):
        now = time.time()
        if self.ctl.frequency_set({'tuner': self.msgq_id, 'freq': self.system.repeaters[repeater], 'chan': repeater, 'time': now}) is False:
            self.log(1, "unable to tune to repeater %d" % repeater)
            self.slots = None                       # multi_rx.py changes it when tuning fails
        self.current_chan = repeater
        self.tune_time = now
        self.reports = {}
        self.idle_slots()

    def confirmed(self, key, now):
        """Status messages reach us without a CRC check, so wait until two of them agree"""
        seen = self.reports.get(key, 0)
        self.reports[key] = now
        return (now - seen) < CONFIRM_TIME

    # what the system tells us

    def rest_report(self, lsn, now):
        if lsn == 0 or lsn > 16 or not self.confirmed(('rest', lsn), now):
            return
        if lsn != self.rest_lsn:
            self.log(2, "rest channel is lsn(%d), repeater %d" % (lsn, lsn_to_repeater(lsn)))
            self.rest_lsn = lsn
            for key in [k for k in self.reports if k[0] == 'rest' and k[1] != lsn]:
                del self.reports[key]

    def call_report(self, lsn, tgid, now):          # from the system status, any repeater
        if tgid == 0 or not self.confirmed(('call', lsn, tgid), now):
            return
        info = self.system.lsn_info.get(lsn)
        if info is None or info['tgid'] != tgid or (now - info['time']) > ACTIVE_TIME:
            self.log(5, "lsn(%d) is busy with tg(%d)" % (lsn, tgid))
            self.system.lsn_info[lsn] = {'tgid': tgid, 'srcaddr': None, 'time': now, 'count': (info['count'] if info else 0) + 1}
        info = self.system.lsn_info[lsn]
        info['time'] = now
        if self.call is not None and self.call['lsn'] == lsn and self.call['tgid'] == tgid:
            if not self.call['ended']:
                self.call['last'] = now
        elif lsn_to_repeater(lsn) == self.current_chan:
            self.voice(lsn_to_slot(lsn), tgid, None, False, now)

    def voice(self, slot, tgid, srcaddr, encrypted, now):   # voice call on the repeater we are tuned to
        lsn = self.current_chan * 2 - 1 + slot
        if encrypted:
            self.crypt_tgid[slot] = now
        elif srcaddr is None and (now - self.crypt_tgid.get(slot, 0)) < CONFIRM_TIME:
            encrypted = True                        # the system status does not tell
        info = self.system.lsn_info.setdefault(lsn, {'tgid': tgid, 'srcaddr': None, 'time': now, 'count': 1})
        info.update({'tgid': tgid, 'time': now})
        if srcaddr is not None:
            info['srcaddr'] = srcaddr

        if self.call is not None and self.call['lsn'] == lsn and self.call['tgid'] == tgid:
            self.call.update({'last': now, 'ended': False, 'encrypted': self.call['encrypted'] or encrypted})
            if srcaddr is not None and srcaddr != self.call['srcaddr']:
                self.call['srcaddr'] = srcaddr
                self.log_call()
            if self.call['encrypted'] and self.system.crypt_behavior > 1:
                self.release("encrypted")
            return
        if self.call is not None and self.call['lsn'] != lsn:
            return                                  # busy with a call on the other slot
        if not self.system.is_wanted(tgid) or (encrypted and self.system.crypt_behavior > 1):
            return
        self.call = {'lsn': lsn, 'tgid': tgid, 'srcaddr': srcaddr, 'encrypted': encrypted, 'last': now, 'ended': False}
        self.set_slots(slot + 1)
        self.log_call()

    def voice_end(self, slot, now):
        if self.call is not None and lsn_to_slot(self.call['lsn']) == slot:
            self.call.update({'last': self.call['last'] if self.call['ended'] else now, 'ended': True})

    def release(self, why):
        self.log(2, "leaving tg(%d), %s" % (self.call['tgid'], why))
        self.call = None
        self.idle_slots()

    def log_call(self):
        c = self.call
        self.log(1, "voice call: tg(%d) %s, radio(%s) %s, repeater %d, slot(%d), freq(%f)%s" % (c['tgid'], self.system.get_tgid_tag(c['tgid']),
                 c['srcaddr'] if c['srcaddr'] is not None else "-", self.system.get_rid_tag(c['srcaddr']), self.current_chan, lsn_to_slot(c['lsn']) + 1,
                 self.system.repeaters[self.current_chan] / 1e6, ", encrypted" if c['encrypted'] else ""))
        if c['srcaddr'] is not None:
            self.ctl.log_call(self, c)

    # decide where to be

    def update(self, now):
        if self.call is not None and (now - self.call['last']) > self.system.hold_time:
            self.release("call ended" if self.call['ended'] else "signal lost")
        if self.call is not None:
            return
        if (now - max(self.last_pdu, self.tune_time)) > self.system.search_time:
            self.rest_lsn = None
            if len(self.system.repeaters) > 1:
                nums = sorted(self.system.repeaters)
                nxt  = nums[(nums.index(self.current_chan) + 1) % len(nums)]
                self.log(5, "nothing heard, trying repeater %d" % nxt)
                self.tune(nxt)
            return
        if self.rest_lsn is not None and lsn_to_repeater(self.rest_lsn) != self.current_chan:
            repeater = lsn_to_repeater(self.rest_lsn)
            if repeater in self.system.repeaters:
                self.log(2, "following rest channel to repeater %d, freq(%f)" % (repeater, self.system.repeaters[repeater] / 1e6))
                self.tune(repeater)
            elif repeater not in self.unknown:
                self.unknown.add(repeater)
                self.log(0, "rest channel moved to repeater %d (lsn %d) which has no frequency configured" % (repeater, self.rest_lsn))

    def process_qmsg(self, msg):
        m_type = ctypes.c_int16(msg.type() & 0xffff).value
        m_slot = int(msg.arg1()) & 0x1
        m_buf  = msg.to_string()
        now    = time.time()
        if m_type >= 0 and (now - self.tune_time) > SETTLE_TIME:
            self.process_pdu(m_type, m_slot, m_buf, now)
        self.update(now)

    def process_pdu(self, m_type, m_slot, m_buf, now):
        cc_pos = {0: 4, 3: 12, 5: 10, 7: 9}.get(m_type) # color code follows the message itself
        if m_type == 4:                                 # terminator has none
            if self.call is not None:
                self.voice_end(m_slot, now)
            return
        if cc_pos is None or len(m_buf) <= cc_pos:
            return
        if self.system.cc is not None and get_ordinals(m_buf[cc_pos]) != self.system.cc:
            return

        b0  = get_ordinals(m_buf[0])
        fid = get_ordinals(m_buf[1])
        if m_type == 0:                                 # short LC
            if b0 != 15:
                return
            self.rest_report(get_ordinals(m_buf[2]) & 0x1f, now)
        elif m_type == 5:                               # CSBK
            if fid != 0x10 or (b0 & 0x3f) not in (59, 62):
                return
            if (b0 & 0x3f) == 62:
                rest, calls = parse_status(m_buf)
                self.rest_report(rest, now)
                for lsn, tgid in calls:
                    self.call_report(lsn, tgid, now)
            else:
                self.rest_report(get_ordinals(m_buf[2]) & 0x1f, now)
        else:                                           # voice header or embedded LC
            flco = b0 & 0x3f
            if flco not in (0, 4, 0x20) or fid not in (0, 0x10):    # group calls
                return
            tgid      = get_ordinals(m_buf[3:6])
            srcaddr   = get_ordinals(m_buf[7:9])        # 16 bits, the byte before it is used for the rest channel
            encrypted = bool(get_ordinals(m_buf[2]) & 0x40)
            if tgid == 0 or tgid > 255:
                return                                  # talkgroups are 8 bits, so this one is damaged
            self.voice(m_slot, tgid, srcaddr, encrypted, now)
        self.last_pdu = now
        self.pdu_count += 1

    # terminal support

    def to_json(self):
        now = time.time()
        d = { 'type': 'trbo', 'system': self.system.sysname, 'secondary': "", 'frequencies': {}, 'frequency_data': {}, 'adjacent_data': {}, 'last_tsbk': self.last_pdu }
        d['top_line'] = "Capacity Plus  CC %s  Rest lsn %s  pdus %d" % (self.system.cc if self.system.cc is not None else "-", self.rest_lsn if self.rest_lsn is not None else "-", self.pdu_count)
        for num, freq in sorted(self.system.repeaters.items()):
            infos  = [self.system.lsn_info.get(num * 2 - 1), self.system.lsn_info.get(num * 2)]
            active = [i if i and (now - i['time']) <= ACTIVE_TIME else None for i in infos]
            last   = max([i['time'] for i in infos if i] + [0])
            ago    = "Now" if any(active) else "Never" if last == 0 else "%.1fm" % ((now - last) / 60.0)
            tgids  = [i['tgid'] if i else None for i in active]
            srcs   = [i['srcaddr'] if i else None for i in active]
            count  = sum(i['count'] for i in infos if i)
            is_rest = self.rest_lsn is not None and lsn_to_repeater(self.rest_lsn) == num
            d['frequency_data'][freq] = { 'type': 'control' if is_rest and not any(active) else 'voice', 'tgids': tgids, 'tags': [self.system.get_tgid_tag(t) for t in tgids],
                                          'srcaddrs': srcs, 'srctags': [self.system.get_rid_tag(s) for s in srcs], 'last_activity': ago, 'mode': None, 'counter': count }
            d['frequencies'][freq] = '- %f  repeater %d %s [ %s | %s ]  %s  count %d' % (freq / 1e6, num, "rest " if is_rest else "     ",
                                          tgids[0] if tgids[0] is not None else "-", tgids[1] if tgids[1] is not None else "-", ago, count)
        return json.dumps(d)

    def get_status(self):
        c = self.call
        if c is not None:
            tag = self.system.get_tgid_tag(c['tgid'])
        else:
            tag = "Rest Channel" if self.rest_lsn is not None else "Searching"
        return json.dumps({ 'freq': self.system.repeaters[self.current_chan], 'tdma': lsn_to_slot(c['lsn']) + 1 if c else None, 'tgid': c['tgid'] if c else None,
                            'system': self.system.sysname, 'tag': tag, 'srcaddr': (c['srcaddr'] or 0) if c else 0, 'srctag': self.system.get_rid_tag(c['srcaddr']) if c else "",
                            'svcopts': 0, 'hold_tgid': 0, 'encrypted': 1 if c and c['encrypted'] else 0, 'mode': None, 'stream': None, 'msgqid': self.msgq_id })

class rx_ctl(object):
    def __init__(self, debug=0, frequency_set=None, nbfm_ctrl=None, fa_ctrl=None, chans={}):
        self.frequency_set = frequency_set
        self.fa_ctrl   = fa_ctrl
        self.debug     = debug
        self.receivers = {}
        self.systems   = {}
        self.call_log  = deque(maxlen=CALL_LOG_SIZE)
        for cfg in chans:
            system = capplus_system(cfg, debug)
            if len(system.repeaters) == 0:
                sys.stderr.write("%s [%s] No repeaters defined, ignoring system\n" % (log_ts.get(), system.sysname))
                continue
            self.systems[system.sysname] = system
        if len(self.systems) == 0:
            sys.stderr.write("%s Trunking has no valid systems, aborting\n" % (log_ts.get()))
            exit(1)

    def set_debug(self, dbglvl):
        self.debug = dbglvl
        for rcvr in self.receivers.values():
            rcvr.set_debug(dbglvl)

    def add_receiver(self, msgq_id, config, meta_q = None, freq = 0):
        sysname = from_dict(config, 'trunking_sysname', None)
        if sysname is None and len(self.systems) == 1:
            sysname = list(self.systems)[0]
        if sysname not in self.systems:
            sys.stderr.write("%s [%d] trunking_sysname '%s' is not a configured system, channel is not trunked\n" % (log_ts.get(), msgq_id, sysname))
            return
        self.receivers[msgq_id] = capplus_receiver(msgq_id, self.systems[sysname], self, from_dict(config, 'name', "chan[%d]" % msgq_id))

    def post_init(self):
        for rcvr in self.receivers.values():
            rcvr.post_init()

    def process_qmsg(self, msg):
        m_proto = ctypes.c_int16(msg.type() >> 16).value    # upper 16 bits of msg.type() is signed protocol
        m_type  = ctypes.c_int16(msg.type() & 0xffff).value # lower 16 bits of msg.type() is signed message type
        if (m_proto != 1) and (m_type != -1):               # DMR m_proto=1 except for timeout when m_proto=0
            return
        m_rxid = int(msg.arg1()) >> 1
        if m_rxid in self.receivers:
            self.receivers[m_rxid].process_qmsg(msg)

    def log_call(self, rcvr, call):
        self.call_log.append({ "time": time.time(), "sysid": 0, "rcvr": rcvr.msgq_id, "rcvrtag": rcvr.name, "freq": rcvr.system.repeaters[rcvr.current_chan],
                               "slot": lsn_to_slot(call['lsn']) + 1, "prio": 0, "tgid": call['tgid'], "tgtag": rcvr.system.get_tgid_tag(call['tgid']),
                               "rid": call['srcaddr'], "rtag": rcvr.system.get_rid_tag(call['srcaddr']) })

    def get_call_log(self):
        d = {'json_type': 'call_log', 'log': []}
        while self.call_log:                                # deque append/popleft are thread safe
            d['log'].append(self.call_log.popleft())
        return json.dumps(d)

    def get_chan_status(self):
        d = {'json_type': 'channel_update', 'channels': [str(rx_id) for rx_id in self.receivers]}
        for rx_id, rcvr in self.receivers.items():
            d[str(rx_id)] = json.loads(rcvr.get_status())
            d[str(rx_id)]['name'] = rcvr.name
        return json.dumps(d)

    def to_json(self):
        d = {'json_type': 'trunk_update', 'nac': 0}
        for rx_id, rcvr in self.receivers.items():
            d[rx_id] = json.loads(rcvr.to_json())
        return json.dumps(d)

    def ui_command(self, cmd, data, msgq_id):
        pass                                                # hold, skip and lockout are not supported

    def dump_tgids(self):
        for system in self.systems.values():
            sys.stderr.write("%s [%s] talkgroups heard: %s\n" % (log_ts.get(), system.sysname, sorted(set(i['tgid'] for i in system.lsn_info.values()))))
