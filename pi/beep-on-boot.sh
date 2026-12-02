#!/bin/sh
# Call the beep-counter's /store once. Retries for up to 30 minutes, because right
# after boot the network, DNS and the clock (the Pi has no RTC, so TLS can fail
# until NTP syncs) may not be ready yet.
CONF="${BEEP_CONF:-/etc/beep-on-boot.curlrc}"
TRIES="${BEEP_TRIES:-180}"
i=0
while [ "$i" -lt "$TRIES" ]; do
    if out=$(curl -fsS --max-time 15 -X POST -K "$CONF" 2>&1); then
        echo "stored: $out"
        exit 0
    fi
    i=$((i + 1))
    echo "attempt $i failed: $out" >&2
    sleep 10
done
echo "gave up after $TRIES attempts" >&2
exit 1
