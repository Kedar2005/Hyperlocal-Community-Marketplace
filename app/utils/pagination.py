"""Lightweight pagination helper for MongoDB query results."""

import math


class Pagination:
    """Provides the standard attributes expected by Jinja pagination controls."""

    def __init__(self, items, page, per_page, total):
        self.items = list(items)
        self.per_page = max(1, int(per_page))
        self.total = max(0, int(total))
        self.pages = math.ceil(self.total / self.per_page) if self.total else 0
        self.page = max(1, int(page))
        if self.pages and self.page > self.pages:
            self.page = self.pages

    @property
    def has_prev(self):
        return self.page > 1

    @property
    def prev_num(self):
        return self.page - 1 if self.has_prev else None

    @property
    def has_next(self):
        return self.pages > 0 and self.page < self.pages

    @property
    def next_num(self):
        return self.page + 1 if self.has_next else None

    def iter_pages(self, left_edge=1, left_current=1, right_current=2, right_edge=1):
        """Yield page numbers and None for gaps (matches Flask-SQLAlchemy API)."""
        last = 0
        for num in range(1, self.pages + 1):
            if (
                num <= left_edge
                or (
                    self.page - left_current - 1 < num < self.page + right_current
                )
                or num > self.pages - right_edge
            ):
                if last + 1 != num:
                    yield None
                yield num
                last = num
