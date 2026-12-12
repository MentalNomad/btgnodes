# BTGnodes

BTGnodes periodically measures reachable Bitcoin Gold P2P endpoints and presents complete observations through a loopback dashboard and read-only API. It uses the original Bitnodes wire codec with a bounded crawler and SQLite, not the upstream Redis pipeline.

## Quick start

Clone https://github.com/ayeowch/bitnodes into upstream/bitnodes and check out 036dc5cfe9f4ea1975830dcd44de3aa7e6367896. Keep its license intact. In a Python virtual environment install requirements.txt, then run:

    python -B -m unittest discover -s tests -v

Create a private runtime directory. With a vetted BTG seed, take a bounded observation and serve it locally:

    python -B -m btgnodes.crawl runtime/mainnet.sqlite --seed dnsseed.btgofficial.org --workers 8 --budget 256
    python -B -m btgnodes.server runtime/mainnet.sqlite --port 8080

Open http://127.0.0.1:8080. The API exposes /api/v1/latest, /api/v1/nodes, and /api/v1/history. A snapshot counts observed endpoints, not people or every network node. Failed windows keep the last complete snapshot; GeoIP is optional. Keep SQLite data and raw probe output private.

This code-only snapshot comes from 1b2fa56, the local follow-up to the RC1 24-hour mainnet pilot. It excludes pilot logs, database snapshots and runtime artifacts. No public rollout is implied, and Tor/I2P are unqualified. See LICENSE and evidence/map.md for code and map notices.

## December 12 source refresh

Preserves the refresh-consistency changes from reviewed revision 125b8ad. The coordinator passed 29 Python tests and five dashboard tests; run the latter with node --test tests/dashboard.test.cjs. A real browser check and public rollout remain outstanding.
