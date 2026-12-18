"""Entry point: python -m vhd_data <service>, run by tini as the container's init."""

import argparse
import logging
import signal
import sys
from pathlib import Path

from vhd_data import broker, database, filelog, intake
from vhd_data.documents import Reader

GENERATION = Path("/generation")
CONTRACTS = Path("/opt/vhd/contracts")
# The service's own folder of the install's logs volume (docs/architecture.md, Logs).
LOGS = Path("/logs")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vhd-data", description="Run one of Valhallowed's data-layer services.")
    parser.add_argument("service", choices=[database.SERVICE, intake.SERVICE, broker.SERVICE])
    args = parser.parse_args(argv)
    log_format = f"vhd-{args.service} %(levelname)s %(message)s"
    logging.basicConfig(level=logging.INFO, format=log_format, stream=sys.stdout)
    filelog.attach(LOGS / filelog.LOG_FILE, logging.getLogger(), log_format)
    reader = Reader(args.service, GENERATION, CONTRACTS)
    if args.service == database.SERVICE:
        service = database.Database(paths=database.Paths(), reader=reader)
        signal.signal(signal.SIGTERM, service.request_stop)
        signal.signal(signal.SIGINT, service.request_stop)
        return service.run()
    if args.service == broker.SERVICE:
        held = broker.Broker(reader=reader, contracts=CONTRACTS)
        signal.signal(signal.SIGTERM, held.request_stop)
        signal.signal(signal.SIGINT, held.request_stop)
        return held.run(broker.server(held, ("", broker.PORT)))
    taker = intake.Intake(reader=reader, contracts=CONTRACTS)
    signal.signal(signal.SIGTERM, taker.request_stop)
    signal.signal(signal.SIGINT, taker.request_stop)
    return taker.run(intake.server(taker, ("", intake.PORT)))


if __name__ == "__main__":
    sys.exit(main())
