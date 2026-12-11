#!/usr/bin/env python3
"""Rebuild exports from a read-only snapshot of the durable measurement database."""
# SPDX-License-Identifier: MIT
import argparse
import json
from pathlib import Path
import sqlite3

from analysis import export_session


def main(argv=None):
    """Regenerate derived artifacts without changing persisted session lifecycle state."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--session', help='Optional single session UUID')
    args = parser.parse_args(argv)
    database = (args.root / 'measurements.sqlite3').resolve()
    connection = sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute('BEGIN')
    query = 'SELECT * FROM sessions' + (' WHERE id=?' if args.session else '')
    sessions = connection.execute(query, (args.session,) if args.session else ()).fetchall()
    for session in sessions:
        metadata = json.loads(session['metadata'])
        metadata['lastReceivedUtc'] = session['last_received_utc']
        records = []
        for batch in connection.execute('SELECT records,received_utc FROM batches WHERE session_id=? ORDER BY sequence', (session['id'],)):
            for record in json.loads(batch['records']):
                record['collectorReceivedUtc'] = batch['received_utc']; records.append(record)
        samples = [json.loads(row['sample']) for row in connection.execute(
            'SELECT sample FROM server_samples WHERE session_id=? ORDER BY id', (session['id'],))]
        export_session(args.root / session['id'], metadata, records, samples, session['status'], session['reason'])
        print(session['id'])
    connection.close()


if __name__ == '__main__':
    main()
