#!/bin/sh
# -*- mode: Python -*-
""":"
exec "$(cat "$(dirname "$0")/op25_python" 2>/dev/null || echo python3)" "$0" "$@"
":"""
#
# Hunt for DMR systems with a wideband SDR.
#
# Every active channel in the tuned window is checked for DMR at once, and everything is
# logged as it happens. Commands may be typed, or appended to the command file by someone else.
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
import argparse
import collections
import ctypes
import json
import multiprocessing as mp
import os
import queue
import select
import sys
import threading
import time
import numpy as np

BLOCK    = 0.5      # seconds analyzed at a time
HOP      = 0.4      # seconds between blocks, so that nothing falls in a gap
CH_RATE  = 48000
SPS      = CH_RATE // 4800
MIN_SNR  = 6.0      # dB above the noise floor before a channel is looked at
MAX_CHANS = 120     # busiest channels looked at per block
BANDS = {           # window centers, MHz. Repeater outputs only where the band plan has them.
    'uhf': [452.5, 462.5],
    'uhfin': [457.5, 467.5],
    'vhf': [154.5, 159.0],
    '800': [855.0, 862.5],
    '900': [937.5],
}
BS_VOICE, MS_VOICE = 0x755fd7df75f7, 0x7f7d5dd57dfd     # the data syncs are the inverse of these
HELP = "commands: next | hold | go | tune MHZ | dwell SECONDS | skip MHZ | watch MHZ | list | quit"

# ---------------------------------------------------------------- per channel worker (separate process)
_w = {}

def _worker_init():
    import signal
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    from gnuradio import gr, blocks, filter
    import gnuradio.op25_repeater as op25_repeater
    _w.update(gr=gr, blocks=blocks, op25=op25_repeater,
              rrc=np.array(filter.firdes.root_raised_cosine(1.0, CH_RATE, 4800, 0.2, 7 * SPS + 1), np.float32))
    for name, magic in (('bs', BS_VOICE), ('ms', MS_VOICE)):
        s = np.array([3.0 if (magic >> (46 - 2 * i)) & 3 == 1 else -3.0 for i in range(24)], np.float32)
        _w[name] = s - s.mean()

def _find_sync(fm, pat):
    """sample positions where the sync (or its inverse) is present, and the sign of each"""
    n = len(fm) - 23 * SPS
    c, s, ss = np.zeros(n, np.float32), np.zeros(n, np.float32), np.zeros(n, np.float32)
    for i in range(24):
        v = fm[i * SPS: i * SPS + n]
        c += pat[i] * v
        s += v
        ss += v * v
    p2 = float((pat ** 2).sum())
    rho = c / np.sqrt(np.maximum(ss - s * s / 24, 1e-6) * p2)
    hit = np.flatnonzero((np.abs(rho) > 0.9) & (np.abs(c) / p2 > 0.6) & (np.abs(c) / p2 < 1.6))
    out = []
    while len(hit):
        near = hit[hit < hit[0] + 2 * SPS]
        best = near[np.argmax(np.abs(rho[near]))]
        out.append((int(best), 1 if rho[best] > 0 else -1))
        hit = hit[hit > best + 2 * SPS]
    return out

def analyze(job):
    freq, snr, iq = job
    fm = np.angle(iq[1:] * np.conj(iq[:-1])) * (CH_RATE / (2 * np.pi * 648.0))
    fm = np.convolve(fm, _w['rrc'], 'same').astype(np.float32)
    bs = _find_sync(fm, _w['bs'])
    ms = _find_sync(fm, _w['ms'])
    r = {'freq': freq, 'snr': snr, 'bs': [p / CH_RATE for p, _ in bs], 'ms': len(ms),
         'voice': sum(1 for _, s in bs if s > 0), 'msgs': []}
    if bs:
        gr = _w['gr']
        q = gr.msg_queue(0)
        tb = gr.top_block()
        pad = np.zeros(120 * SPS, np.float32)      # flush the demodulator's delay
        src = _w['blocks'].vector_source_f(np.concatenate((pad, fm, pad)).tolist(), False)
        tb.connect(src, _w['op25'].dmr_burst_demod_ff(CH_RATE, 4800),
                   _w['op25'].fsk4_slicer_fb(0, 0, [-2.0, 0.0, 2.0, 4.0]),
                   _w['op25'].frame_assembler('', 0, 0, q))
        tb.run()
        while not q.empty_p():
            m = q.delete_head()
            if ctypes.c_int16(m.type() >> 16).value == 1:
                r['msgs'].append((ctypes.c_int16(m.type() & 0xffff).value, int(m.arg1()) & 1, bytes(m.to_string())))
    return r

# ---------------------------------------------------------------- what the messages mean
def capplus_calls(b):
    """calls in progress according to a Capacity Plus status block: [(slot, 'voice' or 'data', id), ...]
    Slots are numbered across the whole system, two per repeater. One bitmap covers group voice with
    8 bit talkgroups, then an optional second one covers private and data calls with 16 bit ids."""
    calls = []
    if not b[2] & 0x80:                                 # continuation of an earlier block
        return calls
    pos = 4
    for slot in range(1, 9):
        if b[3] & (0x100 >> slot):
            calls.append((slot, 'voice', b[pos] if pos < 10 else None))
            pos += 1
    # next byte has always been zero so far, presumably voice on slots 9 and up
    if pos < 8 and b[pos] == 0 and b[pos + 1] & 0x80:
        bits, pos = b[pos + 2], pos + 3
        for slot in range(1, 9):
            if bits & (0x100 >> slot):
                calls.append((slot, 'data', (b[pos] << 8) + b[pos + 1] if pos + 1 < 10 else None))
                pos += 2
    return calls

def interpret(t, b):
    """returns (system type or None, color code or None, {details})"""
    if t == 0 and len(b) >= 5:                          # short link control
        slco, cc = b[0], b[4]
        if slco == 15:
            return 'Capacity Plus', cc, {'rest': b[2] & 0x1f}
        if slco in (9, 10):
            return 'Connect Plus', cc, {'net': (b[1] << 4) + (b[2] >> 4), 'site': ((b[2] & 0xf) << 4) + (b[3] >> 4)}
        if slco in (2, 3):
            return 'Tier III', cc, {}
        if slco == 8:
            return 'Hytera XPT', cc, {}
        return None, cc, {}
    if t == 5 and len(b) >= 11:                         # control block
        op, fid, cc = b[0] & 0x3f, b[1], b[10]
        if fid == 0x10 and op == 62:
            return 'Capacity Plus', cc, {'rest': b[2] & 0x1f, 'calls': capplus_calls(b)}
        if fid == 0x10 and op == 59:
            return 'Capacity Plus', cc, {'rest': b[2] & 0x1f}
        if fid == 6 and op in (1, 3):
            return 'Connect Plus', cc, {}
        if fid == 0x68 and op in (0x3a, 0x3b):
            return 'Hytera XPT', cc, {}
        if fid == 0 and op in (25, 40):
            return 'Tier III', cc, {}
        return None, cc, {}
    if t in (3, 7) and len(b) >= 10:                    # voice link control
        flco, fid, cc = b[0] & 0x3f, b[1], b[12] if t == 3 and len(b) > 12 else b[9]
        d = {'tg': int.from_bytes(b[3:6], 'big'), 'src': int.from_bytes(b[6:9], 'big'), 'enc': bool(b[2] & 0x40)}
        if fid == 0x10 and flco in (4, 7):
            d['src'] &= 0xffff
            return 'Capacity Plus', cc, d
        if flco in (0, 3):
            return None, cc, d
    return None, None, {}

# ---------------------------------------------------------------- hunter
class Hunter:
    def __init__(self, args):
        self.args = args
        self.log_file = open(args.log, 'a', buffering=1)
        self.events = open(os.path.splitext(args.log)[0] + '.jsonl', 'a', buffering=1)
        self.state_file = os.path.splitext(args.log)[0] + '_found.json'
        self.lock = threading.Lock()
        self.known = self.read_known(args.known)
        self.chans = {}
        self.skip = set()
        self.watch = {}             # always looked at, however weak: {frequency: best level lately}
        self.dropped = 0
        self.commands = queue.Queue()
        if os.path.exists(self.state_file):
            for k, v in json.load(open(self.state_file)).items():
                v.update(_starts=[], _end=-9.0)         # stream times of an earlier run
                self.chans[int(k)] = v

    def log(self, kind, text, **data):
        line = "%s %-7s %s" % (time.strftime('%H:%M:%S'), kind, text)
        with self.lock:
            print(line, flush=True)
            self.log_file.write(line + "\n")
            if data:
                self.events.write(json.dumps(dict(data, time=time.time(), event=kind)) + "\n")

    @staticmethod
    def read_known(fn):
        known = []
        if fn and os.path.exists(fn):
            for line in open(fn, encoding='utf-8'):
                v = line.rstrip("\n").split("\t")
                try:
                    known.append((int(round(float(v[0]) * 1e6)), v[1]))
                except (IndexError, ValueError):
                    continue
        return known

    def name(self, f):
        names = list(dict.fromkeys(n for k, n in self.known if abs(k - f) < 3000))
        return " / ".join(names) if names else ("*** NOT LISTED ***" if self.known else "")

    def save(self):
        tmp = self.state_file + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(self.chans, f, indent=1)
        os.replace(tmp, self.state_file)

    # one channel's results for one block; t0 is the block's stream time in seconds
    def result(self, r, t0):
        f = r['freq']
        if r['ms'] and not r['bs']:
            c = self.chans.setdefault(f, self.new_chan(r))
            if not c.get('ms'):
                c['ms'] = True
                self.log('MOBILE', "%.4f MHz  DMR radios or simplex, %d dB  %s" % (f / 1e6, r['snr'], self.name(f)), freq=f)
            return
        if not r['bs']:
            return
        c = self.chans.setdefault(f, self.new_chan(r))
        c['last'] = time.time()
        c['snr'] = max(c['snr'], r['snr'])
        if not c.get('bs'):
            c['bs'] = True
            self.log('NEW', "%.4f MHz  DMR repeater, %d dB  %s" % (f / 1e6, r['snr'], self.name(f)), freq=f, snr=r['snr'])

        votes, talk = collections.Counter(), {}
        for t, slot, b in r['msgs']:
            kind, cc, d = interpret(t, b)
            if cc:
                votes['cc', cc] += 1
            if kind:
                votes['type', kind] += 1
            for key in ('rest', 'net', 'site'):
                if key in d:
                    votes[key, d[key]] += 1
            for call in d.get('calls', []):
                votes['call', call] += 1
            if 'tg' in d and d['tg']:
                talk[slot, d['tg'], d['src'], d['enc']] = talk.get((slot, d['tg'], d['src'], d['enc']), 0) + (3 if t == 3 else 1)
        # crc failures are not flagged by the decoder, so only believe what is repeated
        tally = c['votes']
        for (key, val), n in votes.items():
            if key == 'call':
                continue
            tally.setdefault(key, {})
            tally[key][str(val)] = tally[key].get(str(val), 0) + n
        for key in ('type', 'cc', 'net', 'site'):
            if key in tally:
                val, n = max(tally[key].items(), key=lambda x: x[1])
                if n >= 4 and c.get(key) != val:
                    c[key] = val
                    c['dirty'] = True
        rest = [(n, v) for (k, v), n in votes.items() if k == 'rest']
        if rest and c.get('type') == 'Capacity Plus' and max(rest)[0] >= 2:
            v = max(rest)[1]
            if c.get('rest') not in (None, v):
                self.log('REST', "%.4f MHz  says rest channel moved: slot %s -> %d" % (f / 1e6, c['rest'], v), freq=f, rest=v)
            c['rest'] = v
        if c.pop('dirty', False):
            self.log('ID', "%.4f MHz  %s  %s" % (f / 1e6, self.describe(c), self.name(f)), freq=f, **{k: c.get(k) for k in ('type', 'cc', 'net', 'site', 'rest')})

        # calls anywhere in a Capacity Plus system, as announced by this repeater
        for (key, val), n in votes.items():
            if key != 'call' or n < 2 or c.get('type') != 'Capacity Plus':
                continue
            slot, kind, ident = val
            seen = "%s/%s/%s" % val
            if time.time() - c['calls'].get(seen, 0) > 3:
                self.log('CALL', "%.4f MHz  says slot %d (repeater %d) busy: %s" % (f / 1e6, slot, (slot + 1) // 2,
                         "TALKGROUP %s" % ident if kind == 'voice' else "data or private call to %s" % ident), freq=f, slot=slot, call=kind, id=ident)
                if kind == 'voice' and ident is not None:
                    c['tgs'][str(ident)] = c['tgs'].get(str(ident), 0) + 1
            c['calls'][seen] = time.time()

        for (slot, tg, src, enc), n in talk.items():
            key = "%d/%d/%d" % (slot, tg, src)
            if n >= 2 and time.time() - c['calls'].get(key, 0) > 5:
                self.log('VOICE', "%.4f MHz  slot %d  talkgroup %d  radio %d%s" % (f / 1e6, slot + 1, tg, src, "  ENCRYPTED" if enc else ""), freq=f, tg=tg, src=src, enc=enc)
            if n >= 2:
                c['calls'][key] = time.time()
                c['tgs'][str(tg)] = c['tgs'].get(str(tg), 0) + 1

        # beacon timing, from the start of each transmission
        for p in r['bs']:
            t = t0 + p
            if t > c['_end'] + 0.3:
                c['_starts'] = (c['_starts'] + [t])[-6:]
                c['_begin'] = t
                self.beacon(f, c)
            c['_end'] = max(c['_end'], t)

    def beacon(self, f, c):
        gaps = np.diff(c['_starts'])
        if len(gaps) >= 3 and np.ptp(gaps[-3:]) < 0.12 and np.mean(gaps[-3:]) < 30:
            period = float(np.mean(gaps[-3:]))
            if abs(period - c.get('beacon', 0)) > 0.15:
                c['beacon'] = round(period, 2)
                self.log('BEACON', "%.4f MHz  transmits every %.2f seconds  %s" % (f / 1e6, period, self.name(f)), freq=f, period=period)

    def new_chan(self, r):
        return {'first': time.time(), 'last': time.time(), 'snr': r['snr'], 'votes': {}, 'calls': {}, 'tgs': {}, '_starts': [], '_end': -9.0}

    @staticmethod
    def describe(c):
        s = c.get('type') or ('DMR' if c.get('bs') else 'DMR mobile/simplex')
        if c.get('cc'):
            s += "  color code %s" % c['cc']
        if c.get('type') == 'Connect Plus' and c.get('net'):
            s += "  network %s site %s" % (c['net'], c.get('site'))
        if c.get('type') == 'Capacity Plus' and c.get('rest') is not None:
            s += "  rest slot %s (repeater %d)" % (c['rest'], (int(c['rest']) + 1) // 2)
        return s

    def list(self):
        rows = sorted(self.chans.items())
        self.log('LIST', "%d DMR channels found so far" % len(rows))
        for f, c in rows:
            self.log('LIST', "%.4f  %2d dB  %-48s %s%s%s" % (f / 1e6, c['snr'], self.describe(c), self.name(f),
                     "  beacon %.2fs" % c['beacon'] if c.get('beacon') else "", "  tgs " + ",".join(sorted(c['tgs'], key=int)) if c['tgs'] else ""))

    # ------------------------------------------------------------ radio
    def open_radio(self):
        from gnuradio import gr
        import osmosdr
        rate = self.args.rate
        hop, block = int(rate * HOP), int(rate * BLOCK)
        self.blocks = queue.Queue(3)
        hunter = self

        class Sink(gr.sync_block):
            def __init__(self):
                gr.sync_block.__init__(self, 'hunt_sink', [np.complex64], None)
                self.buf, self.n, self.total, self.flush = np.empty(block, np.complex64), 0, 0, 0
            def work(self, input_items, output_items):
                x = input_items[0]
                used = 0
                while used < len(x):
                    if self.flush:
                        k = min(self.flush, len(x) - used)
                        self.flush -= k
                        self.n = 0
                    else:
                        k = min(block - self.n, len(x) - used)
                        self.buf[self.n:self.n + k] = x[used:used + k]
                        self.n += k
                    used += k
                    self.total += k
                    if self.n == block:
                        try:
                            hunter.blocks.put_nowait((hunter.center, (self.total - block) / rate, self.buf.copy()))
                        except queue.Full:
                            hunter.dropped += 1
                        self.buf[:block - hop] = self.buf[hop:].copy()
                        self.n = block - hop
                return len(x)

        self.src = osmosdr.source(self.args.device)
        self.src.set_sample_rate(rate)
        self.src.set_gain_mode(False, 0)
        for g in self.args.gains.split(','):
            name, val = g.split(':')
            self.src.set_gain(int(val), name)
        self.sink = Sink()
        self.tb = gr.top_block()
        self.tb.connect(self.src, self.sink)

    def tune(self, mhz):
        self.center = mhz * 1e6
        self.src.set_center_freq(self.center)
        self.sink.flush = int(self.args.rate * 0.15)    # let the tuner settle
        while not self.blocks.empty():
            self.blocks.get_nowait()

    # find channels with something on them, and cut each out of the block
    def extract(self, center, x):
        rate, n = self.args.rate, len(x)
        N = 4096
        k = n // N
        psd = np.abs(np.fft.fft(x[:k * N].reshape(k, N) * np.hanning(N).astype(np.float32), axis=1)) ** 2
        psd = np.fft.fftshift(psd, axes=1)
        m = max(1, int(0.02 * rate / N))                # average over 20 ms, so short bursts still show
        psd = psd[:k // m * m].reshape(k // m, m, N).mean(1)
        bw = rate / N
        w = max(1, int(round(8000 / bw)))
        psd = np.apply_along_axis(lambda v: np.convolve(v, np.ones(w) / w, 'same'), 1, psd)
        quiet = np.percentile(psd, 20, axis=0)
        seg = 128                                       # noise floor from the quieter channels nearby
        floor = np.repeat([np.percentile(quiet[i:i + seg], 25) for i in range(0, N, seg)], seg)
        level = 10 * np.log10(psd.max(0) / floor)
        f = (np.arange(N) - N / 2) * bw
        ok = (level > MIN_SNR) & (np.abs(f) < rate * 0.42) & (np.abs(f) > 12000)
        step = self.args.step or (2500 if center < 200e6 else 6250)
        cands = {}
        for i in np.flatnonzero(ok):
            if level[i] >= level[max(0, i - 2):i + 3].max():
                ch = int(round((center + f[i]) / step) * step)
                cands[ch] = max(cands.get(ch, 0), float(level[i]))
        # a channel's skirts are not channels of their own
        keep = [c for c in cands if not any(abs(o - c) < 9000 and cands[o] > cands[c] for o in cands if o != c)]
        keep = sorted((c for c in keep if c not in self.skip), key=lambda c: -cands[c])[:MAX_CHANS]
        for c in self.watch:
            if abs(c - center) < rate * 0.42:
                i = int(round((c - center) / bw + N / 2))
                cands.setdefault(c, max(0.0, float(level[i - 1:i + 2].max())))
                self.watch[c] = max(self.watch[c], cands[c])
                if c not in keep:
                    keep.append(c)
        X = np.fft.fft(x)
        cn = int(CH_RATE * n / rate)
        off = np.fft.fftfreq(cn, 1 / CH_RATE)
        shape = np.clip((7500 - np.abs(off)) / 1500, 0, 1).astype(np.float32)
        idx = np.round(off * n / rate).astype(int)
        jobs = [(c, round(cands[c]), (np.fft.ifft(X[(idx + int(round((c - center) * n / rate))) % n] * shape) * (cn / n)).astype(np.complex64)) for c in keep]
        return jobs

    def read_commands(self):
        path = self.args.commands
        open(path, 'a').close()
        cf = open(path)
        cf.seek(0, 2)
        tty = sys.stdin is not None and sys.stdin.isatty()
        while True:
            line = cf.readline()
            if line.strip():
                self.commands.put(line.strip())
            if tty and select.select([sys.stdin], [], [], 0.2)[0]:
                line = sys.stdin.readline()
                if line.strip():
                    self.commands.put(line.strip())
            elif not tty:
                time.sleep(0.2)

    def run(self):
        centers = []
        for b in self.args.bands.split(','):
            centers += BANDS[b] if b in BANDS else [float(b)]
        hold, dwell, pos = False, self.args.dwell, 0
        pool = mp.get_context('spawn').Pool(self.args.workers, _worker_init, maxtasksperchild=2000)
        threading.Thread(target=self.read_commands, daemon=True).start()
        self.open_radio()
        self.log('START', "windows %s MHz, %d seconds each, %d known frequencies" % (centers, dwell, len(self.known)))
        self.log('START', "%s  (or: echo next >> %s)" % (HELP, os.path.abspath(self.args.commands)))
        self.tune(centers[0])
        self.tb.start()
        started, beat, window, busy = time.time(), time.time(), None, set()
        passes = 0
        try:
            while True:
                if window != self.center:
                    window, started, beat, busy = self.center, time.time(), time.time(), set()
                    half = self.args.rate * 0.42 / 1e6
                    self.log('TUNE', "%.3f MHz (%.1f to %.1f)%s" % (window / 1e6, window / 1e6 - half, window / 1e6 + half, " holding" if hold else ""))
                move = None
                while not self.commands.empty():
                    v = self.commands.get().split()
                    self.log('CMD', " ".join(v))
                    try:
                        if v[0] == 'quit':
                            return
                        elif v[0] == 'next':
                            hold, move = False, 'next'
                        elif v[0] == 'hold':
                            hold = True
                        elif v[0] == 'go':
                            hold = False
                        elif v[0] == 'tune':
                            hold, move = True, float(v[1])
                        elif v[0] == 'dwell':
                            dwell = float(v[1])
                        elif v[0] == 'skip':
                            self.skip.add(int(round(float(v[1]) * 1e6)))
                        elif v[0] == 'watch':
                            self.watch[int(round(float(v[1]) * 1e6))] = 0.0
                        elif v[0] == 'list':
                            self.list()
                        else:
                            self.log('CMD', HELP)
                    except (IndexError, ValueError):
                        self.log('CMD', HELP)
                if move is None and not hold and time.time() - started > dwell:
                    move = 'next'
                if move == 'next':
                    pos += 1
                    if pos % len(centers) == 0:
                        passes += 1
                        self.log('PASS', "%d complete, %d DMR channels so far" % (passes, len(self.chans)))
                        if self.args.passes and passes >= self.args.passes:
                            return
                    move = centers[pos % len(centers)]
                if move is not None:
                    self.tune(move)
                    if self.center == window:
                        started = time.time()
                    continue
                try:
                    center, t0, x = self.blocks.get(timeout=3)
                except queue.Empty:
                    self.log('ERROR', "no samples from the radio")
                    continue
                if center != self.center:
                    continue
                jobs = self.extract(center, x)
                busy.update(j[0] for j in jobs if j[1] >= MIN_SNR)
                results = pool.map(analyze, jobs, chunksize=1)
                strong = {f: c['snr'] for f, c in self.chans.items() if time.time() - c['last'] < 1.0}
                strong.update({r['freq']: r['snr'] for r in results if r['bs']})
                for r in results:                       # ignore splatter from a stronger neighbor
                    if not any(abs(o - r['freq']) < 20000 and s > r['snr'] + 10 for o, s in strong.items()):
                        self.result(r, t0)
                if time.time() - beat >= 10:
                    beat = time.time()
                    live = sorted(f for f, c in self.chans.items() if time.time() - c['last'] < 10 and abs(f - center) < self.args.rate / 2)
                    self.log('...', "%.1f MHz %s  %d busy channels, DMR now: %s%s" % (center / 1e6, "holding" if hold else "%d/%ds" % (time.time() - started, dwell),
                             len(busy), " ".join("%.4f" % (f / 1e6) for f in live) or "none", "  (%d blocks dropped)" % self.dropped if self.dropped else ""))
                    near = [w for w in sorted(self.watch) if abs(w - center) < self.args.rate * 0.42]
                    if near:
                        self.log('WATCH', "strongest in 10s: " + "  ".join("%.4f %.0f dB" % (w / 1e6, self.watch[w]) for w in near))
                        self.watch.update(dict.fromkeys(near, 0.0))
                    self.save()
        finally:
            self.save()
            self.list()
            self.log('STOP', "results in %s" % self.state_file)
            self.tb.stop()
            pool.terminate()

if __name__ == '__main__':
    p = argparse.ArgumentParser(description="Hunt for DMR systems with a wideband SDR", epilog=HELP)
    p.add_argument('--bands', default='uhf', help="comma separated: %s, or window centers in MHz (default uhf)" % ", ".join(BANDS))
    p.add_argument('--dwell', type=float, default=60, help="seconds per window (default 60)")
    p.add_argument('--passes', type=int, default=0, help="stop after this many passes (default: keep going)")
    p.add_argument('--known', default='hunt_known.tsv', help="tab separated file of MHz and name, to point out what is not listed")
    p.add_argument('--log', default='hunt.log', help="appended to; events also go to .jsonl and results to _found.json")
    p.add_argument('--commands', default='hunt.cmd', help="commands appended to this file are obeyed")
    p.add_argument('--device', default='airspy=0')
    p.add_argument('--rate', type=int, default=10000000)
    p.add_argument('--gains', default='LNA:12,MIX:10,IF:8')
    p.add_argument('--step', type=int, default=0, help="channel raster in Hz (default 2500 for VHF, otherwise 6250)")
    p.add_argument('--workers', type=int, default=min(6, os.cpu_count() or 2))
    Hunter(p.parse_args()).run()
