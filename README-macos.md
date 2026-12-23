# op25 on macOS

Tested on Apple Silicon, macOS 26, Homebrew GNU Radio 3.10 and an Airspy.

    ./install-macos.sh        # add -p to also install gnuplot for plots
    cd op25/gr-op25_repeater/apps
    ./multi_rx.py -c your_config.json -v 1

Everything is installed into `./venv`; sudo is not used. Use `./rebuild.sh`
to pull changes and rebuild. Re-run the script after Homebrew upgrades GNU Radio
or Python. gr-osmosdr is
built from source because Homebrew does not package it. For other radios (e.g.
HackRF), install their Homebrew package before running the script.

## Audio

Audio is played through PortAudio. `device_name` (or `-O`) can be `default` or
any part of an output device name, e.g. `MacBook Pro Speakers`. The device is
chosen at startup: restart op25 after changing the default output.
