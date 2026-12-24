# DMR Support

This is experimental, use at your own risk and sanity!

## Protocol Support

Protocols currently supported:
- Tier II DMR
- TRBO Connect Plus
- TRBO Capacity Plus (single site)

Protocols not yet supported:
- Simplex DMR
- Tier III Trunked DMR

## Background

Tier II is a non-trunked TDMA voice protocol which can be handled by configuring `multi_rx.py` with the static frequency of a known base station (BS) repeater.

TRBO Connect Plus is a Motorola proprietary trunking protocol which operates using a series of pre-configured frequencies each assigned a logical identifier called an LCN. Each frequency can carry two voice channels or one control channel plus one voice channel.  At any given time the control channel may move to a different LCN (frequency) so the trunking logic has to search for it.

Unlike op25's Trunked P25 decoder, DMR trunking has been designed around continuously monitoring the control channel with one "receiver" while utilizing a separate "receiver" for the active voice channel.  In practice this either means you need to use one SDR device with a wide enough sample width to receive the full spectrum of the system you wish to monitor, or use two separate SDR devices with one dedicated for voice and one dedicated for signaling. 

## Configuration

The DMR decoder is part of `multi_rx.py`, so configuration requires the creation of a .json file based on either cfg.json or dmr_rtl_example.json.  The latter is probably more useful as a starting point since it is solely focussed on trunking using commonly available RTL sdr hardware.

In the .json file, a "channel" is considered to the the receiver as it encapsulates demodulation, framing and decoding in one logical entity.  For a TRBO Connect Plus system there will therefore be two "channel" entries and either one or two "device" entries depending on the hardware you are using.  Each channel is associated with a device by specifying the device name inside the channel definition.  SDR hardware with a high sample rate can be shared between channels, but only if tuning is disabled (tunable=false).  Tunable devices have to have a one-to-one relationship with the channel to which they are assigned.

Trunking requires configuration of the appropriate trunking module name (`tk_trbo.py` for Connect Plus, see below for Capacity Plus) and all the logical channels (LCNs) which comprise the system being monitored. Each LCN has to have the correct numeric id along with the frequency to tune and optionally the color code (CC) expected. If color code is unknown or unused, set it to 0.  Failure to map the correct LCN id to frequency will cause trunking not to work reliably.

Repeaters which only transmit in short bursts, such as the rest channel of a TRBO Capacity Plus system, need `"filter_type": "dmr_burst"` along with `"demod_type": "fsk4"`. This measures timing and frequency from each frame sync instead of waiting for a tracking loop to settle. It only recognizes repeater (base station) syncs, not simplex, or mobiles.

## Capacity Plus

Capacity Plus has no control channel. Idle radios wait on the "rest channel", one timeslot of one repeater. A call starts right there, and the rest channel then moves to another free slot. `tk_capplus.py` goes wherever the rest channel goes, so **one receiver and one SDR per system** is enough and it is already in place when a call begins. During a call it stays with that talkgroup, waits `hold_time` seconds for a reply, then returns to the rest channel. Calls on other repeaters are missed meanwhile.

`capplus_rtl_example.json` is a starting point. Each system in `chans` takes:

| Setting | Meaning |
|---|---|
| `sysname` | must match the `trunking_sysname` of the channel |
| `repeaters` | repeater number and frequency. Repeater 1 carries LSN 1 and 2, repeater 2 LSN 3 and 4, and so on. A log line tells if the rest channel moves to a repeater which is not listed |
| `cc` | color code. Others are ignored, all are accepted if left out. Leave it out if the repeaters have different ones |
| `whitelist`, `blacklist` | talkgroup files, as for P25 |
| `tgid_tags_file`, `rid_tags_file` | talkgroup and radio names, tab separated |
| `crypt_behavior` | 2 = do not follow encrypted calls |
| `search_time` | seconds of silence before the next repeater is tried, default 4. Needs to be longer than the interval between rest channel beacons |
| `hold_time` | seconds to wait for a reply, default 2 |

The SDR needs a usable signal from every repeater of the system, since it depends on each of them in turn. RTL dongles should use a small buffer, e.g. `"args": "rtl=0,buflen=16384"`: with the default, about 0.3 seconds of the previous frequency are still queued after retuning.

The channel has to use `"filter_type": "dmr_burst"`. Data and private calls are not followed. To find out which frequency is which repeater, watch the LSN reported while a frequency sends its regular beacon.

## Startup

Much like op25's `rx.py`, `multi_rx.py` is best started using a shell script.
```
./multi_rx.py -v 10 -c dmr_rtl_example.json 2> stderr.2
```

If you want to hear audio, you will also need to start an audio server in a separate terminal window.
```
./audio.py -u 23466
```

## Finding DMR systems

`dmr_hunt.py` uses a wideband SDR (Airspy at 10 MHz by default) to check every active channel in a window for DMR at once. It identifies Capacity Plus, Connect Plus, Tier III and Hytera XPT systems and logs color codes, rest channel, beacon timing and talkgroups as they are heard.
```
./dmr_hunt.py --bands uhf,vhf
```
Events are printed and appended to `hunt.log` as they happen, so `tail -f hunt.log` follows along from elsewhere. Type `hold`, `next`, `tune 462.5` or `list` while it is running, or append them to `hunt.cmd`. An optional `hunt_known.tsv` (MHz, tab, name) is used to point out frequencies which are not listed there.

## Known Issues & Limitations

`tk_capplus.py` does not support Linked Capacity Plus (multiple sites), talkgroup priorities, or the hold, skip and lockout commands of the terminal.

At present, `tk_trbo.py` does not attempt to do any blacklisting, whitelisting or priority of group addresses (tgids).  It will attempt to stay on the same tgid for the duration of the voice call + 2 seconds 'hold time' even if a second voice grant appears while the first is still active.  Up to this point, most effort has focussed on implementing protocol decode building blocks, tuning logic and mapping of LCN addresses into physical frequencies.

TODO:
- beef up trunking code and handle missing features such as whilelist/blacklist/priority
- implement a terminal so you can see what is going on without needing to run the logs at high levels of debug
- improve the FSK4 demodulator so it can be used with TDMA simplex.

