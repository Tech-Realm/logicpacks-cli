"""A stand-in for cloudflared's quick tunnel (tests/test_llms_full.py): prints a *.trycloudflare.com address and the
"Registered tunnel connection" line cloudflared logs, then waits until it is stopped. Connects nowhere."""
import signal
import sys
import time


def main():
    if sys.argv[1:2] != ["tunnel"]:
        sys.stderr.write("usage: cloudflared tunnel ...\n")
        return 2
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    print("INF Requesting new quick Tunnel on trycloudflare.com...", flush=True)
    print("INF |  https://docs-example-share.trycloudflare.com  |", flush=True)
    print("INF Registered tunnel connection connIndex=0 location=test", flush=True)
    while True:
        time.sleep(1)


if __name__ == "__main__":
    sys.exit(main())
