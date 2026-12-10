"""Seed newly registered Webrige conversations without consuming their first live message."""

from wechatauto.db import Listener


class LiveListener(Listener):
    def __init__(self, db, started_at, **options):
        super().__init__(db, **options)
        self.started_at = int(started_at)

    def add_listener(self, user, callback):
        if user not in self._watermark:
            def initial_sequence(tables):
                live = self.db._shard_rows(tables, 'WHERE create_time >= ? AND sort_seq > 0', (self.started_at,),
                                           'ORDER BY sort_seq ASC', per_shard_limit=1)
                if live:
                    return min(row['sort_seq'] for row in live) - 1
                history = self.db._shard_rows(tables, 'WHERE create_time < ? AND sort_seq > 0', (self.started_at,),
                                              'ORDER BY sort_seq DESC', per_shard_limit=1)
                return max((row['sort_seq'] for row in history), default=None)

            # For a new table not yet visible in the database snapshot, WeChat's sort sequence is epoch ms.
            initial = self.db._run_msg_query(user, initial_sequence)
            self._watermark[user] = max(0, initial if initial is not None else self.started_at * 1000 - 1)
        return super().add_listener(user, callback)
